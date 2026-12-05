#!/usr/bin/env bash
# Zuul's AID release, the job aid-release in post (ci/zuul/publish.md): a merge into main that changes VERSION releases
# it through build, push and record stages. A merge that leaves
# VERSION alone, or one while ci/publisher names another CI, does nothing (ci/aid-release.mjs plan).
#
#   ci/zuul/publish/release.sh build    the plan; the gate's candidate of this tree promoted, building nothing
#                                       (#2556, CI_RELEASE_CANDIDATE_FILE); without one, while ci/release-promotion.json
#                                       allows it, the release folder built clean (#1298) and the three images built and
#                                       checked; the keychain asset and the entry, written
#   ci/zuul/publish/release.sh push     the images through the pusher (Zuul's token: CI_PUBLISH_TOKEN_FILE), once the
#                                       version is still unreleased (the App's token, used first); then to the public
#                                       registry while it publishes (CI_PUBLIC_REGISTRY_TOKEN_FILE, ci/public-registry.mjs)
#   ci/zuul/publish/release.sh record   once the install rehearsal passed, the GitHub Release aid-v<version>, then its
#                                       entry in the index (the App's token)
#   ci/zuul/publish/release.sh report   after a failure: open or comment on the release's issue, and unless the plan
#                                       refused, ask the operator there to run post again for the push (#2594)
#
# One playbook each, so that each credential is made just before it is used (ci/zuul/publish/apps.sh says why). What a
# stage decided and made is kept under $ZUUL_STATE/release/ for the next.
#
# Each step that reaches GitHub, the pusher or a registry runs through job-env.sh's retry, and each is idempotent, so a
# rerun of the job for the same push changes nothing that an earlier run finished (ci/zuul/publish.md, "Retries and the
# operator's page"). A release whose GitHub Release a run made, and whose index entry it did not record, is finished by
# the next run: the plan says finish=true, build takes the entry from the GitHub Release, and record only indexes it.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=ci/zuul/publish/job-env.sh
. ci/zuul/publish/job-env.sh

stage=${1:-}
state=$ZUUL_STATE/release
released=$state/released

# refusable <command...>: retry's, and a refusal (exit 3: the version released already, a tag at another commit) marks
# the state, so that report does not ask for a rerun, which would be refused the same way.
refusable() {
  local status=0
  retry "$@" || status=$?
  if [ "$status" -eq 3 ]; then mkdir -p "$state" && touch "$state/refused"; fi
  return "$status"
}

