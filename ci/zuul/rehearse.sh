#!/usr/bin/env bash
# The gate job aid-gate-rehearsal's step (#2557; ci/zuul/publish.md, "The install rehearsal"): on the rehearsal node,
# from the release pull request's checkout as gate prepared it, the candidate aid-gate-aid-images kept for this tree is
# installed over the previous release on a production-shaped host (deploy/test/rehearsal/run.sh). Kristof's decision of
# 2026-12-01 on #2557 lets this one job, which kristofk/aid-zuul-config defines (final, gate alone, AIDepartment alone),
# hold the rehearsal node's Tailscale key; run.sh removes it right after the one tailnet sign-in, before any of the
# candidate's images runs.
#
#   ci/zuul/rehearse.sh <artifacts.json> <out dir>
#
# <artifacts.json> is Zuul's artifacts named aid-release-candidate, which aid-zuul-config's pre-run writes from
# zuul.artifacts: `node ci/install-rehearsal.mjs candidate` takes the one aid-gate-aid-images kept for this tree and
# makes the release's index entry and digests from it, as post records and promotes them. <out dir> gets those, and
# everything run.sh writes (its verdict.txt and summary.md among them). REHEARSAL_AUTHKEY_FILE names the key.
#
# REHEARSAL_TIME_LEFT, when set, is the time the job has left for this step, in seconds: aid-zuul-config's job gives
# its timeout less its pre-timeout (Zuul counts both from the job's start), since nothing bounds a whole rehearsal by
# its work (its waits end only when the updater goes quiet, deploy/test/rehearsal/rehearsal.py silence). run.sh is
# stopped REPORT_SECONDS before then, and the rehearsal is incomplete: its verdict.txt and summary.md say so, apart from
# a failing verdict, and nothing was judged. A run that used more than half of its time says so too, so the tenant's
# max-job-timeout (deploy/zuul/server/config/main.yaml) is raised before a release meets it.
#
# Exit status: the rehearsal's (run.sh's verdict; 4 for an incomplete one) while ci/install-rehearsal.json requires
# it; until then 0, with the verdict in the log, so the job runs on releases and shows what it finds before it can stop
# one.
set -euo pipefail
[ "$#" -eq 2 ] || { echo "usage: ci/zuul/rehearse.sh <artifacts.json> <out dir>" >&2; exit 2; }
artifacts=$1 out=$2
mkdir -p "$out"
required=$(node ci/install-rehearsal.mjs required)
# What this script needs once run.sh is stopped: run.sh's own clean-up (KILL_AFTER) and writing the two files below.
REPORT_SECONDS=60
KILL_AFTER=30
limit=()
if [ -n "${REHEARSAL_TIME_LEFT:-}" ]; then
  [[ "$REHEARSAL_TIME_LEFT" =~ ^[0-9]+$ ]] && [ "$REHEARSAL_TIME_LEFT" -gt "$REPORT_SECONDS" ] \
    || { echo "rehearse: REHEARSAL_TIME_LEFT must be more than $REPORT_SECONDS seconds, not '$REHEARSAL_TIME_LEFT'" >&2; exit 2; }
  budget=$((REHEARSAL_TIME_LEFT - REPORT_SECONDS))
  limit=(timeout --kill-after="$KILL_AFTER" "$budget")
fi
status=0
started=$SECONDS
if node ci/install-rehearsal.mjs candidate "$artifacts" --entry "$out/candidate-entry.json" --digests "$out/candidate-digests"; then
  "${limit[@]}" deploy/test/rehearsal/run.sh "$out/candidate-entry.json" "$out/candidate-digests" "$out" || status=$?
  used=$((SECONDS - started))
  if [ "${#limit[@]}" -gt 0 ]; then
    # What the run's time says (ci/install-rehearsal.mjs timeReport): incomplete if timeout(1) stopped it, or a note
    # when it used more than half; its lines go to the verdict and the summary as they are.
    report=$(node ci/install-rehearsal.mjs time-report --status "$status" --used "$used" --budget "$budget" --report "$REPORT_SECONDS")
    status=$(sed -n 's/^status=//p' <<< "$report")
    sed -n 's/^verdict=/verdict=/p' <<< "$report" >> "$out/verdict.txt"
    sed -n 's/^summary=//p' <<< "$report" >> "$out/summary.md"
    sed -n 's/^say=/rehearse: /p' <<< "$report"
  fi
else
  status=1
  echo "rehearse: no candidate of this tree to rehearse" >&2
  # Nothing used the key: it goes now all the same.
  [ -z "${REHEARSAL_AUTHKEY_FILE:-}" ] || rm -f -- "$REHEARSAL_AUTHKEY_FILE"
fi
if [ "$required" = required=true ]; then
  exit "$status"
fi
if [ "$status" -ne 0 ]; then
  echo "rehearse: the rehearsal did not pass (exit status $status$([ "$status" -ne 4 ] || echo ', incomplete')), and ci/install-rehearsal.json does not require it yet: the gate goes on"
fi
exit 0
