#!/usr/bin/env bash
# Zuul's app publishing, the job aid-publish-apps in post (ci/zuul/publish.md): on a merge into main, every application
# whose payload the merge changed is built, checked and published unless its version already exists. Missing index
# entries for existing current versions are repaired on every push, including unrelated ones.
#
#   ci/zuul/publish/apps.sh build    which apps publish; each one's image promoted from the gate's candidate of this
#                                    tree, or else built and checked; its declaration written
#   ci/zuul/publish/apps.sh push     each built image through the pusher (Zuul's token: CI_PUBLISH_TOKEN_FILE), then
#                                    to the public registry while it publishes (CI_PUBLIC_REGISTRY_TOKEN_FILE); an
#                                    app that fails here fails the job in record, once the others are indexed
#   ci/zuul/publish/apps.sh record   each pushed image's declaration into the index (the App's: CI_GITHUB_TOKEN_FILE)
#   ci/zuul/publish/apps.sh report   after a failure: open or comment on the push's issue, and ask the operator there
#                                    to run post again for it (#2594)
#
# Each step of push and record that reaches the pusher, a registry or the index branch runs through job-env.sh's retry;
# each is idempotent, and a rerun for the same push publishes and records only what is missing (ci/zuul/publish.md,
# "Retries and the operator's page").
#
# One playbook each, so that each credential is made just before it is used, and only where: Zuul signs the pusher's
# token as push's playbook starts, for at most three hours, and the App's tokens last an hour. What a stage decided and
# made is kept under $ZUUL_STATE/apps/<app>/ for the next. A new image is the one the gate built and checked from this
# very tree (#2593; ci/zuul/publish.md, "Promotion"), and built and checked here only while ci/image-promotion.json
# allows it when there is none; an existing release keeps its published digest.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=ci/zuul/publish/job-env.sh
. ci/zuul/publish/job-env.sh

stage=${1:-}
apps=$ZUUL_STATE/apps

