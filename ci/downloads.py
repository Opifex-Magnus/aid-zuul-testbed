#!/usr/bin/env python3
"""Where a CI job's Bazel gets its downloads (#2555, deploy/zuul/downloads/README.md).

Every external download of a CI build comes from the download store: ThunderBox's dataset in Bazel's repository cache
layout, addressed by each pin's SHA-256, mounted read-only on every CI node at ci/downloads.json's `store`. Bazel
checks each entry's SHA-256 as it reads it, so the store needs no trust.

    python3 ci/downloads.py prepare --pipeline <zuul.pipeline> [--farm-probe <build>]
                                                                 before a job's commands (its pre-run, job-env.sh)
    python3 ci/downloads.py markers                              after them (the post-run), in fill mode
    python3 ci/downloads.py rc                                   the job's settings file, if it has any
    python3 ci/downloads.py url <url>                            where the job fetches a download outside Bazel
    python3 ci/downloads.py mise-url-replacements                the same for mise (MISE_URL_REPLACEMENTS), if any

`prepare` writes the job's download settings to RC (below), which ~/.bazelrc imports and ci/bazel.sh's clean builds
pass with --bazelrc, so every Bazel the job starts has them. By ci/downloads.json's `mode`:

  off   nothing: Bazel downloads as before (the node rc and its links into the store, deploy/zuul/node/image/start.sh).
  fill  a pull request's pipeline (`pull_request_pipelines`) fills; any other runs as with `off`.
  on    a pull request's pipeline fills; any other is closed.

closed  The store is the repository cache, read-only, and Bazel's downloader blocks every host: a pin the store
        lacks is an error naming its URL. post and the periodic pipelines run so: a release fetches nothing.
fill    The repository cache is private: each store entry linked in, new downloads written beside them. Bazel
        rewrites every download to the filler (deploy/zuul/downloads/filler.py), the only CI client that reaches a
        package host: it fetches the pin once, with retries, and stores it under its own SHA-256. So a pin reaches
        the store in the pull request that adds it. A node that can't reach the filler (the staging VM) is closed
        under `on`, unchanged under `fill`.

With --farm-probe (the pre-run's, never post's job-env.sh), `prepare` also picks the build farm's instance for the job
(ci/farm-probe.mjs, ci/zuul/two-hosts.md, "Who picks"): a round trip of a blob unique to the build through `dev`, and
when that fails, a line in RC that makes Bazel's `remote` config use `dev/cold`, written even when the job has no
download settings. A main-tier pipeline (ci/farm-probe.json's mainPipelines) is never probed.

`markers` sends the filler the canonical-ID markers Bazel wrote beside store entries during the job: a later closed
build looks an entry up by its SHA-256 and that marker.

`url` and `mise-url-replacements` are for what a job downloads without Bazel: the infrastructure checks' mise and the
tools it installs (ci/infra-check.sh, #2580). While the job fills, a URL on one of the store's hosts (hosts.txt) goes
through the filler, with its retries and its check of the length upstream announced; otherwise it is fetched as before.
The host must be one of the list exactly, not a subdomain: mise asks api.github.com for attestations, which are not pins,
and with a GitHub credential, which mise refuses to send to the filler's plain http. Neither checks a download: its
client does (ci/infra-check.sh pins mise's SHA-256, and mise checks each tool against its release's checksum).
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

CONFIG = Path(__file__).resolve().parent / 'downloads.json'
# The hosts the filler fetches from (deploy/zuul/downloads/README.md).
HOSTS = Path(__file__).resolve().parent.parent / 'deploy' / 'zuul' / 'downloads' / 'hosts.txt'
# Bazel's repository cache: an entry per digest, under its algorithm's directory (sha256, sha512, ...).
ENTRIES = Path('content_addressable')
MODES = ('off', 'fill', 'on')
HEALTH_TIMEOUT = 5
# The farm probe's names and deadlines, which ci/farm-probe.mjs reads too.
FARM = Path(__file__).resolve().parent / 'farm-probe.json'
FARM_PROBE = Path(__file__).resolve().parent / 'farm-probe.mjs'


def settings_dir(home):
    return Path(home) / '.config' / 'aid-downloads'


def rc_path(home):
    """The job's download settings, a Bazel rc file: ~/.bazelrc imports it, and ci/bazel.sh passes it to clean builds."""
    return settings_dir(home) / 'bazelrc'


def private_cache(home):
    return Path(home) / '.cache' / 'aid-downloads' / 'repository-cache'


def load(path=CONFIG):
    config = json.loads(Path(path).read_text())
    if config.get('mode') not in MODES:
        raise SystemExit(f'{path}: mode is {config.get("mode")!r}, not one of {", ".join(MODES)}')
    return config


def entries(root):
    """Each (algorithm, entry directory) of a repository cache."""
    for algorithm in sorted((Path(root) / ENTRIES).iterdir()) if (Path(root) / ENTRIES).is_dir() else []:
        for entry in sorted(algorithm.iterdir()) if algorithm.is_dir() else []:
            if entry.is_dir():
                yield algorithm.name, entry


