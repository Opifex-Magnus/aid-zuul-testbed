# CI admission by memory (#2558)

*Built, and **off again** since 2026-12-02 (see Rollout). The owner's plan it serves, with its measurements: section 6 of
`internal/research/thunderbox-memory-budget.md`; ThunderBox's budget: its `host/memory-budget.json`. The code:
`deploy/zuul/server/launcher/bounded.py` (`admission`, `available`, `admit`, `adopt`), tested in
`deploy/zuul/server/launcher/test_bounded.py`.*

## The rule

Every CI job runs in a pod the launcher creates from its namespace's `PodTemplate/job-node`
([disposable-nodes.md](disposable-nodes.md)). ThunderBox has 31 GiB, and the owner chose to keep it (2026-12-01):
outside a release, CI admits a job by the memory the host actually has, not by limits, and accepts a rare retryable
OOM in check or gate. Inside a release freeze only the release's own work runs (#2567), so it can't be hit.

The launcher starts a job pod only when

> the host's `MemAvailable` − the expected peak of the job pods it started in the last `rampSeconds` − this pod's
> expected peak ≥ `floorMiB`

Otherwise the pod is not created and the request waits in `START`, as it does on a ResourceQuota rejection: rechecked
every five seconds, without using its launch timeout and without failing.

- **`MemAvailable`** comes from `/proc/meminfo`, which a container on the k3s node sees unchanged (the host's).
  An unreadable value fails the launch visibly; the launcher never guesses.
- **Pods just started count by their expected peak**, because `MemAvailable` sees them only as they grow. After
  `rampSeconds` they count through `MemAvailable` itself.
- **`floorMiB`** is the runbook's stop line, 3072.
- **A pod's ramp reservation lasts only while it may exist.** A definite refusal of the create (a 4xx other than 409,
  a ResourceQuota rejection among them) releases it, so the retry is admitted on the same memory; a 409 (the pod exists),
  a 5xx or status 0 (the client's transport failure: it may exist) keeps it. A retry never counts its own reservation.
- **Expected peaks** are per namespace. Until a week of each job pod's `memory.peak` says otherwise: 2048 for a check
  pod (`zuul-nodes`) and 4096 for a gate, gate compute or post pod ([Measuring](#measuring-2694)).

## Priority

When several pods wait, they start in this order:

1. Pods in the gate, gate compute and post namespaces before check pods (`zuul-nodes`).
2. Then the oldest node request first.

For its first 60 seconds of waiting (`ORDER_HOLD`), a pod also waits for any earlier-ranked waiter, even if it would fit
itself, so a large gate pod gets the first chance at memory that frees. After a pod has waited 60 seconds itself, it
starts as soon as it fits, however many gate pods arrive after it: the bound is its own wait, which nothing renews. Without the bound, a busy gate always had a pod waiting and no check pod started for hours
(2026-12-01, #2558); a release runs alone in its freeze, so it doesn't need a stricter order. A waiter not seen for 30 seconds (it rechecks every 5) has gone, its request cancelled or
failed, and stops holding others back. The rank is the namespace, not the pipeline: Zuul 14.3's `ProviderNode` carries
neither its request's pipeline nor its priority. One launcher runs (`deploy/zuul/server/launcher.yaml`: one replica,
`Recreate`), so the order is kept in its process.

**Only a new pod is admitted.** A node whose pod already exists (a retry after an uncertain create, or a launcher
restart) adopts it first, with the same identity check as before, and is never queued behind a waiter: otherwise a
running pod could wait behind a waiter that needs its memory.

## Rollout

**Off.** It was on from 2026-12-01 22:37Z, when `deploy/zuul/server`'s `job-admission` ConfigMap was applied, until it
starved check jobs: while the gate ran, a waiting gate or post pod outranked every check pod and none started, with
8 GiB available and memory pressure 0 (#2558, 2026-12-02 00:41Z). This change removes the generator entry so main
matches the cluster, where the ConfigMap is deleted. The launcher code stays; without the file it admits as before.

**On two hosts it stays off** (#2626): it reads the launcher's own host's `/proc/meminfo`, which is the mini PC's
there, so it would admit ThunderBox's jobs by the mini PC's memory. Coming back needs each node's own figure, read from
that node, the mini PC's bounded by `ci-k3s-1`'s `memory.max` − `memory.current`
([two-hosts.md](two-hosts.md#job-slots)); the job slots ([cluster.md](../../deploy/minipc/ci/cluster.md#job-slots))
bound how many jobs each node takes meanwhile.

Before it comes back on: a rule that can't starve a class (done: the waiting order is bounded, "Priority"), and
expected peaks measured, not guessed (#2694: a week of each job pod's `memory.peak`, [Measuring](#measuring-2694)).
`launcher/admission.json` keeps the first figures; switching on is the generator entry again:

```yaml
  - name: job-admission
    files:
      - launcher/admission.json
```

## Measuring (#2694)

**The record.** aid-zuul-config's base job writes `job-memory.json` into the logs of every job on a pod node (a label
`aid-…-pod-node`; the staging and rehearsal VMs get none): `playbooks/base/memory-start.yaml` at the end of its
pre-run, `playbooks/base/memory.yaml` as its first post-run, after every playbook of the job's own and before the logs
are stored. It holds the node's `label`, the `job`, `pipeline` and `build`; `start` and `end`, each a time and the
host's `MemAvailable` line from `/proc/meminfo` (`start` is null if the pre-run didn't write it); and `cgroup`, the
pod's `memory.peak`, `memory.max` and `memory.events` as the kernel gives them. A job pod has one container, and inside
it `/sys/fs/cgroup` is that container's cgroup, so `memory.peak` is the pod's peak over the whole job, page cache
included (the Bazel jobs' own `memory-after.json` reads the same file, [gate.md](gate.md)). A record that can't be made
is skipped and fails no job. It is measurement, not a control: a job could overwrite its own.

**The figures.** [`memory-peaks.mjs`](memory-peaks.mjs) reads the records of a window of days from the log store
(`http://zuul-logs:8080/logs` from a box, [deploy/zuul/web.md](../../deploy/zuul/web.md); 30 days are kept) and
prints, for each class, its peaks (min, 5th, 50th, 95th percentile, max), its pods' limit, its `oom_kill` events and
each job's largest peak; the host's `MemAvailable` at job starts with no other job pod running (idle) and with one
(busy); and the figures that follow:

```sh
node ci/zuul/memory-peaks.mjs --since 2026-12-03 --until 2026-12-09            # the report
node ci/zuul/memory-peaks.mjs --since 2026-12-03 --until 2026-12-09 --write    # and the figures into launcher/admission.json
```

- **`expectedMiB`**: a class's largest peak plus 10%, rounded up to 256 MiB, never above the largest `memory.max` its
  pods had in the window (a pod can't pass its own limit, so the cap never falls below a peak seen, even across a change
  of the pods' template, which the report notes; a pod with no limit takes the cap away). A class with fewer than 20
  records keeps its figure, and the report says so.
- **`floorMiB`**: no higher than the runbook's stop line (the current floor, 3072), and no higher than leaves the
  largest `expectedMiB` admissible at the host's ordinary idle `MemAvailable`, the 5th percentile of the idle starts,
  rounded down to 256 MiB. A start is idle only when no other record's pod started in the same second or earlier and
  had not yet ended (the times are to the second, so a tie is counted busy). So an idle host admits any pod: on 2026-12-02 it had 5708 MiB with no job running, less
  than a gate pod's 4096 + 3072, and no gate pod could start (#2558). Fewer than 20 idle starts keep the floor.
- **`rampSeconds`** stays.

A build whose record can't be read, or isn't what the producer writes (each time, `MemAvailable`, `memory.peak`,
`memory.max` as bytes or `max`, `memory.events` with `oom_kill`, the names; only `start` may be null), is listed under
`unreadable` with its reason, never measured from or dropped silently, and `--write` writes nothing while there is one. `ci/zuul-memory.test.mjs` (`//:node_ci_zuul-memory`) holds the rules, the record's
shape and the label-to-namespace map (`LABELS`) to the launcher's namespaces.

## Tests (`test_bounded.py`, with the pinned Zuul 14.3 runtime, as `ci/zuul/testbed/run.sh` runs it)

- without the file, no memory is read and nothing changes; the earlier tests pass unmodified;
- a pod starts only while `MemAvailable` covers its expected peak above the floor, and waits in `START` until it does;
- a quota rejection releases the pod's ramp reservation, so the retry starts once the quota clears; an uncertain create
  (a 5xx, or status 0) keeps it, and the retry doesn't count it twice;
- pods started in the ramp count by their expected peak until it ends;
- a waiting gate pod starts before a waiting check pod that would fit, but only for the check pod's first 60 s of
  waiting: after that it starts though gate pods still wait, even with a new gate pod arriving every 55 s; within a class
  the older request goes first;
  a waiter gone for 30 s no longer holds others back;
- a resumed node adopts its existing pod before admission; a pod of another node under its name is a collision;
- invalid figures and an unreadable `MemAvailable` fail visibly, before any pod is created.