case $stage in
  build)
    rm -rf "$apps"
    mkdir -p "$apps"
    trap 'node ci/image-run.mjs cleanup || true' EXIT
    node ci/zuul/publish/app-plan.mjs "$apps/plan"
    # The index's head for push's mirror, which has no GitHub credential (#180); nothing while not publishing publicly.
    node ci/public-registry.mjs snapshot "$apps/index.json"
    while read -r APP existing; do
      export APP
      dir=$apps/$APP
      mkdir -p "$dir"
      if [ "$existing" = build ] && promoted "$dir/promoted" "$APP"; then
        echo "== $APP: promoted the gate's image; declare"
        # What push reads of the app (its version and repository), as app_image writes it.
        outputs "$dir/source" node ci/app-image.mjs "$APP"
        IMAGE=$(output "$dir/promoted" "$APP")
        echo "$IMAGE" > "$dir/image"
        digest=${IMAGE##*@}
      elif [ "$existing" = build ]; then
        echo "== $APP: build, check and declare"
        app_image "$APP" "$dir"
        IMAGE=$(output "$dir/build" image)
        echo "$IMAGE" > "$dir/image"
        digest=${IMAGE##*@}
      else
        echo "== $APP: recover existing $existing without rebuilding or pushing"
        digest=$existing
        printf 'digest=%s\n' "$digest" > "$dir/published"
        printf 'Recovering %s@%s in the release index.\n' "$APP" "$digest" >> "$GITHUB_STEP_SUMMARY"
      fi
      # Pin the checked digest for a new image, or the release registry's digest for an existing version.
      node ci/release-app.mjs "$APP" "$digest"
      cp released/declaration.json "$dir/declaration.json"
      echo "$APP" >> "$apps/list"
    done < "$apps/plan"
    [ -f "$apps/list" ] && echo "To publish: $(tr '\n' ' ' < "$apps/list")" || echo "No new app version or missing index entry, or ci/publisher names another CI: nothing to publish."
    ;;
  push)
    : "${CI_PUBLISH_TOKEN_FILE:?push needs the pusher token}"
    if [ ! -f "$apps/list" ]; then
      # No new version, but the public registry may be switched on (#180): it gets every image the index lists all the
      # same, before record names it. Nothing while not publishing (build wrote no snapshot).
      [ -f "$apps/index.json" ] && retry node ci/public-registry.mjs mirror "$apps/index.json"
      echo "Nothing to publish."; exit 0
    fi
    export CI_PUBLISH_TIMEOUT_SECONDS=${CI_PUBLISH_TIMEOUT_SECONDS:-3600}
    failed=()
    # Each app on its own: one that fails leaves the others published, recorded next, and fails the job at the end.
    while read -r APP; do
      dir=$apps/$APP
      [ -f "$dir/image" ] || continue # Already in the release registry: only its index entry needs repair.
      echo "== $APP: publish"
      if retry outputs "$dir/published" env IMAGE="$(cat "$dir/image")" VERSION="$(output "$dir/source" version)" \
        REPOSITORY="$(output "$dir/source" repository)" node ci/publish-image.mjs; then
        echo "Published $(output "$dir/source" repository)@$(output "$dir/published" digest)." >> "$GITHUB_STEP_SUMMARY"
      else
        rm -f "$dir/published"; failed+=("$APP")
      fi
    done < "$apps/list"
    # The public registry (#180, ci/public-registry.json): each published or recovered image by the same digest, then
    # every image the index lists, so that the index record writes may name the registry. Nothing while not publishing.
    if [ -f "$apps/index.json" ]; then
      while read -r APP; do
        dir=$apps/$APP
        [ -f "$dir/published" ] || continue
        # The declaration pins the digest the pusher returned (or the recovered one): record checks it against both.
        retry node ci/public-registry.mjs copy "$(jq -er .image "$dir/declaration.json")" || { rm -f "$dir/published"; failed+=("$APP"); }
      done < "$apps/list"
      retry node ci/public-registry.mjs mirror "$apps/index.json"
    fi
    # Zuul runs the next playbook only after this one passed. So an app that failed here does not fail this stage: it
    # is written down, record indexes every app that did publish, and then fails the job for this one.
    rm -f "$apps/push-failed"
    if [ ${#failed[@]} -gt 0 ]; then
      printf '%s\n' "${failed[@]}" > "$apps/push-failed"
      echo "Not published: ${failed[*]}. The others are recorded next, and the job then fails (ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    ;;
  record)
    : "${CI_GITHUB_TOKEN_FILE:?record needs the App token}"
    if [ ! -f "$apps/list" ]; then
      # No new version: the index still gets the signatures and public registry it lacks (#180), say after a merge that
      # switched signing or the public registry on. Committed only when that changes it.
      retry node ci/release-index.mjs migrate
      echo "Nothing to record."; exit 0
    fi
    failed=()
    # Every image push published, also after a push that failed for another app: published without its entry, AID would
    # never offer it (#1286). Not optional: AID finds new versions in the index (contracts/application.md).
    while read -r APP; do
      dir=$apps/$APP
      [ -f "$dir/published" ] || continue
      echo "== $APP: record"
      # A retry finds a version it recorded listed with this very declaration, and changes nothing.
      retry node ci/release-index.mjs record "$APP" "$(output "$dir/published" digest)" "$dir/declaration.json" || failed+=("$APP")
    done < "$apps/list"
    if [ ${#failed[@]} -gt 0 ]; then
      echo "Published and not recorded: ${failed[*]} (ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    if [ -f "$apps/push-failed" ]; then
      echo "Not published, in push: $(tr '\n' ' ' < "$apps/push-failed")(ci/zuul/publish.md, \"Running a publishing job again\")." >&2
    fi
    [ ${#failed[@]} -eq 0 ] && [ ! -f "$apps/push-failed" ]
    ;;
  report)
    # Every failure of the job, in any stage, opens or comments on the push's issue and asks the operator there to run
    # post again for it; not while ci/publisher names another CI.
    mkdir -p "$apps"
    outputs "$apps/publisher" node ci/publisher.mjs
    [ "$(output "$apps/publisher" publisher)" = true ] || { echo "ci/publisher names another CI: it reports."; exit 0; }
    retry node ci/zuul/publish/github.mjs report-apps
    ;;
  *) echo "usage: ci/zuul/publish/apps.sh build|push|record|report" >&2; exit 2 ;;
esac