def link(store, cache):
    """Links every store entry's files into a private repository cache; Bazel writes only beside the links."""
    count = 0
    for algorithm, entry in entries(store):
        private = Path(cache) / ENTRIES / algorithm / entry.name
        private.mkdir(parents=True, exist_ok=True)
        for file in entry.iterdir():
            destination = private / file.name
            if file.is_file() and not destination.exists() and not destination.is_symlink():
                destination.symlink_to(file)
        count += algorithm == 'sha256'
    return count


def healthy(filler, timeout=HEALTH_TIMEOUT):
    # The filler is in the cluster: never through the node's proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f'{filler}/healthz', timeout=timeout) as response:
            return response.status == 200
    except (OSError, ValueError):
        return False


def blocked_message():
    return 'Not in the CI download store, and CI downloads nothing else: deploy/zuul/downloads/README.md, "A missing pin".'


def mode_for(config, pipeline, reachable):
    """`closed`, `fill` or None (as before), for this job."""
    if config['mode'] == 'off':
        return None
    pull_request = pipeline in config['pull_request_pipelines']
    if pull_request and reachable():
        return 'fill'
    return 'closed' if config['mode'] == 'on' else None


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    part.write_text(text)
    os.replace(part, path)


def farm_settings(path=FARM):
    return json.loads(Path(path).read_text())


def instance_rc(instance, farm):
    """The rc line that makes Bazel's `remote` config, and so every `dev` client config, use instance."""
    return f'common:{farm["bazelConfig"]} --remote_instance_name={instance}'


