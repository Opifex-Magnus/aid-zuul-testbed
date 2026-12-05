# Pinned OCI downloads (#1994)

Every pinned download of a CI build, the images' manifests, configs and layers among them, comes from the CI
download store by its SHA-256 ([`deploy/zuul/downloads/README.md`](../../deploy/zuul/downloads/README.md), #2555):
a job's Bazel takes the store as its repository cache, read-only, or in a pull request's pipeline through its filler.
The store replaced the per-job seed this page used to describe, a `--distdir` index of the nodes' read-only share
that each job built (#1994, #2420, #2553); that wiring is gone, and the store is filled by the pull request that
changes a pin, not by an admin after merge.

## The registry token

rules_oci requests an uncacheable token before reading even a pinned blob, and no registry answers a CI node. Every
job sets `--repo_env=OCI_GET_TOKEN_ALLOW_FAIL=1` (in its download settings, `ci/downloads.py`, and the full job's and
the nightly's own flags), so a failed exchange (including 429) falls through to the digest-verified repository cache
read. Our rules_oci patch (`build/rules_oci_optional_token.patch`) uses curl for these optional exchanges, with no
HTTP retries, a 5-second connection timeout and a 10-second total timeout. Failed exchanges are remembered for that
registry/repository during the fetch, so each blob does not repeat them. Without the flag, token downloads still use
Bazel's downloader. The flag requires curl on the fetching client (installed on every node). Unpatched rules_oci
took about 17 minutes under a 429 token stub: each of roughly 600 blob lookups retried the exchange.

The node image's `test-download-cache.py` runtime acceptance repeats the downloader path in two fresh Bazel outputs,
with a digest-named OCI URL read from a read-only directory, and a token endpoint returning 429 before the blob lookup,
with failure tolerated only through the same repository environment variable rules_oci uses. The blob origin also
returns 429 if called. The probe downloads only a bounded localhost payload.

`//:node_ci_bazel` also runs `ci/oci-token-probe.py`: the patch's token helper is executed verbatim with a
repository-context adapter and a localhost HTTP stub. Twenty optional 429 exchanges must take under five seconds
with exactly twenty requests; successful Basic auth and the default Bazel-downloader path are checked.
