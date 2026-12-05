# Publishing from main on Zuul

Zuul's trusted `post` jobs publish app images, AID releases, the release index and AID's infrastructure images from main;
its periodic jobs run the nightly. The job definitions and secrets live in `kristofk/aid-zuul-config`;
repository entrypoints are under [`publish/`](publish). This document describes the target after
#1355's [held cutover](cutover.md). The existing turn-on procedure below remains **pending #1350
through step 7**; do not remove the hold until its live publishing evidence is recorded.


## The pipelines, and who starts them

| Pipeline | Starts on | Who can start it | Post-review | Its jobs |
| --- | --- | --- | --- | --- |
| `post` | a push to `main` | Zuul's `gate`, or the documented administrator state/recovery exception. `main` is protected, so nobody else | yes | `aid-release-credentials` (#1351), `aid-publish-apps`, `aid-release`, `aid-publish-images` (#1650) |
| `periodic-0200`, `periodic-0300` | a timer, at 02:00 UTC and at 03:00 UTC | nobody: Zuul's clock, on `main`'s head | yes | `aid-nightly` (this repository's), `aid-nightly-report` |

Both are aid-zuul-config's (`zuul.d/pipelines.yaml`), and post-review, so the only pipelines where a job with a secret
may run. Their items are refs, never a pull request, which the secrets' guard checks again.

**No tag pipeline.** AID releases start from a VERSION change on main and create `aid-v<version>`
when published. The unused app tag attachment jobs retire with Actions; no `<app>-v*` tag has ever
been published (Kristóf's #1350 decision). App releases are discovered from their indexed declarations.

**No reporter.** Neither pipeline has a pull request to report on. A failed release opens its issue (`aid-release`'s
post-run, using `publish/github.mjs report`), and failed app publishing one for its push (`aid-publish-apps`'s post-run,
`publish/github.mjs report-apps`); either asks the operator there to run post again ([Retries and the operator's
page](#retries-and-the-operators-page)). The nightly's result goes to its `ci-nightly` issue
(`aid-nightly-report`). Every build is in Zuul's API and web UI (`/api/tenant/aid/builds?pipeline=post`). AID's events
from Zuul are #1526's.

## The jobs

Each publishing job runs on the **post node** ([`deploy/zuul/post-node/`](../../deploy/zuul/post-node/README.md)),
which only these jobs name: no pull request's job runs there, and nothing there is the PR node's. Its stages are
playbooks of their own, and each stage gets only the credentials it uses, made as it starts
(aid-zuul-config's `playbooks/publish/stage.yaml`):

| Stage | App images (`aid-publish-apps`, [`publish/apps.sh`](publish/apps.sh)) | AID's release (`aid-release`, [`publish/release.sh`](publish/release.sh)) | Credentials |
| --- | --- | --- | --- |
| `build` | plan against the index and registry: for changed payloads of unpublished versions only, the gate's candidate of this tree promoted, building nothing ([Promotion](#promotion)); only without one, while `ci/image-promotion.json` allows it, built and structurally tested with Bazel rules_oci, then runtime-checked; prepare missing current-version entries using their existing registry digests, including after unrelated pushes | the plan (`VERSION` changed, unreleased, the changelog dated); the gate's candidate of this tree promoted, building nothing ([Promotion](#promotion)); only without one, while `ci/release-promotion.json` allows it, the release folder built clean (`deploy/release-folder.sh`, #1298) and the three images built and checked; the keychain asset and the entry written | the App's token, `contents: read`, for the push's base and the tags |
| `push` | each new image through ThunderBox's pusher; recovered versions need no push | the version still unreleased, then the three images through the pusher | Zuul's token for the pusher; the release also the App's, `contents: read` |
| `record` | each pushed image's declaration into the release index | the GitHub Release `aid-v<version>`, then its entry into the index | the App's token, `contents: write` |
| `report` | after a failure only: the push's issue, and the operator's question there | after a failure only: the release's issue, and the operator's question there unless the plan refused | the App's token, `issues: write` |

The release folder uses the post node's cgroup CPU and memory budget (#1695), with no separate
`RELEASE_JOBS` override; size the post node's pod instead ([executor resources](README.md#executor-resources)).

The per-layer uniqueness contract added in #2137 is exercised by #2134's regressions.
Every image's Bazel `image_test` validates all tar entries in every OCI layer before selecting files for
content checks. Duplicate paths (including normalized aliases and PAX long paths) fail the build, with the
layer digest and path in the error (#2134). Replacing a path in a later layer remains valid. This strict
OCI duplicate-path check needs no Docker daemon or host storage driver. The clean release-folder build
runs it for `aid`, `aid-broker` and `aid-ingress` before `post` can publish any release image; app and
infrastructure image builds use the same check. The regression target
`//build/images:published_duplicate_test` checks a byte-exact prefix of the failing layer in the
published `aid:0.23.0` image, through its first duplicate header, alongside the verbatim published
manifest (see `build/images/fixtures/README.md`). The test runs on the farm without network access
and must observe the validator refusing that duplicate path. Cold gate clients obtain every fixture
input from the checkout, without private registry access or a warm download cache.

Every Bazel of a build stage, `aid-release`'s clean release build and every image build included, takes its
downloads from the CI download store alone (`ci/zuul/publish/job-env.sh`,
[`deploy/zuul/downloads/README.md`](../../deploy/zuul/downloads/README.md), #2555): a third-party mirror's outage
cannot fail a publish.

What a stage hands to the next is in `ZUUL_STATE` on the node: the plan, the images by digest, the declarations and
the entry, as files. Nothing goes through a forge's artifacts (#1286). Zuul runs a job's next playbook only after one
that passed, so an app whose push fails does not fail `push`: `record` indexes every app that did publish, then fails
the job for it. A failure anywhere in `aid-release` opens the release's issue, a refusal by the plan included, unless
the plan ran to its end and released nothing; a failure anywhere in `aid-publish-apps` opens its push's issue.

**Post publishes what the gate built** ([Promotion](#promotion)): AID's release since #2556, and app and
infrastructure images since #2593, as Actions published the merge queue's checked images (#466). Only an image the gate
kept no candidate of is built and checked once more in `post`, while the switches allow it, with the commands gate
checks it with ([`steps.sh`](steps.sh), [`gate.md`](gate.md), "The gate's jobs").

[`publish/job-env.sh`](publish/job-env.sh) is the one place that maps Zuul's variables onto those the release scripts
read, which GitHub Actions names: the push's range (`GITHUB_SHA`, the event's `before`), the run (`GITHUB_RUN_ID` is the
build's UUID, which names the scratch images and labels the image-check pods), `CI_SYSTEM=zuul`, and `origin` with the
App's token, read by git from its file.

The job's timeout is the tenant's maximum, two hours, for all its stages: each copy through the pusher may take 15
minutes (`CI_PUBLISH_TIMEOUT_SECONDS`), where Actions allows an hour.

### Promotion

A release's images used to be built twice: in the gate, where they were checked, and again in `post` after the merge,
where nothing can be un-merged. 0.24.3's second build failed on a mirror's 503 six minutes after its merge (#2552),
and what people installed was a rebuild of the tested source, not the tested bytes. Now the gate's run of a pull
request that raises `VERSION` keeps what it built, and `post` promotes those digests: it needs the scratch and release
registries, the pusher and GitHub, and no Bazel, toolchain, package host or mirror ([`release-candidate.mjs`](../release-candidate.mjs)).

1. **Gate keeps the candidate.** `aid-gate-aid-images` ([`gate.sh`](gate.sh) `aid-images`) builds the release folder
   clean and the three images, and checks them, as before. When the change raises `VERSION` over the state ahead of
   it, `release-candidate.mjs keep` copies each checked image by digest, every blob with it (mounted, not uploaded
   again), from the job's own scratch repository to `candidate/aid/<name>:<version>-<tree>`, outside the job's
   attempt-owned repositories, so its cleanup leaves it ([`scratch-retention.md`](scratch-retention.md)); the keychain
   tool goes beside them as a one-layer artifact, `candidate/aid/aid-keychain`. Its record goes to the build's logs,
   `aid-release-candidate.json`:

   ```json
   {"schema": 1, "version": "0.30.0", "tree": "<the checkout's HEAD^{tree}>",
    "images": {"aid": "sha256:…", "aid-broker": "sha256:…", "aid-ingress": "sha256:…"},
    "keychain": {"digest": "sha256:<the tool's SHA-256>", "size": 7340032},
    "checks": ["PASS aid: /healthz answers ok with version 0.30.0", "…"]}
   ```

   **Staging stages it** (#2595). `aid-gate-staging` waits for `aid-gate-aid-images` and gets its bound artifact
   (step 2) through Zuul's `zuul.artifacts`, which its pre-run
   ([`playbooks/release-candidate.yaml`](playbooks/release-candidate.yaml)) writes to the build's logs.
   `release-candidate.mjs stage` takes the record whose job is `aid-gate-aid-images` and whose `tree` and `version`
   are the checkout's, has Docker pull each image by its digest from the scratch registry through the staging node's
   read-only path to it ([`../../deploy/zuul/staging-node/`](../../deploy/zuul/staging-node/README.md), "The scratch
   registry"), and tags it as the stack runs it. So the end-to-end run tests the digests post publishes, and no gate
   job builds a second release folder. Until that path is live, [`ci/release-staging.json`](../release-staging.json)
   says `{"required": false}`: a release whose candidate can't be staged builds its own release folder, as before,
   and the log says why. A pull request sets it to `{"required": true}` once a release has staged its candidate.

2. **aid-zuul-config binds it to the tested tree** (trusted, its part of #2556: aid-zuul-config#44). The gate job's
   record is the untrusted job's claim, and so is anything its playbooks return with `zuul_return`. The base job's
   last post-run for `aid-gate-aid-images` (after every playbook of the job's own; Zuul reads the result file only
   after it) writes Zuul's result file itself: every artifact named `aid-release-candidate` goes, whoever returned
   it, in any pipeline and whatever the result. Then, in gate after a success, it refuses a record whose `tree` is
   not the tree of the state Zuul's merger prepared for the item on the executor (`git rev-parse HEAD^{tree}` there,
   which no job content can change), and adds the record as the build's artifact `aid-release-candidate`
   (`metadata` the record). So no other change's job can claim this tree: its own prepared tree differs, and an
   artifact it returns itself is removed.

3. **Post finds and promotes it.** Before `aid-release`'s `build` stage, a trusted task on the executor asks zuul-web
   (`/api/tenant/aid/builds?project=kristofk/AIDepartment&pipeline=gate&job_name=aid-gate-aid-images&result=SUCCESS`)
   page by page until the newest build whose `aid-release-candidate` artifact's `tree` is the tree of the commit post
   runs on, or the list's end (a search stopped before its end fails the stage rather than report none),
   adds that build's page as `built_by`, and writes the record to the node; the stage gets its path as
   `CI_RELEASE_CANDIDATE_FILE` (an empty or absent file when none was found). The post node cannot reach zuul-web,
   which is why the executor asks. `release.sh build` then runs `release-candidate.mjs promote`: the record is
   refused unless it is `VERSION`'s and was built from `HEAD^{tree}`, each image must still be in the scratch registry
   by its digest and is copied by digest into this job's own scratch repository (journaled, so post's cleanup removes
   it), the keychain tool is read by its digest and checked byte for byte, and the checks become the notes' checks.
   The entry is written from the gate's digests, and `push` gives the pusher exactly those, which it must return. The
   notes name the gate build that built and checked them.

4. **Post forgets it.** After `record`, `release-candidate.mjs forget <version>` removes the candidates of that
   version and older from the scratch registry. A manifest goes only when no newer candidate's tag names it: deleting
   one by its digest takes every tag naming it, and consecutive releases often share one (`aid-ingress` has no input
   from AID's version; an unchanged keychain tool gives the same artifact). A failure there is only logged: the
   release is out, and the next release's pass removes them.

Every byte is checked against a digest, which names content: the scratch registry, which any gate job can write to,
can withhold a candidate (post then finds none) but never change one. The trust is in the record, which only the
trusted post-run binds to a tree.

**When there is no candidate.** Main changed between the gate and the merge (an administrator's push, not a gated
change), so the merged tree is not the one tested; the scratch registry lost it; or the trusted lookup is not live yet.
While [`ci/release-promotion.json`](../release-promotion.json) says `{"required": false}`, `post` then builds the
release as before, and says so in its log. Once a release has been promoted end to end, a pull request sets
`"required": true`: from then on such a release fails in `build`, before anything is pushed, and opens its issue; it
is released by a new pull request that raises `VERSION` again, whose gate run keeps a candidate. Builds are not
claimed to be reproducible: a rebuild need not give the gate's digests, which is why the digests are promoted rather
than rebuilt.

**What the candidates need of the scratch registry** (ThunderBox's, [`scratch-retention.md`](scratch-retention.md)):
`candidate/*` repositories are not an attempt's, so neither cleanup nor `admit`'s recovery of orphaned *private*
manifests may remove them; maintenance that resets the registry loses them (post then finds none, above). A release's
candidate holds its three images' manifests, whose blobs the gate pushed anyway: it adds no layer storage while the
attempt's own copies exist, and keeps those layers alive for the minutes until post promotes and forgets it. An image's
candidate keeps its layers alive for its retention, below.

#### App and infrastructure images (#2593)

The same pattern, for every image a gate job builds and `post` would publish: an application's
(`aid-gate-image-<app>`, published by `aid-publish-apps`) and the infrastructure's (`aid-gate-farm-worker`'s
`build-farm-worker`, `aid-gate-zuul-node-image`'s `zuul-node` and `zuul-post-node`, published by `aid-publish-images`).
Which image job builds which image is named once, in [`gate.mjs`](gate.mjs), and
[`image-candidate.mjs`](../image-candidate.mjs) takes a candidate only from that job.

1. **Gate keeps the candidate.** After its build and check, each of those jobs runs `image-candidate.mjs keep`
   ([`gate.sh`](gate.sh) `keep`): each image it checked is copied by digest, blobs mounted, to
   `candidate/image/<name>:<seconds>-<tree>`, and its record goes to the build's logs, `aid-image-candidate.json`:

   ```json
   {"schema": 1, "tree": "<the checkout's HEAD^{tree}>",
    "images": {"zuul-node": "sha256:…", "zuul-post-node": "sha256:…"}}
   ```

   A job keeps a candidate whether or not its merge will publish the image: whether an application's version is
   published already is the release registry's, which gate does not ask. Then `keep` removes that image's
   candidates older than `retention_days` of [`ci/image-promotion.json`](../image-promotion.json), a digest only when
   no candidate that stays names it, so the candidates of gate runs that never merged do not pile up.

2. **aid-zuul-config binds it to the tested tree**, as for a release: the base job's last post-run, for those jobs
   of AIDepartment, removes every artifact named `aid-image-candidate` the job returned itself, in any pipeline and
   whatever the result, and in gate after a success adds the record as the build's artifact `aid-image-candidate`
   only if its `tree` is the tree Zuul's merger prepared for the item.

3. **Post finds and promotes it.** Before the `build` stage of `aid-publish-apps` and `aid-publish-images`, a trusted
   task on the executor asks zuul-web, for each image job the stage publishes from (`aid-gate-image-<app>` for each
   `apps/<app>/ci/check-image.sh` of the merged checkout; `aid-gate-farm-worker` and `aid-gate-zuul-node-image`),
   for its successful gate builds, newest first, page by page, until the newest whose `aid-image-candidate`
   artifact's `tree` is the merged commit's tree, a page whose builds all ended more than `retention_days` before the
   merged commit's commit time (no candidate older than that is kept), or the list's end. It writes every one it found,
   with `job` (the job's name) and `built_by` (the build's page) added, to the node:
   `{"candidates": [{"schema": 1, "tree": …, "images": …, "job": …, "built_by": …}, …]}`, whose path the stage gets
   as `CI_IMAGE_CANDIDATES_FILE`. A lookup that fails writes nothing and fails no stage: a merge that publishes no
   image does not depend on zuul-web, and one that does finds no candidate (below). For each image the plan publishes,
   [`job-env.sh`](publish/job-env.sh)'s `promoted` runs `image-candidate.mjs promote`: the candidate from the job that
   builds it, of `HEAD^{tree}`, naming exactly that job's images, each still in the scratch registry by its digest, is
   copied by digest into this job's own scratch repository (journaled, so post's cleanup removes it). `push` gives the
   pusher those digests, and the summary names the gate build. The tags stay the merged commit's
   (`aid/zuul-node:ubuntu26.04-<commit>`), whichever gate run of the same tree built the bytes.

4. **Nothing forgets it in post.** Its retention does: a publishing job run again within it promotes the same
   candidate.

**When there is none,** for the same reasons as a release's or because the candidate expired: while
`ci/image-promotion.json` says `"required": false`, `post` builds and checks that image as before and says so in its
log. Once an app and an infrastructure image have been promoted end to end, a pull request sets `"required": true`:
from then on a merge that publishes an image without a candidate fails in `build`, before anything is pushed. It is
published by a pull request that changes the image's inputs again, whose gate run keeps a candidate (an application's
needs a version bump anyway).

### The infrastructure images

`aid-publish-images` ([`publish/images.sh`](publish/images.sh), #1650) publishes the images AID's CI runs on, which
GitHub Actions' `zuul-node-image.yml` and `build-farm-worker.yml` published until #1608 removed them:

| Image | Built and checked by | Published as | Applied by |
| --- | --- | --- | --- |
| The PR node's | `node ci/zuul-node-image.mjs build` | `aid/zuul-node:ubuntu26.04-<commit>` | [`deploy/zuul/node/README.md`](../../deploy/zuul/node/README.md) |
| The post node's and the gate image node's | the same build, its `post` target | `aid/zuul-node:post-ubuntu26.04-<commit>` | [`deploy/zuul/post-node/README.md`](../../deploy/zuul/post-node/README.md), [`deploy/zuul/gate-node/README.md`](../../deploy/zuul/gate-node/README.md) |
| The build farm's workers' | `node ci/build-farm-worker.mjs build` | `aid/build-farm-worker:<swift>-ubuntu26.04-<commit>` | [`deploy/build-farm/README.md`](../../deploy/build-farm/README.md), "Updating the image" |

An image publishes on a merge that changes one of its inputs, `zuulNode` or `farmWorker` in
[`ci/inputs.json`](../inputs.json) ([`publish/images.mjs`](publish/images.mjs)), and only while `ci/publisher` names
Zuul. Gate built and checked it for the same inputs with the same command (`aid-gate-zuul-node-image`,
`aid-gate-farm-worker`, [`gate.md`](gate.md)), and kept it; `post` promotes that candidate ([Promotion](#promotion)).
Two stages: `build` (the App's token, `contents: read`, for the push's base) promotes each, or, without a candidate
and while `ci/image-promotion.json` allows it, builds its check target before the image, so an image that fails its
check is never pushed; `push` (Zuul's token for the pusher) publishes each by its checked digest, and one that fails
leaves the others published and fails the job. Nothing records or deploys them: the build's summary
(`summary.md` in its logs) names each published image by tag and digest, which the admin applies as its README says.
A separate job from the apps' so that the worker's build, a Swift toolchain downloaded and a Foundation program
compiled, has the job's two hours of its own.

### The nightly

`aid-nightly` is this repository's job ([`zuul.d/jobs.yaml`](zuul.d/jobs.yaml)), untrusted and with no secret, on the
6 GiB `aid-nightly-compute` nodeset (`aid-gate-compute-pod-node`) with the farm's `dev` credential: [`publish/nightly.sh`](publish/nightly.sh) builds and tests everything (Swift and Node) with
a BUILD file with no cached test result, on `main`'s head. Zuul's timer has no time zone, so it fires at 02:00 UTC
(`periodic-0200`) and at 03:00 UTC (`periodic-0300`), and `ci/nightly.mjs`'s clock lets through only the one that is
04:00 in Madrid (the owner's decision of 2026-10-20, #225), and only while `ci/publisher` names Zuul. Otherwise it
passes having run nothing. Before requesting a node, the trusted executor-only
`aid-nightly-clock` runs the same decision as the reporter and returns `zuul.child_jobs`;
`aid-nightly` depends on it, so an off-hour item skips compute entirely. The in-node clock
remains a defensive check. A pipeline per time because Zuul tells a job its pipeline, not when its timer fired: an
item that waits for its node past the other time keeps the decision of the timer that made it, in both jobs.

The nightly includes Swift and Node tests through Bazel and the isolated real-Bazel client
simulator (`ci/zuul/bazel-fallback.sh`). Both run even if one fails, and either failure fails
`aid-nightly`, so its existing reporter notices simulator failures too. The simulator's independent
proof took 1502 seconds (about 25 minutes); it runs once at the admitted nightly timer, not on every
push. The 981-second box queue case deliberately exceeds the actual legacy six-call deadline
budget (currently 720 seconds). Compute's 6 GiB memory limit accommodates the proof's 4 GiB
requirement without assuming the default 2 GiB node is sufficient. The simulator has a 50-minute watchdog;
the nightly's inherited two-hour job timeout bounds the whole run.

The orchestrator released routing after #1926 merged on 2026-11-20 with its
activation gate green. The compute pool uses the revised 11 GiB home / 12 GiB
ephemeral ceiling from that rollout. No new pod reservation or quota is added: nightly shares
compute's one slot. The periodic pipelines have high precedence, above gate's normal
precedence: the nightly takes the next free slot rather than waiting behind a steady
stream of gates. It does not preempt an active job or reserve daytime capacity. It can
delay non-image gate work, but cannot take the image pod or
scratch semaphore. The first admitted nightly must confirm the simulator fits that home/tmp and
scratch envelope; the full-graph activation gate does not prove the simulator's
footprint. Memory equivalence alone is insufficient.
Rollback routes nightly back only if image-pod contention is explicitly accepted.

The remaining jobs are gate's (the
images, the ingress suite and the rest, #1521, [`gate.md`](gate.md), "The gate's jobs"); the nightly does not run them
yet.

`aid-nightly-report` (aid-zuul-config's `playbooks/nightly/`) runs beside it on the executor, with no node. It decides
by the same pipeline's time and `ci/publisher` first, with no credential; only then does it make a token with `issues: write`,
wait for `aid-nightly`'s result in the same buildset from Zuul's API, and close, comment on or open the `ci-nightly`
issue, as `ci/nightly.mjs report` does on Actions. The reporter remains independent of
the clock job, so a failed clock cannot silently suppress it. It reads `aid-nightly`'s
build `start_time` from the buildset: no start within one hour of the pipeline's scheduled slot reports
`START_TIMEOUT` to the issue, including a late start that has already finished. Once
started in time, its result must still arrive within 110 minutes of the reporter
starting, roughly at the scheduled slot. A later compute start leaves less time
before the reporter flags a missing result; the compute job retains its own two-hour timeout.
No node or GitHub token is held during the wait; the issue token is minted afterwards.

The admission graph, precedence and deadline are coordinated in the trusted config
project (#2051). Kristóf merges that reviewed config; this documentation
change alone changes no running scheduler and authorizes no live apply.

### The install rehearsal's verdict (#2249, #2557)

A release is to be published only after it has been installed on a production-shaped host. The rehearsal installs it
over a copy of the previous release, laid out as an upgraded host has it, through the previous release's updater: its
check (`POST /v1/rehearse`, the owner's "Check this update"), then the install and its smoke.

**Production-shaped** (#2378) means two things:

- **History.** The host is first installed as the release before the previous one (the index's newest below it that
  is not withdrawn), and that release's own updater then installs the previous release. The previous release's slot is
  the one an update wrote, with the data its migrations carried over, as on ThunderBox. A fresh `init` of the
  previous release would hide faults such as #2142's missing slot folders. If that install stops for a manual step, the
  harness performs `steps/<previous version>.sh`, as an operator did; with no such script the rehearsal fails.
- **Data.** [`deploy/test/rehearsal/data-profile.json`](../../deploy/test/rehearsal/data-profile.json) is AID's
  production data measured in sizes alone (`miniray`'s since AID moved there, #2615; ThunderBox's before): the installed slot's `data/`, `state.sqlite`'s rows and bytes per table (in one read
  transaction, the write-ahead log included, while AID runs), the skills' SKILL.md files and supporting files, and
  their kept versions, and the File Manager's files. No names and no contents. On the first release, the harness
  seeds that many skills through AID's API: SKILL.md files and supporting files at their measured average sizes, and
  as many kept versions. Each file stays within the first release's skill limits, read from its source; a cut is
  printed. With AID stopped, it adds events and
  audit entries to `state.sqlite` until each has the measured rows, of their average size. It then pads the file with
  free pages to the measured size: a table of blobs, written and dropped. AID never vacuums `state.sqlite`, so the
  pages that table rebuilds and pruning freed stay in the file; ThunderBox's rows were a sixth of its 3.66 GB, and the
  check's copies and the install's move the whole file. Other tables are reported beside the measure, never invented.

  **Kept current** (#2674). AID's data is measured every day, and a pull request adopts the measure:

  - **On ThunderBox**, a cron job of root's runs `rehearsal.py refresh` from a root-owned copy of this folder's
    `rehearsal.py`. It runs `measure` in the updater's pinned Python image, named in the file `python-image` beside it,
    with no network and the stack mounted read-only, as root. The stack it measures is ThunderBox's read-only copy of
    `miniray`'s daily snapshots, `bulk/miniray/aid` at `/mnt/bulk/miniray/aid`
    ([deploy/minipc/backups.md](../../deploy/minipc/backups.md)), with `--host miniray`: AID's own folder, at most a
    day old, without root on `miniray` or a way into it from ThunderBox (#2831). The File Manager's store stayed on
    ThunderBox (`Main/aid-files`, [deploy/minipc/files-store.md](../../deploy/minipc/files-store.md)) and is not in
    those snapshots, so `--files-store /mnt/Main/aid-files` mounts it read-only too and its files count with the
    stack's `files/`. The store must hold its marker `.aid-files-store`: a store that is missing or not mounted fails
    the run, before Docker runs and again inside the measure, and the last measure stays. It never counts as empty. It checks that the output holds sizes alone and writes it over
    `data-profile.json` there at once. A failed measure leaves the last one, and one refresh runs at a time. The
    refresh refuses to run unless its file, `python-image` and their folders are root's alone, since root mounts
    that folder into the measure.
  - **The bots read it** through the host evidence's `/data-profile` (`thunderbox-2_api_read`; `apps/thunderbox`'s
    README), with when it was written. Nothing else of the host is opened for it.
  - **A pull request adopts it**, reviewed as any other. The release's builder does this before the release pull request,
    and anyone may do it sooner:

    ```sh
    # the answer of: async () => (await api.request({ path: "/data-profile" })).body
    python3 -I -B deploy/test/rehearsal/rehearsal.py adopt /tmp/measure.json
    ```

    `adopt` writes `data-profile.json` as `measure` prints it, and prints what grew. It refuses a measure that is not
    newer than the committed one, is another host's, or holds anything but sizes. The first measure of a host AID
    moved to is adopted with `--new-host <name>` (`--new-host miniray` after #2615), which says so in its output.
  - **A stale profile is flagged.** Each rehearsal's `summary.md` names the profile's version and `at`, and says
    `**Stale data profile:**` when it was measured more than `PROFILE_MAX_AGE_DAYS` (14) days before the run. That
    is a flag, not a finding: the verdict does not judge it.

  The operator's setup on ThunderBox, from merged `main` (`$checkout` a checkout of it on the host). First check
  that the copy is mounted and holds AID's stack: `findmnt /mnt/bulk/miniray/aid` shows it `ro`, and
  `cat /mnt/bulk/miniray/aid/slots/active` names a slot.

  ```sh
  sudo install -d -o root -g root -m 0755 /mnt/Main/aid-host/rehearsal
  sudo install -o root -g root -m 0644 "$checkout/deploy/test/rehearsal/rehearsal.py" /mnt/Main/aid-host/rehearsal/rehearsal.py
  sed -n '/static let pythonImage/{n;s/.*"\(.*\)".*/\1/p}' "$checkout/Packages/AIDBroker/Sources/UpdaterCore/Updater.swift" \
    | sudo tee /mnt/Main/aid-host/rehearsal/python-image
  sudo docker image inspect "$(cat /mnt/Main/aid-host/rehearsal/python-image)" > /dev/null || sudo docker pull "$(cat /mnt/Main/aid-host/rehearsal/python-image)"
  sudo /usr/bin/python3 -I -B /mnt/Main/aid-host/rehearsal/rehearsal.py refresh --stack /mnt/bulk/miniray/aid --host miniray \
    --files-store /mnt/Main/aid-files --out /mnt/Main/aid-host/rehearsal/data-profile.json
  ```

  The last command is the job: TrueNAS's System › Advanced › Cron Jobs, job 308, user `root`, daily at 04:30, that
  command without `sudo`. 04:30 is after the copy's daily snapshot arrives (taken at 23:59 on `miniray`, copied at the
  next quarter past). Its first run proves it: it prints `measured miniray (AID <version>) at …`. `thunderbox-2_api_read` of `/data-profile` then answers the
  measure. Repeat the first four commands from a newer `main` when `rehearsal.py`'s `measure` or the updater's
  `pythonImage` changes.

  Until 2026-12-03 the job measured ThunderBox's own stack, `--stack /mnt/Main/docker/aid --host ThunderBox`. After
  the move that folder is the way back (#2629), its AID stopped: it no longer changes, so a measure of it is old data
  with a new `at`. The job must never point there again while AID runs on `miniray`.

  Each run's `measurements.json` and `summary.md` give each phase's duration (seeding, the history's install, the
  baseline's timing, the check, the forced switch-back, the install), the updater's own stages of the check and
  install, and the disk the stack's file system used at the start and peak of each.

What the hand-run rehearsals of 0.24.2 and 0.24.3 checked beyond the check and the install is in it too (#2557):

- **The baseline's timing and its margin.** Before the check, the candidate's smoke script runs against the previous
  release on that data, with the flags the previous updater gives an install's live runs: one page at a time and its
  socket budget (`rehearsal.py live-flags` reads them from that release's `Updater.swift`). This is how "548/548
  answers, 77 s" was measured on production by hand. `baseline-timing.json` has the requests started and answered,
  the slowest, and how the run ended.
- **The switch back on a forced failure.** After a passing check, the candidate is installed once with its `aid`
  stopped when the install reaches `health`. The previous updater must switch back (`forced-status.json`), and the
  previous release must answer again before the real install runs.
- **Each built-in app's own proof.** An app in AID's catalog that ships `ci/rehearsal/proof.py` in its folder proves
  itself once the candidate's install has committed. The rehearsal installs it on the first release, so the history
  and the candidate carry it as production does. Then the proof adds the operator's catalog entries it needs
  (`proof.py catalog`), and proves itself through AID's JSON API as the person (`proof.py prove`). The results are
  collected in `proofs.json`, and every app with a proof must have passed it. The clock's proof
  ([`apps/clock/ci/rehearsal/`](../../apps/clock/ci/rehearsal/proof.py)) sets a timer and sees it delivered. A
  stand-in owner, run from the clock's own image and code, takes the place of a box: the clock is granted its
  `t3_thread_send`, and the owner's own automation calls `set_timer`. Its `sent` then lists `[timer] <note>` for the
  thread, the clock's event `timer` is recorded, and `list_timers` no longer lists the timer.
- **No limit on the whole of a check or an install.** The live baseline, the copy and the migrations grow with the data
  (docs/development.md, "Time limits on work that grows"), and the updater bounds each unit of them itself. The
  harness waits for as long as the updater answers that its work runs. It stops only when no updater has said so for
  `rehearsal.py silence`, which is the longest the updater's replacement at a commit (`replaceUpdater`) may take.
  That is a compose up of the new updater and its health polls, then, if those fail, the old one's again, each bounded
  by `Timing` and `DockerHost.requestTimeout`. The bound is taken from the source of both the running release and the
  target, whose successor performs the replacement, plus one poll interval and one request: 13924 s with this tree's
  limits. Running out of it is an incomplete rehearsal, which nothing judges, never a finding about the candidate.

[`ci/install-rehearsal.mjs`](../install-rehearsal.mjs) `verdict` judges that updater's `GET /v1/status`. It fails
the release on any of these:

- the status is not what a host upgrading from the previous release would show. Until an install commits, that is
  the previous release's updater with the previous release installed. After a committed install, the candidate's
  updater has replaced it, with the candidate installed and the previous release as its way back;
- a check or an install is still running;
- the newest check is missing, or is anything but `passed` with a whole smoke run (a refusal or a manual step
  included);
- any smoke check failed: a regression, a condition the previous release fails too, or a check the rehearsal cannot
  judge;
- an install that did not end `installed`, or ended with a manual step or a smoke condition;
- the install made to fail did not end `switched-back`, from the previous release, with the previous release
  installed and its updater answering. That install is judged here alone, never as an earlier attempt of the real one;
- a built-in app with a proof of its own did not prove itself, or a proof ran twice or for an app without one;
- the baseline's smoke did not run to its end, left a request it started unanswered, or its slowest request took
  more than half (`BASELINE_MARGIN`) of the socket budget each request has. 0.24.0's `/automations` took 70.5 s of
  90 s on ThunderBox (#2492). A check that fails on the previous release is not the timing's to judge: the install's
  baseline sorts conditions from regressions.

Only a manual step can be excused, by an entry in
[`ci/install-rehearsal-exceptions.json`](../install-rehearsal-exceptions.json): the version, the step's text (at
least 24 characters of it), the reason and the owner's decision (a GitHub link or `docs/decisions.md#<anchor>`). It
excuses the step, never the smoke. The updater stops at `checking` for a manual step, before anything runs, so the
harness performs the excused step and checks (or installs) again. Only an earlier attempt of the same version may
have stopped there, and only at excused steps; the newest must pass. An exception that matches no step of that
version's rehearsal also fails the release, so a stale one cannot linger.

**Where it runs** (#2557; Kristóf's decision of 2026-12-01 on #2557, which replaces the post stage decided on #2249): in
the release pull request's gate run, as the gate job `aid-gate-rehearsal`, on the rehearsal node. Gate tests the
release at the head it merges with, so nothing can merge underneath it, and no freeze of main or hand-run rehearsal is
needed: its result is the release's go.

- **The job** is kristofk/aid-zuul-config's: `final`, gate alone, AIDepartment alone, on the rehearsal node, with the
  secret `aid-rehearsal-tailscale`. It runs last in the release's gate (#2695): its VM's start, `aid-gate-start-rehearsal`
  (aid-zuul-config's), has soft dependencies on every other voting gate job ([`gate.mjs`](gate.mjs) `gateJobs`),
  staging's among them, and a release's gate runs no quarantine run, so ThunderBox runs one release VM at a time
  beside a drained k3s node (#2558). Its own guard refuses any other pipeline, project or job before the key is
  written. This repository's project lists it in gate (`zuul.d/project.yaml`), and the plan names it only for a list of
  changed files that has `VERSION` in it (`ci/affected.mjs`, `rehearsal`; `ci/zuul/gate.mjs`).
- **The candidate** is the one `aid-gate-aid-images` kept for this tree, the same record post promotes ("Promotion",
  above). The job's pre-run writes Zuul's artifacts `aid-release-candidate` to the node, and
  [`ci/zuul/rehearse.sh`](rehearse.sh) makes the release's index entry and digests from them
  (`node ci/install-rehearsal.mjs candidate`), as post records and promotes them.
- **Its images** come by digest through the rehearsal node's forwarder. That is ThunderBox's registry first; the scratch
  registry's `candidate/aid/<name>` serves what ThunderBox's lacks, never by tag (ThunderBox#148). So the updater pulls
  `127.0.0.1:5000/aid/<name>@<digest>` as the release's own policy names it.
- **The key** is written by the job's playbook to a 0600 file. [`deploy/test/rehearsal/run.sh`](../../deploy/test/rehearsal/run.sh)
  removes it right after the one tailnet sign-in, before any release's image runs, and the playbook removes it again,
  whatever happened.
- **The results**, everything run.sh writes (`verdict.txt` and `summary.md` among them), are in the build's logs under
  `rehearsal/`.
- **Its time.** Nothing bounds a whole rehearsal by its work: its waits end only when the updater goes quiet. So the
  job's timeout is a stated ceiling, the tenant's `max-job-timeout` (`deploy/zuul/server/config/main.yaml`, 7200 s):
  the one named exception to "Time limits on work that grows" (`docs/development.md`, Kristóf's decision of
  2026-12-02 on #2557).
  - The pre-runs have a `pre-timeout` of their own: the node's reset, the checkout, the guard and the candidate, none
    of which grows.
  - `rehearse.sh` gets what is left (`REHEARSAL_TIME_LEFT`: the timeout less the pre-timeout). It stops `run.sh` 60 s
    before then and reports the rehearsal **incomplete** (`verdict=incomplete`, exit status 4), apart from a failing
    verdict.
  - A run that used more than half of its time says so in `summary.md`, so the cap is raised before a release meets
    it.

**Off until a release shows it passing.** [`ci/install-rehearsal.json`](../install-rehearsal.json) says
`"required": false`. Until then the job runs on each release and reports its verdict, and the gate goes on whatever it
finds. A change of its own sets `"required": true` once a release's run has passed; from then on a release whose
install fails on production-shaped data fails its gate. The same file lists the versions never rehearsed from
(`withdrawn`: 0.23.0 and 0.23.1, which no host installed). Post rehearses nothing: `record` publishes what the gate
rehearsed.

## The credentials

- **The App `aid-release`** ([`deploy/zuul/job-secrets.md`](../../deploy/zuul/job-secrets.md)): its key is the secret
  `aid-release-github`, and never leaves the executor. Each stage gets a token made for it with only its permissions,
  for AIDepartment alone, revoked when the stage ends. The App needs **Contents: read and write** (it has it) and
  **Issues: read and write**, for the release's and the nightly's issues ([Turning it on](#turning-it-on), step 1).
- **The pusher**: Zuul's own OIDC token, the secret `aid-pusher` (no stored value: Zuul signs a token as each stage
  starts, for three hours at most, the tenant's maximum). Only the `push` stage hands it to the script.
- **The release key** (#180, [Release signatures](#release-signatures)): an Ed25519 private key in PEM, the secret
  `aid-release-signing` (t3c-artifex-prime's keychain item `zuul-release-signing-key`; kristofk/aid-zuul-config#43).
  Only the `record` stages of `aid-publish-apps` and `aid-release` get it, as the file `CI_RELEASE_SIGNING_KEY_FILE`;
  nothing prints it. Created 2026-11-28 on the owner's decision; its public half is the one `contracts/release-keys.json`
  lists.
- **The public registry's push token** (#180, [The public registry](#the-public-registry)): a token that may write
  `kristofk`'s packages (a classic PAT with `write:packages`; the App's tokens cannot write a user's packages), the
  secret `aid-ghcr-push` (keychain `zuul-ghcr-token`). Only the `push` stages get it, as the file
  `CI_PUBLIC_REGISTRY_TOKEN_FILE`. Not yet created: the owner's, with the packages' public switch.

### The pusher

ThunderBox's pusher, the registry's one writer, accepts GitHub's OIDC token today. For Zuul it accepts one more issuer,
and only this token of it (`ci/publish-image.mjs` sends it as the bearer, from `CI_PUBLISH_TOKEN_FILE`):

| Claim | Value |
| --- | --- |
| `iss` | `http://web.zuul.svc.cluster.local:9000`, zuul-web in the cluster, with its keys at `<iss>/oidc/jwks`: set on the secret (`iss`), and allowed by the tenant (`allowed-oidc-issuers`, #1637). Zuul's default would be `[web] root`, AID's Zuul UI's address, which the pusher neither trusts nor reaches |
| `aud` | `thunderbox-registry`, as GitHub's tokens have it (`CI_PUBLISH_AUDIENCE`) |
| `sub` | `secret:aid/github.com/kristofk/aid-zuul-config/aid-pusher`: the tenant, the config project and the secret. No pull request can name that secret (Zuul: "Secrets must be defined in the same project in which they are used") |
| `pipeline` | `post` |
| `job-name` | `aid-publish-apps`, `aid-release` or `aid-publish-images` |
| `exp` | at most three hours after `iat` |

The test bed's check 12 has Zuul 14.3.0 sign such a token in `post` and checks each claim, and its signature against
Zuul's published keys ([`README.md`](README.md), "The test bed"). The change to the pusher is ThunderBox's (its
repository holds the pusher).

**Where it fetches the keys.** In the cluster, from Zuul's web: `http://web.zuul.svc.cluster.local:9000/oidc/jwks`.
The namespace `zuul` lets in only what its policies name ([`deploy/zuul/namespace/networkpolicy.yaml`](../../deploy/zuul/namespace/networkpolicy.yaml)),
so AIDepartment's policy `web-pusher` lets the pusher, the pod `pusher` in `arc-release`, reach `web`'s port 9000, and
no other pod of another namespace (#1601). The pusher's egress to it is ThunderBox's. Without both, every `push` stage
is refused with 401: the pusher cannot fetch the keys, so the token's key is not one of the issuer's. ThunderBox also lets the post node reach the API for the image check and the pusher
([`deploy/zuul/post-node/README.md`](../../deploy/zuul/post-node/README.md), "What ThunderBox grants"). Its image assembly runs on the farm; it uploads the resulting OCI layout directly to scratch.

### After an OIDC signing-key replacement

Zuul 14.3.0 uses `<algorithm>-<version>` for `kid` in both the signed token and JWKS
([executor](https://opendev.org/zuul/zuul/src/tag/14.3.0/zuul/executor/server.py), `_generateOidcTokens`;
[web](https://opendev.org/zuul/zuul/src/tag/14.3.0/zuul/web/__init__.py), `_generateJwkDict`).
Its [key storage](https://opendev.org/zuul/zuul/src/tag/14.3.0/zuul/lib/keystorage.py),
`OIDCSigningKeys.rotateKeys`, increments the stored version during ordinary timed rotation and retains
overlapping keys for the maximum token lifetime. Deleting/recreating that state starts the version at zero:
`RS256-0` can then identify different public keys before and after recovery. It is a version within that
keystore's lifetime, not a hash. There is no configurable `kid` prefix/hash in these code paths; changing only
the JWKS response would break the match with the token header. Prefer normal versioned rotation with preserved
ZooKeeper state over deleting keys for routine maintenance. A compromise can still require immediate deletion.

After replacing signing keys, including a keystore recovery that regenerates them (#1964), the admin
([Who does what](../../deploy/thunderbox/build-farm.md#running-the-farm)) completes these steps from clean, merged configuration. This is live shared infrastructure work:
an unmerged runbook change does not authorize a restart or another rotation.

1. Record the replacement's completion time in UTC and save the **public** JWKS before/after where available.
   Compare public key material (`n`/`e` for RSA), not just `kid`. Never export a bearer token or private key into logs.
   Check the current keys from a box:

   ```sh
   curl -fsS http://zuul-web:9000/oidc/jwks | jq '.keys[] | {kid, alg, kty, n, e}'
   ```

   The admin also checks the issuer URL from the pusher's network as described above. A reachable JWKS from a box
   alone does not prove the pusher can fetch it. Confirm scheduler, executor and web have converged on the replacement
   keys before retrying publishing.
2. Refresh the **pusher's** cached JWKS for the configured Zuul issuer, even when the advertised `kid` is unchanged.
   If its deployed implementation has no cache-invalidation operation, restart the pusher workload in `arc-release`
   through ThunderBox's runbook and wait for its rollout/readiness. Clear every serving replica's cache. Restarting
   zuul-web or the publishing node does not clear a consumer's in-memory cache. This box's tenant credential cannot
   administer `arc-release`; ask the ThunderBox admin, rather than broadening the bot's permissions.
3. Let the next normal `post` run publish an image, or have the admin replay the failed push, once Kristóf decides
   it, through [Running a publishing job again](#running-a-publishing-job-again). Record the build UUID, source SHA, UTC time,
   pushed image and returned digest in the issue. Read the logs as well as the API result:

   ```sh
   curl -fsS 'http://zuul-web:9000/api/tenant/aid/builds?pipeline=post&limit=20' |
     jq '.[] | {uuid, job_name, result, start_time, log_url}'
   # Use the chosen build's log_url under the log forwarder, not zuul-web:
   curl -fsS 'http://zuul-logs:8080/logs/<date>/<build-uuid>/job-output.txt'
   ```

   Require a real `push` stage after the recorded replacement time, successful pusher acceptance and returned digest;
   `SUCCESS` with no unpublished images is a no-op and does not test authentication. For app images also check that
   `record` indexed that digest. If authentication still fails, inspect the pusher's verification/fetch error and
   issuer reachability before replaying again; do not weaken issuer, audience, subject, pipeline or job restrictions.

A consumer-side improvement belongs in ThunderBox's pusher: on a signature failure with a cached matching `kid`,
invalidate/refetch the configured issuer's JWKS and retry verification once, retaining every claim check. Bound and
rate-limit refreshes (including concurrent failures) so invalid tokens cannot cause unlimited fetches. A failed fetch
or second verification must fail closed. This is a follow-up design, not a claim that the deployed pusher already
implements it; until verified there, the explicit refresh/restart is required after key replacement.

## The release index

The index branch `release-index` now holds the whole Pages site in each commit: `index.json`, the page that asks
crawlers not to list it, `robots.txt`, and `.nojekyll` (`ci/release-index.mjs`, `siteFiles`). So GitHub Pages can serve
the branch as it is, and no job deploys it: GitHub's Pages deployment API takes only an Actions artifact and an Actions
OIDC token, which no other CI has. The address stays `https://kristofk.github.io/AIDepartment/index.json`.

Pages then builds the branch itself, with its own workflow (`pages-build-deployment`) running from `release-index`,
in the `github-pages` environment, whose branch rule must allow `release-index` (step 5). What starts that build:

- **A record by Zuul's jobs**: their push, with the App's token, starts it.
The App's push starts GitHub's generated `pages-build-deployment` workflow on `release-index`.
That GitHub-owned workflow is the one automation that stays: Pages needs it to serve the branch.
There is no checked-in workflow YAML and no Actions artifact handover. The old dispatch/deploy
workflow is removed only after #1350 step 5 proves branch publication works.

One thing changes: a merge that changes how the site is written (`ci/release-index.mjs`) shows on Pages at the next
record, not at once (#972's re-deploy).

## Release signatures

The record stages sign the index they write (#180, [`ci/release-signatures.mjs`](../release-signatures.mjs);
`contracts/application.md`, "Release signatures"). While [`contracts/release-keys.json`](../../contracts/release-keys.json)
lists no key, nothing is signed and nothing is needed. Once it lists one, every record needs `CI_RELEASE_SIGNING_KEY_FILE`
and refuses to write the index without it, or with a key that is not the newest listed one. Each record then signs, with
that key, the references it publishes and every listed reference the key has not signed yet whose digest the release
registry (`CI_RELEASE_REGISTRY`, read-only) has for its tag; one the registry does not back stays unsigned and is
named in the log. Earlier keys' signatures stay. A post job that publishes no version still signs: the apps job's
`record`, with no app to record, runs `node ci/release-index.mjs migrate`, which commits the signatures and public
registry the index lacks, and nothing when it lacks none. So the merge that publishes a key signs the index at once. `node ci/release-signatures.mjs verify <index.json>` lists every
reference no published key signed.

**Turning it on** (done for the first key, 2026-11-28, #180; the same steps for a new one):

1. Generate the key straight into the keychain, never on disk outside a pipe:
   `openssl genpkey -algorithm ed25519 | aid-keychain set zuul-release-signing-key`.
2. Its public half: `aid-keychain get zuul-release-signing-key | node ci/release-signatures.mjs public-key /dev/stdin`.
   A pull request adds it first in `contracts/release-keys.json`; a host trusts it only once its policy lists it.
3. aid-zuul-config: the secret `aid-release-signing` from
   `deploy/zuul/encrypt-secret.sh aid-release-signing key=<(aid-keychain get zuul-release-signing-key) …`, given to the
   `record` playbooks of `aid-publish-apps` and `aid-release` as the file `CI_RELEASE_SIGNING_KEY_FILE`. It merges before
   or with step 2's pull request: a record after step 2 without it fails.

## The public registry

Every image the index lists is published to `ghcr.io/kristofk/<repository>:<version>` too, by the same digest (#180,
[`ci/public-registry.mjs`](../public-registry.mjs), [`ci/public-registry.json`](../public-registry.json)). The `build`
stages keep the index's head (`snapshot`). The `push` stages, after the pusher, copy each image byte for byte from the
release registry (`copy`: the manifest and every blob the public registry lacks, then the tag; the public registry
must answer the same digest), then every image of that snapshot it lacks (`mirror`). The `record` stages then name the
registry in the index (`registry`). A version the public registry has with another digest is refused, never moved. A
copy that fails fails the app (the release: the job), as a failed push does.

While `publish` is `false`, nothing of this runs and the index names no public registry: private packages would count
against GHCR's storage and transfer quota, and no host without credentials could pull them anyway.

**Turning it on** (the owner's, with making the repository public):

1. A classic PAT of `kristofk` with `write:packages` (only he can make it): `aid-keychain set zuul-ghcr-token`.
2. aid-zuul-config: the secret `aid-ghcr-push` (`deploy/zuul/encrypt-secret.sh aid-ghcr-push token=<(aid-keychain get
   zuul-ghcr-token) …`), given to the `push` playbooks of `aid-publish-apps` and `aid-release` as the file
   `CI_PUBLIC_REGISTRY_TOKEN_FILE`. ThunderBox's proxy must let the post node reach `ghcr.io` and its blob storage
   (`pkg-containers.githubusercontent.com`) for pushes.
3. A pull request sets `"publish": true`. Its own post job mirrors every listed image (the apps job's `push`, with no
   version to publish, still runs `mirror`), and its `record` names the registry (`migrate`).
4. On GitHub, each package `aid/<name>` under `kristofk`: visibility **public** (a UI-only switch). Public packages
   are free; GHCR counts nothing against the quota for them.

ThunderBox keeps pulling from its own registry, with no token, unchanged.

## Which CI publishes

`ci/publisher` names `zuul`. It stayed a fail-closed guard through the cutover (#1355, closed on
2026-11-17), and still is one: trusted publishing and nightly jobs refuse to run if it names another system. No
Actions publishing workflows remain after this switch. Changing the marker alone is therefore
not a rollback after #1355: restore the pre-cutover workflows/settings as described in [cutover.md](cutover.md).

## Turning it on

The pre-cutover procedure owned by #1350. *#1350's completed record: #1350 closed on 2026-11-16, and its steps below
are history, not current jobs.* It ran before the workflow-removal PR merged, from the pre-cutover checkout, which
still had its transition workflows. In order, each step only once the one before was done. Each says whose it was.

0. **The post node's memory** (Kristóf's decision): ThunderBox's documented node budget is full (14336 of 14336 MiB),
   and the post node requests 128 MiB more. Raise the node's cap by that, or give it up elsewhere
   ([`deploy/zuul/post-node/README.md`](../../deploy/zuul/post-node/README.md), "Its share of the node").
1. **The App's permission** (Kristóf): in `aid-release`'s settings, add **Issues: read and write**, and accept it on
   the installation. Check: aid-zuul-config's `aid-release-credentials` still passes on the next merge.
2. **The post node** (the admin, after a heads-up to the orchestrator): [`deploy/zuul/post-node/README.md`](../../deploy/zuul/post-node/README.md),
   "Applying it", with `deploy/build-farm/images/admission.yaml` applied first. The Bazel image migration's token,
   network and retirement sequence is in [the image runbook](../../build/images/README.md#rollout-after-merge).
3. **ThunderBox's grants**: the post node's API and pusher reach, its binding in the image-check namespace, direct
   scratch registry upload access and the pusher's acceptance of Zuul's token. No `BUILDKIT_HOST` is consumed.

   With these, the admin applies `zuul`'s namespace for its policy `web-pusher` (#1601), from a checkout of `main` that
   has it: `kubectl kustomize deploy/zuul/namespace | ssh thunderbox 'sudo docker exec -i ci-k3s-1 kubectl apply -f -'`.
   It must be live before step 6, not before step 4: while `ci/publisher` names Actions, the jobs push nothing. Check:
   from the pusher's pod, `wget -qO- http://web.zuul.svc.cluster.local:9000/oidc/jwks` lists Zuul's keys, and from a
   pod in another namespace, `zuul-nodes` for one, the same `wget -T 5` cannot connect.
4. **aid-zuul-config** (the orchestrator merged, after the other bot's review): the post node in `providers.yaml`'s
   provider with its host key, `publish_endpoints` and `zuul_web_root` set in `zuul.d/publish.yaml`, and the project
   stanza that runs its jobs, which that file gives in a comment: until this step no project runs them. Its `check`
   loads them; after the merge `/api/tenant/aid/config-errors` is `[]`, and the next merge into `main` runs
   `aid-publish-apps` and `aid-release`, which publish nothing while `ci/publisher` names Actions. Check: both pass,
   and their `build` stage's log says so.
5. **Pages from the branch** (decided by Kristóf on 2026-11-15, `docs/decisions.md`, with `contracts/application.md`,
   "The release index", saying so), Kristóf's, in this order:
   1. Let the `github-pages` environment deploy from `release-index`, keeping `main`, which `release-index.yml` still
      runs from: `gh api -X POST repos/kristofk/AIDepartment/environments/github-pages/deployment-branch-policies -f
      name=release-index -f type=branch`. Check: `gh api
      repos/kristofk/AIDepartment/environments/github-pages/deployment-branch-policies --jq '[.branch_policies[].name]'`
      lists `main` and `release-index`.
   2. Settings › Pages › Build and deployment: **Deploy from a branch**, `release-index`, `/ (root)`.
   3. Check, before step 6: `gh workflow run release-index.yml --ref main`. Its run says "Pages is asked to build it",
      a `pages-build-deployment` run from `release-index` follows and succeeds (`gh run list --workflow
      pages-build-deployment`), and `curl -sf https://kristofk.github.io/AIDepartment/index.json` gives the branch's
      `index.json`. The branch holds the whole site from its first record after #1550; before that it has
      `index.json` alone, which Pages serves as it is.

   Undo: Settings › Pages back to **GitHub Actions**, then `gh workflow run release-index.yml --ref main`, which
   deploys again.
6. **The switch**: a pull request that sets `ci/publisher` to `zuul`. From its merge, Zuul publishes, and Actions'
   publishing jobs do nothing.
7. **Seen to work** (#1350's "Done when"): an app's change merged, and a patch release (`VERSION` and `CHANGELOG.md`),
   published by Zuul's jobs; the index lists both with the digests the pusher returned, and Pages serves it.

Undo: a pull request setting `ci/publisher` back to `actions`; Actions publishes again from its merge, and its
records reach Pages through `release-index.yml`'s build request ([The release index](#the-release-index)).

## Making a config-project merge live

Merges into `aid-zuul-config` automatically reconfigure tenant `aid` through the config project's
**push** webhook. [#1642](https://github.com/kristofk/AIDepartment/issues/1642)'s ingress fix and
idle-delivery watch retired the per-merge manual reload workaround from
[#1640](https://github.com/kristofk/AIDepartment/issues/1640).

After Kristóf merges there, the admin ([Who does what](../../deploy/thunderbox/build-farm.md#running-the-farm))
confirms the configuration is live before re-enqueuing publishing or relying on it, with the
[`kadmin()` wrapper](../../deploy/thunderbox/zuul.md#running-zuul) to read scheduler logs
(`kadmin -n zuul logs deploy/scheduler --since=5m`). Look for the new
`Loading configuration from kristofk/aid-zuul-config/zuul.d/<changed-file>@main` lines and
`Tenant reconfiguration complete for aid`, then check `/api/tenant/aid/config-errors` is `[]`
through the [Zuul app or a tenant box](../../deploy/thunderbox/zuul.md#health-and-the-maintenance-window).
A successful PR `check` or empty config errors alone does not prove freshness. Check the intended
behavior too, such as the next publishing build's pusher acceptance.

If automatic reload is missing, correlate the App's **push** delivery GUID and UTC time with
Funnel, forwarder, web and scheduler logs. Follow
[Recovering failed GitHub deliveries](../../deploy/thunderbox/zuul.md#recovering-failed-github-deliveries)
to inventory failures across both repositories and redeliver only GUIDs with no successful attempt.
For a missed `post` push, use the procedure below.

## Retries and the operator's page

*#2594.* What `post` must do after a merge, the release's GitHub Release, index entry and signatures and the apps' index
records, does not wait for a person when a service it reaches is briefly away.

- **Each step is retried.** Every step of `push` and `record` (and the release plan's, and the reports') that reaches
  GitHub, the pusher, a registry or the index branch runs through `retry` in [`publish/job-env.sh`](publish/job-env.sh):
  at most three attempts, 30 seconds and then 60 apart (`CI_RETRY_ATTEMPTS`, `CI_RETRY_DELAY_SECONDS`). Zuul's
  `attempts` cannot do this: Zuul runs a job again only when its pre-run fails or its node is lost, never after a run
  playbook failed. A step that exits 3 refused (`aid-release.mjs plan` or `unreleased`: the version released already,
  the changelog; `github.mjs release`: the tag at another commit) and is not retried.
- **Each step is idempotent,** so a retry, or a whole rerun for the same push, changes nothing that an earlier attempt
  finished: the pusher copies the same digest to the same tag; the public registry's copy and mirror converge;
  `github.mjs release` finds a release it published at the built commit, with this entry, and returns it (a lost
  answer); `aid-index.mjs record` and `release-index.mjs record` find the version listed with the same content and make
  no commit; `release-candidate.mjs forget` runs only after `record`, so a rerun promotes the same candidate.
  `ci/zuul-publish.test.mjs` runs each stage again after a failure and checks that.
- **An unfinished release is finished by a rerun.** The GitHub Release is published last, after the images were pushed
  and the rehearsal passed, and publishing creates its tag. A run that failed after it, in the index record, leaves the
  tag at the merged commit and no index entry. The next run's plan sees exactly that state (`aid-release.mjs`
  `releaseState`: the tag at this push's commit, the index without the version) and says `finish=true`: `build` takes the
  entry the GitHub Release carries (`github.mjs entry`) and its digests, `push` pushes nothing, and `record` records the
  index entry and nothing else. A tag at any other commit, or a version the index lists, is refused as before.
- **A failure that lasts pages the operator.** The job's `report` stage opens or comments on its issue (the release's
  `AID release <version> failed`; the apps' `App publishing failed at <commit>`), then comments a `Question:` with the
  one command that runs post again, and adds `waiting:owner`, removing it first if it is on, which starts an operator
  run for the issue (#2609, the shared skill `answer-owner-question`). The command is the zuul app's `enqueue_ref` on
  the instance `zuul-reports`, `{"newrev": "<the push's commit>"}` (below). A refusal by the plan asks nothing: running
  it again would be refused the same way. If the rerun fails too, its report finds the first question for that push
  and asks for a builder's issue instead of another run. Each question carries the push and the build, so a retry of
  the report asks nothing twice.

## Running a publishing job again

A failed `post` item runs again as its push is enqueued once more, through zuul-web's admin API
([`deploy/zuul/web.md`](../../deploy/zuul/web.md), "The admin API", #1616). A bot granted the zuul app's tools does it
with `enqueue_ref` and the push's new revision, `{"newrev": "<after>"}` (#2566; [`web.md`](../../deploy/zuul/web.md),
"The zuul app's admin tools"): the app takes `<before>` and the ref from Zuul's record of the failed run, and refuses a
commit whose last post run succeeded or is still queued. Otherwise the admin runs it from clean merged main through
`ssh thunderbox`, as below, and a bot asks with a `Blocked:` comment on its issue or pull request. Bots cannot exec in
web or read its signing Secrets; do not restore those rights to retry publishing. `<before>` and `<after>` are the push's, both full SHAs: the failed buildset's `refs[0].oldrev` and
`refs[0].newrev`, which a box reads with `curl -s 'http://zuul-web:9000/api/tenant/aid/buildsets?pipeline=post&limit=5'
| jq '.[] | {uuid, result, refs}'`.

```sh
ssh thunderbox 'sudo docker exec -i ci-k3s-1 kubectl -n zuul exec -i deploy/web -- sh -s <who> enqueue-ref --tenant aid --pipeline post \
  --project kristofk/AIDepartment --ref refs/heads/main --oldrev <before> --newrev <after> ' < deploy/zuul/admin-api.sh
```

It prints nothing but zuul-admin's deprecation warning, and exits 0, once Zuul has the event; a new `post` buildset for
`<after>` then shows in `buildsets?pipeline=post`. It runs every `post` job again for that push, not only the failed
one: the credentials, the apps and the release. Each starts from `build`:

- **An app not published** (its `push` failed): the run promotes the gate's candidate again, within its retention
  ([Promotion](#promotion)), or builds it again while `ci/image-promotion.json` allows it, and publishes it. For a version already in
  the registry, the plan prepares its declaration with that exact digest and `record` fills its missing index entry,
  without rebuilding or replacing the tag. Every post push checks for missing current-version entries, so an unrelated
  merge repairs earlier omissions too. A version already indexed is skipped; retrying the job creates no index
  commit for it. If a selected payload change keeps an already indexed version, the build log and summary say
  that publishing the payload requires a version bump. A selected version whose declaration or digest conflicts with its
  existing index entry fails and needs a version bump. Historical versions need replay of their original source.
- Registry lookups use anonymous HEADs against `CI_RELEASE_REGISTRY` (default `http://172.31.250.1:5002`), the host's
  read-only registry, directly rather than through the public proxy. Only HTTP 404 means unpublished: authentication,
  transport, timeout, server and malformed-digest errors fail the plan before any image is built or pushed.
  Apply the merged [`post-node` policy](../../deploy/zuul/post-node/networkpolicy.yaml) through its
  [runbook](../../deploy/zuul/post-node/README.md#applying-it) before relying on recovery. If the first post runs
  before that rollout, its lookup fails safely; the admin replays it after applying the merged policy.
- **A release not published**: the run promotes the gate's candidate again ([Promotion](#promotion)): `forget` runs
  only after `record`, so a failed release's candidate is still there. Without one it builds anew while
  `ci/release-promotion.json` allows it. Once its GitHub Release exists at the pushed commit and only the index lacks
  it, the run finishes it: it records the entry the GitHub Release carries, and builds, promotes and pushes nothing
  ([Retries and the operator's page](#retries-and-the-operators-page)). Once the index lists it, the plan refuses the
  version, a tag never moving.
