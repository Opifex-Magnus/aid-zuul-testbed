# Gate compute storage and diagnostic retention

The full job's settings live in [jobs.yaml](zuul.d/jobs.yaml). It disables the
expanded-contents cache, and its repository cache is the read-only CI download store
(or links to it), so no downloaded blob is duplicated beside extracted inputs. See
[the CI download store](../../deploy/zuul/downloads/README.md)
and [gate diagnostics](gate.md#the-full-job-on-a-build-node).

## Compact execution logs

Bazel generates `~/zuul-bazel-diagnostics/execution.log` on the node with
`--execution_log_compact_file`. It contains zstd-compressed ExecLogEntry protobufs.
Generation on the node does not guarantee retention in fetched job logs:
`ci/bazel-job.py` copies it intact only when it fits both the per-file allowance
and remaining total budget from [bazel-log-budget.json](../bazel-log-budget.json).
It never truncates this binary log or substitutes a text preview.

In the measured cold full run, the compact log was **4250979 bytes**, exceeding
that budget's current **4194304-byte (4 MiB)** per-file cap, so it was omitted
intact from fetched logs. RPC/BEP diagnostics and bounded test reports were still
fetched. Smaller compact logs can fit: a warm prototype was under 1 MiB. Check
`logs/bazel/manifest.json` for each run's original sizes and fetched or omitted
status; an omitted trace is not evidence of zero actions.

Complete full-job execution traces would need a separately reviewed, still-bounded
allowance. Do not implicitly increase the shared total fetch budget (currently
32 MiB, including the manifest and reserved flake summary) to retain them.

The general wrapper keeps its tested legacy JSON export path because older or
ad-hoc callers can invoke it with JSON execution-log flags. Small JSON logs are
compressed; oversized JSON can produce a marked head/tail preview under the same
budget. The current full job selects compact logging, not that JSON path.
`ci/bazel-job.test.mjs` covers both legacy JSON export and compact copy/omission.

## Evidence lifetime

The [historical storage investigation](../../internal/research/gate-compute-storage-1867.md)
keeps the committed aggregate measurements, comparison method and reproduction
context in `internal/`. [Issue #1867](https://github.com/kristofk/AIDepartment/issues/1867#issuecomment-7041163641)
also preserves the public invocation, final allocation traversal and aggregate
results. These records survive loss of the builder's local files.

The raw investigation paths
`/tmp/1867-storage-evidence/no-cache-compact-final/{command.json,sizes.jsonl,run.log}`
were ephemeral builder-local scratch files, not retained CI artifacts or a durable
archive. They may no longer exist; reproducing the measurements requires a new
isolated run. This documentation does not change capacity or release a gate; #1926's
routing hold was released separately, and #1926 merged on 2026-11-20.

## Nightly uses the same home budget (#2167)

The nightly moved onto this compute pool but runs through `aid-script`, bypassing
`aid-bazel-everything`'s flags. Its node rc
already selects minimal outputs, so adding minimal alone cannot fix the eviction.
It retains the default writable repository cache and expanded contents measured in the
[historical investigation](../../internal/research/gate-compute-storage-1867.md): the measured 13.7 GiB baseline exceeds the same 11 GiB home limit. There is
no configured action disk cache. The simulator removes its private checkout and
output root before the full suite starts.

`publish/nightly.sh` now indexes the same read-only downloads and disables both
writable repository caches for `test //...`. It also explicitly selects minimal
outputs and the full job's 3 GiB heap. The nightly adds no large execution log;
no pod, quota or node image changes are needed. The full suite still disables
cached test results, and either simulator or suite failure fails the job.
`aid-nightly` sets `attempts: 1`: an unreachable/evicted node ends that night's
build rather than occupying the only compute slot for two more identical tries.
This also forgoes automatic retries for transient unreachable nodes.

The historical full-graph measurement supports this policy; it is not a new
measurement of nightly's uncached run. The next periodic run after merge is the
production confirmation of its peak usage and completion.