case $stage in
  build)
    mkdir -p "$released"
    refusable outputs "$state/plan" node ci/aid-release.mjs plan
    # A plan that ran to its end, so report knows a failure after it from a refusal by it (which writes no plan).
    touch "$state/planned"
    [ "$(output "$state/plan" release)" = true ] || { echo "Nothing to release."; exit 0; }
    VERSION=$(output "$state/plan" version) COMMIT=$(output "$state/plan" commit)
    export VERSION COMMIT
    if [ "$(output "$state/plan" finish)" = true ]; then
      # An unfinished release of this commit (#2594): its GitHub Release, which a run publishes only after the pusher
      # returned the images, exists, and its index entry does not. Its entry and digests are the release's own; nothing
      # is built, promoted or pushed again.
      refusable node ci/zuul/publish/github.mjs entry "$VERSION" "$COMMIT" "$released"
      outputs "$state/digests" node ci/aid-release.mjs digests "$released/aid-release.json"
      touch "$state/finish"
      echo "Finishing AID $VERSION: its GitHub Release exists at $COMMIT, and only its index entry is left." >> "$GITHUB_STEP_SUMMARY"
      exit 0
    fi
    refusable node ci/aid-release.mjs unreleased
    # The index's head for push's mirror (#180, ci/public-registry.mjs); nothing while not publishing publicly.
    retry node ci/public-registry.mjs snapshot "$state/index.json"
    # Promotion (#2556, ci/release-candidate.mjs): the images, the keychain tool and the checks the gate's run of this
    # very tree kept, which aid-zuul-config's trusted lookup found by the tree and wrote to CI_RELEASE_CANDIDATE_FILE.
    # Nothing is built: the push stage gives the pusher the gate's digests.
    if [ -n "${CI_RELEASE_CANDIDATE_FILE:-}" ] && [ -s "$CI_RELEASE_CANDIDATE_FILE" ]; then
      outputs "$state/promoted" node ci/release-candidate.mjs promote "$CI_RELEASE_CANDIDATE_FILE" "$released" "$state/images"
      IMAGE_AID=$(output "$state/images" aid) IMAGE_AID_BROKER=$(output "$state/images" aid-broker)
      IMAGE_AID_INGRESS=$(output "$state/images" aid-ingress)
      BUILT_BY=$(output "$state/promoted" built_by)
      export IMAGE_AID IMAGE_AID_BROKER IMAGE_AID_INGRESS BUILT_BY
      [ -n "$BUILT_BY" ] || unset BUILT_BY
      # The entry first, pinned to the gate's checked digests, which the pusher must return.
      node ci/aid-release.mjs entry "$released/checks.txt" "$released/aid-release.json"
      echo "Promoted AID $VERSION, as the gate built and checked it from this commit's tree: nothing was built." >> "$GITHUB_STEP_SUMMARY"
      exit 0
    fi
    outputs "$state/promotion" node ci/release-candidate.mjs required
    if [ "$(output "$state/promotion" required)" = true ]; then
      echo "release: no candidate for AID $VERSION from this commit's tree, and ci/release-promotion.json requires one: nothing is built after a merge (ci/zuul/publish.md, \"Promotion\")" >&2
      exit 1
    fi
    echo "release: no candidate for AID $VERSION from this commit's tree: building it, while ci/release-promotion.json allows it" >&2
    trap 'node ci/image-run.mjs cleanup || true' EXIT
    # Clean: no cache, no farm (deploy/release-folder.sh). Every release carries the keychain asset from it.
    deploy/release-folder.sh
    node ci/aid-release.mjs keychain dist/keychain/aid-keychain "$released"
    # As gate builds and checks them (ci/zuul/steps.sh).
    aid_images "$state" "$released/checks.txt"
    # The entry first, pinned to the checked digests, which the pusher must return: no image is published without it.
    node ci/aid-release.mjs entry "$released/checks.txt" "$released/aid-release.json"
    printf 'aid=%s\naid-broker=%s\naid-ingress=%s\n' "$IMAGE_AID" "$IMAGE_AID_BROKER" "$IMAGE_AID_INGRESS" > "$state/images"
    echo "Built and checked AID $VERSION from $COMMIT." >> "$GITHUB_STEP_SUMMARY"
    ;;
  push)
    : "${CI_PUBLISH_TOKEN_FILE:?push needs the pusher token}" "${CI_GITHUB_TOKEN_FILE:?push needs the App token, to ask once more}"
    [ -f "$state/finish" ] && { echo "The run that made the GitHub Release pushed the images: nothing to push."; exit 0; }
    [ -f "$state/images" ] || { echo "Nothing to release."; exit 0; }
    # Asked again right before the pusher: a version released once is never pushed again.
    refusable node ci/aid-release.mjs unreleased
    # The tag the pusher gives each image: the version the plan released, from build's state (each stage is a process
    # of its own).
    VERSION=$(output "$state/plan" version)
    [ -n "$VERSION" ] || { echo "push: build's plan names no version" >&2; exit 1; }
    export VERSION
    export CI_PUBLISH_TIMEOUT_SECONDS=${CI_PUBLISH_TIMEOUT_SECONDS:-3600}
    rm -f "$state/digests"
    for name in aid aid-broker aid-ingress; do
      # The same digest to the same tag again, on a retry: the pusher answers with the digest it has.
      retry outputs "$state/published-$name" env IMAGE="$(output "$state/images" "$name")" REPOSITORY="aid/$name" node ci/publish-image.mjs
      echo "$name=$(output "$state/published-$name" digest)" >> "$state/digests"
    done
    # The public registry (#180, ci/public-registry.json): the three by the digests the pusher returned, then every
    # image the index lists, so that the index record writes may name the registry. Nothing while not publishing.
    if [ -f "$state/index.json" ]; then
      for name in aid aid-broker aid-ingress; do
        # Unreleased (asked above): a failed release that runs again may move the tag, as in the release registry.
        retry node ci/public-registry.mjs copy "aid/$name:$VERSION@$(output "$state/digests" "$name")" --unreleased
      done
      retry node ci/public-registry.mjs mirror "$state/index.json"
    fi
    echo "Published aid, aid-broker and aid-ingress $(output "$state/plan" version) by their checked digests." >> "$GITHUB_STEP_SUMMARY"
    ;;
  record)
    : "${CI_GITHUB_TOKEN_FILE:?record needs the App token}"
    [ -f "$state/digests" ] || { echo "Nothing to release."; exit 0; }
    if [ -f "$state/finish" ]; then
      # Asked again: still this commit's tag, and still no index entry.
      refusable node ci/aid-release.mjs unreleased "$(output "$state/plan" commit)"
      echo "AID $(output "$state/plan" version)'s GitHub Release exists: recording its index entry."
    else
      # Asked again right before the release: a version released once is never released again.
      refusable node ci/aid-release.mjs unreleased
      # The install rehearsal is the release pull request's gate job aid-gate-rehearsal (#2557), on the very candidate
      # this release promotes: nothing merges, and so nothing is published, without its passing verdict.
      # A retry after an answer that was lost finds the release published at this commit with this entry: done.
      refusable node ci/zuul/publish/github.mjs release "$released"
    fi
    # Not optional: AID's updates find releases in the index (contracts/application.md). A retry finds its entry listed.
    retry node ci/aid-index.mjs record "$released/aid-release.json" \
      "$(output "$state/digests" aid)" "$(output "$state/digests" aid-broker)" "$(output "$state/digests" aid-ingress)"
    # Recorded: the gate's candidates of this version and older are no longer needed (#2556). Their removal frees the
    # scratch registry; it never fails a release that is already published.
    node ci/release-candidate.mjs forget "$(output "$state/plan" version)" ||
      echo "release: the candidates of AID $(output "$state/plan" version) were not removed; the next release removes them" >&2
    ;;
  report)
    # Every failure of the job opens or comments on the release's issue on main: a refusal by the plan too (a version released already, CHANGELOG.md), which leaves no plan. Not
    # when the plan ran to its end and released nothing, nor while ci/publisher names another CI.
    if [ -f "$state/planned" ] && [ "$(output "$state/plan" release)" != true ]; then
      echo "The plan released nothing: nothing to report."; exit 0
    fi
    # A build that failed before its plan may have left no state folder.
    mkdir -p "$state"
    outputs "$state/publisher" node ci/publisher.mjs
    [ "$(output "$state/publisher" publisher)" = true ] || { echo "ci/publisher names another CI: it reports."; exit 0; }
    version=$(output "$state/plan" version 2>/dev/null || true)
    # A refusal is not asked to run again: it would be refused the same way.
    refused=()
    [ -f "$state/refused" ] && refused=(--refused)
    retry node ci/zuul/publish/github.mjs report "${version:-$(tr -d '[:space:]' < VERSION)}" "${refused[@]}"
    ;;
  *) echo "usage: ci/zuul/publish/release.sh build|push|record|report" >&2; exit 2 ;;
esac