def farm_probe(pipeline, build, farm=None, run=subprocess.run):
    """(rc lines, log line) from ci/farm-probe.mjs: no lines for `dev` or a node that is not a farm client."""
    farm = farm or farm_settings()
    node = shutil.which('node')
    if node is None:
        return [], 'farm: not probed: no node on this node to run ci/farm-probe.mjs'
    # The probe's own bounds are its two calls and the credential helper; this only stops a probe that hangs anyway.
    timeout = 2 * farm['deadlineMs'] / 1000 + farm['credentialTimeoutMs'] / 1000 + 30
    try:
        answer = run([node, str(FARM_PROBE), 'zuul', '--pipeline', pipeline, '--id', f'zuul build {build}'],
                     capture_output=True, text=True, timeout=timeout)
        result = json.loads(answer.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        # Only a full round trip passes: a probe that gives no answer picks the cold instance.
        reason = 'no answer' if isinstance(error, subprocess.TimeoutExpired) else type(error).__name__
        return [instance_rc(farm['cold'], farm)], (
            f'farm: the probe failed ({reason}), so Bazel builds on {farm["cold"]}, the cold cache '
            '(ci/zuul/two-hosts.md, "Who picks")')
    return (result['rc'] or '').splitlines(), result['message']


def prepare(config, pipeline, home, reachable=None, farm=None):
    """Writes the job's settings; farm, when given, returns (rc lines, log line) for the build farm's instance."""
    reachable = reachable or (lambda: healthy(config['filler']))
    settings = settings_dir(home)
    rc = rc_path(home)
    farm_lines, farm_message = farm() if farm else ([], None)
    mode = mode_for(config, pipeline, reachable)
    if mode is None:
        for stale in (rc, settings / 'mode'):
            if stale.exists():
                stale.unlink()
        summary = f'downloads: as before (ci/downloads.json mode {config["mode"]}, pipeline {pipeline})'
        if farm_lines:
            write(rc, '\n'.join([f'# Written by ci/downloads.py for this job (pipeline {pipeline}): the build farm\'s '
                                  'instance (ci/farm-probe.mjs).'] + farm_lines) + '\n')
            import_rc(home, rc)
        return '\n'.join(filter(None, [summary, farm_message]))
    store = Path(config['store'])
    if not (store / ENTRIES / 'sha256').is_dir():
        raise SystemExit(f'downloads: no download store at {store} on this node (deploy/zuul/downloads/README.md, "Nodes")')
    lines = [
        f'# Written by ci/downloads.py for this job ({mode}, pipeline {pipeline}); deploy/zuul/downloads/README.md.',
        # A contents cache would be written beside the repository cache, which is the read-only store when closed.
        'common --repo_contents_cache=',
        # rules_oci asks a registry for a token before it reads even a pinned blob; no registry answers a CI node.
        'common --repo_env=OCI_GET_TOKEN_ALLOW_FAIL=1',
    ]
    if mode == 'closed':
        downloader = settings / 'closed.cfg'
        write(downloader, f'all_blocked_message {blocked_message()}\nblock *\n')
        lines.append(f'common --repository_cache={store}')
        summary = f'downloads: closed, from the store {store} alone'
    else:
        cache = private_cache(home)
        count = link(store, cache)
        downloader = settings / 'fill.cfg'
        # Bazel matches the URL without its scheme; the filler fetches it over https.
        write(downloader, f'rewrite (.*) {config["filler"]}/fetch/$1\n')
        lines.append(f'common --repository_cache={cache}')
        # The filler answers once the whole file is in the store, with its retries: a large toolchain through the
        # proxy, retried, outlasts Bazel's 20 s read timeout. 30 times that is 10 minutes.
        lines.append('common --http_timeout_scaling=30')
        summary = f'downloads: fill, {count} store entries linked into {cache}; misses through {config["filler"]}'
    lines.append(f'common --downloader_config={downloader}')
    write(rc, '\n'.join(lines + farm_lines) + '\n')
    write(settings / 'mode', mode + '\n')
    import_rc(home, rc)
    return '\n'.join(filter(None, [summary, farm_message]))


def import_rc(home, rc):
    """The home rc imports the job's settings once, however often a job prepares."""
    home_rc = Path(home) / '.bazelrc'
    importing = f'try-import {rc}'
    existing = home_rc.read_text().splitlines() if home_rc.exists() else []
    if importing not in existing:
        write(home_rc, '\n'.join(existing + [importing]) + '\n')


def markers(config, home, send=None):
    """PUTs to the filler each canonical-ID marker Bazel wrote in the private cache for an entry the store holds."""
    cache = private_cache(home)
    mode = settings_dir(home) / 'mode'
    if not mode.exists() or mode.read_text().strip() != 'fill' or not (cache / ENTRIES).is_dir():
        return 'downloads: no markers to send (not in fill mode)'
    store = Path(config['store']) / ENTRIES
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def put(algorithm, digest, name):
        request = urllib.request.Request(f'{config["filler"]}/marker/{algorithm}/{digest}/{name}', data=b'', method='PUT')
        try:
            with opener.open(request, timeout=60) as response:
                return response.status == 200
        except urllib.error.HTTPError as error:
            if error.code == 404:  # Not in the store: the download did not come through the filler.
                return False
            raise

    send = send or put
    sent = skipped = 0
    for algorithm, entry in entries(cache):
        for marker in sorted(entry.glob('id-*')):
            if marker.is_symlink() or (store / algorithm / entry.name / marker.name).exists():
                continue
            if send(algorithm, entry.name, marker.name):
                sent += 1
            else:
                skipped += 1
    return f'downloads: {sent} canonical-ID markers sent to the filler, {skipped} for entries it does not hold'


def filling(home):
    """Whether this job's `prepare` chose fill (where `prepare` wrote it: in the job's home)."""
    if not home:
        return False
    mode = settings_dir(home) / 'mode'
    return mode.is_file() and mode.read_text().strip() == 'fill'


def store_hosts(path=HOSTS):
    hosts = [line.split('#', 1)[0].strip().lower() for line in Path(path).read_text().splitlines()]
    return [host for host in hosts if host]


def fill_url(config, home, url, hosts):
    """Where the job fetches url: through the filler while it fills and url is https on one of hosts, else url itself."""
    parts = urllib.parse.urlsplit(url)
    if not filling(home) or parts.scheme != 'https' or parts.hostname not in hosts:
        return url
    return f'{config["filler"]}/fetch/{url[len("https://"):]}'


def mise_url_replacements(config, home, hosts):
    """fill_url's rule as mise's url_replacements (one regular expression), or None when the job does not fill."""
    if not filling(home):
        return None
    alternatives = '|'.join(host.replace('.', r'\.') for host in hosts)
    return {f'regex:^https://((?:{alternatives})/.*)$': f'{config["filler"]}/fetch/$1'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--config', default=str(CONFIG))
    parser.add_argument('--home', default=os.environ.get('HOME'))
    commands = parser.add_subparsers(dest='command', required=True)
    prepare_parser = commands.add_parser('prepare')
    prepare_parser.add_argument('--pipeline', required=True)
    prepare_parser.add_argument('--farm-probe', metavar='BUILD', help='pick the build farm instance; the Zuul build ID')
    commands.add_parser('markers')
    commands.add_parser('rc')
    commands.add_parser('url').add_argument('url')
    commands.add_parser('mise-url-replacements')
    parser.add_argument('--hosts', default=str(HOSTS))
    args = parser.parse_args(argv)
    if args.command == 'rc':
        # For callers that pass flags of their own (ci/bazel.sh, the full graph's role): nothing while `mode` is off.
        # A job without download settings may still have the farm's instance in RC, which the home rc imports.
        if args.home and rc_path(args.home).is_file() and (settings_dir(args.home) / 'mode').is_file():
            print(rc_path(args.home))
        return 0
    config = load(args.config)
    if args.command == 'url':
        print(fill_url(config, args.home, args.url, store_hosts(args.hosts)))
        return 0
    if args.command == 'mise-url-replacements':
        replacements = mise_url_replacements(config, args.home, store_hosts(args.hosts))
        if replacements:
            print(json.dumps(replacements))
        return 0
    if args.command == 'prepare':
        farm = None
        if args.farm_probe is not None and args.pipeline not in farm_settings()['mainPipelines']:
            farm = lambda: farm_probe(args.pipeline, args.farm_probe)  # noqa: E731
        print(prepare(config, args.pipeline, args.home, farm=farm))
    else:
        print(markers(config, args.home))


if __name__ == '__main__':
    sys.exit(main())
