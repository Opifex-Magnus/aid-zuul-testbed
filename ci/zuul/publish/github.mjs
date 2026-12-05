#!/usr/bin/env node
// What Zuul's publishing jobs do on GitHub (ci/zuul/publish.md), with the App aid-release's token from
// CI_GITHUB_TOKEN_FILE, through ci/github-rest.mjs and ci/aid-release.mjs's publishing functions.
//
//   node ci/zuul/publish/github.mjs release <released dir>   the GitHub Release aid-v<version>, from the entry and assets
//   node ci/zuul/publish/github.mjs entry <version> <commit> <released dir>
//                                                            the entry an unfinished release of <commit> published, into
//                                                            <released dir>/aid-release.json, so a rerun records it
//   node ci/zuul/publish/github.mjs report <version> [--refused]
//                                                            a failed release's issue (CI_RUN_URL: the build); unless the
//                                                            plan refused, a question there for the operator to run post
//                                                            again for the push (ZUUL_NEWREV)
//   node ci/zuul/publish/github.mjs report-apps              failed app publishing's issue for the push, and the question
//
// A refusal (ReleaseError: a tag at another commit) exits with REFUSED, which no retry changes; anything else with 1.
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { REFUSED, ReleaseError, createRelease, fileFailure, publishedRelease, releaseAssets, reportFailure } from "../../aid-release.mjs";
import { github } from "../../github-rest.mjs";

export const REPO = { owner: "kristofk", repo: "AIDepartment" };
// The label that starts an operator run for the issue it is added to (#2609; the shared skill answer-owner-question).
export const OPERATOR_LABEL = "waiting:owner";
// The instance and tool that run post again for a push (apps/zuul/README.md, "Admin tools"; deploy/zuul/web.md).
export const RERUN_INSTANCE = "zuul-reports";
export const RERUN_TOOL = "enqueue_ref";
const COMMIT = /^[0-9a-f]{40}$/;
// Each question names the push and the build that asked: a retry of the same report finds its own and asks nothing new.
const marker = (newrev, runUrl) => `<!-- aid-post-rerun ${newrev} ${runUrl} -->`;

export function client(env = process.env, read = readFileSync) {
  if (!env.CI_GITHUB_TOKEN_FILE) throw new Error("CI_GITHUB_TOKEN_FILE is required");
  const token = read(env.CI_GITHUB_TOKEN_FILE, "utf8").trim();
  if (!token) throw new Error("the token file is empty");
  // AID_GITHUB_API only for ci/zuul-publish.test.mjs, which answers as GitHub does.
  return github({ token, ...(env.AID_GITHUB_API ? { apiUrl: env.AID_GITHUB_API, uploadUrl: env.AID_GITHUB_API } : {}) });
}

/** The one command that runs post again for the push `newrev`, as the operator's question gives it. */
export const rerunCommand = (newrev) => `the zuul app's tool \`${RERUN_TOOL}\` on the instance \`${RERUN_INSTANCE}\`, with \`{"newrev": "${newrev}"}\``;

/**
 * Pages the operator on `issue` (#2594): a `Question:` comment, then the label OPERATOR_LABEL, removed first if it is on
 * already so that adding it starts a run again. The first failure of a push asks for one rerun, with its command. A
 * failure after that (another build of the push asked already) is no passing outage: it asks for a builder's issue
 * instead, with no command, so a lasting failure is not run again and again. A retry of this report (the question of
 * this build is there) finishes the page: unless the issue's events show OPERATOR_LABEL added strictly after that
 * question, the label is removed and added again. A label still on from an earlier question is no proof that this one
 * paged, and nor is an event in the question's own second: GitHub's times are whole seconds, so that order is unknown,
 * and an unknown order pages again. The cost is a second page in one case only: the label was added and GitHub's answer
 * to it was lost; the operator skill runs once per issue at a time.
 */
export async function askOperator(api, repo, issue, { newrev, job, runUrl }) {
  if (!COMMIT.test(newrev ?? "")) throw new Error("ZUUL_NEWREV is not a commit");
  const comments = await api.paginate(api.rest.issues.listComments, { ...repo, issue_number: issue, per_page: 100 });
  const body = (comment) => String(comment.body ?? "");
  const mine = marker(newrev, runUrl);
  const again = comments.some((comment) => body(comment).includes(`<!-- aid-post-rerun ${newrev} `) && !body(comment).includes(mine));
  const asked = comments.find((comment) => body(comment).includes(mine));
  if (asked) {
    const askedAt = Date.parse(asked.created_at);
    const events = await api.paginate(api.rest.issues.listEvents, { ...repo, issue_number: issue, per_page: 100 });
    // Strictly later only (see above); a time that does not parse proves nothing either.
    const paged = Number.isFinite(askedAt) && events.some((event) => event.event === "labeled" && event.label?.name === OPERATOR_LABEL
      && Date.parse(event.created_at) > askedAt);
    if (!paged) await relabel(api, repo, issue);
    return { rerun: !again };
  }
  const push = `the push of \`${newrev.slice(0, 12)}\` to main`;
  const question = again
    ? `Question: ${job} failed on ${push} again, after it was run again (${runUrl}): this is no passing outage, and another run would fail the same way. Please don't run it again: open an issue for a builder (labels \`area:ci\`, \`kind:bug\`) naming this build and its log's error, and link it here. Recommended: that issue; once its fix is merged, post runs once more for ${push}, with the command of this issue's first question.`
    : `Question: ${job} failed on ${push}, after its own retries (${runUrl}). Please run post again for that push, once: ${rerunCommand(newrev)}. Each stage repeats only what is still missing, so a second run changes nothing the first finished (ci/zuul/publish.md, "Retries and the operator's page"). Without the tool, the admin's command in ci/zuul/publish.md, "Running a publishing job again", does the same. Recommended: run it. If that run fails too, this issue gets a second question saying so.`;
  await api.rest.issues.createComment({ ...repo, issue_number: issue, body: `${question}\n\n${mine}` });
  await relabel(api, repo, issue);
  return { rerun: !again };
}

// OPERATOR_LABEL removed if it is on, then added: the labeled event that starts an operator run.
async function relabel(api, repo, issue) {
  try { await api.rest.issues.removeLabel({ ...repo, issue_number: issue, name: OPERATOR_LABEL }); }
  catch (error) { if (error.status !== 404) throw error; }
  await api.rest.issues.addLabels({ ...repo, issue_number: issue, labels: [OPERATOR_LABEL] });
}

/** Failed app publishing opens one issue per push; another failure of the same push comments there. */
export async function reportApps(api, repo, { newrev, runUrl }) {
  if (!COMMIT.test(newrev ?? "")) throw new Error("ZUUL_NEWREV is not a commit");
  const body = [
    `Zuul's app publishing (aid-publish-apps) failed on the push of ${newrev} to main: ${runUrl}`,
    "",
    "Its log names each app that was not published or not recorded; the others are published and in the release index. Each step that reaches another service was retried already. Running post again for the push builds and publishes only what is missing, and records only the missing index entries (ci/zuul/publish.md, \"Running a publishing job again\").",
    "",
    "The process: `ci/zuul/publish.md`, `ci/zuul/publish/apps.sh`.",
  ].join("\n");
  return fileFailure(api, repo, { title: `App publishing failed at ${newrev.slice(0, 12)}`, body, runUrl });
}

export async function main(args, env = process.env, api = () => client(env)) {
  const [command, ...rest] = args;
  const runUrl = env.CI_RUN_URL || "(no build URL)";
  const page = async (client, number, job) => {
    const { rerun } = await askOperator(client, REPO, number, { newrev: env.ZUUL_NEWREV, job, runUrl });
    return rerun ? `Asked the operator on #${number} to run post again for ${env.ZUUL_NEWREV}.`
      : `Asked the operator on #${number} for a builder's issue: ${env.ZUUL_NEWREV} failed again after a rerun.`;
  };
  if (command === "release" && rest.length === 1) {
    const entry = JSON.parse(readFileSync(join(rest[0], "aid-release.json"), "utf8"));
    const release = await createRelease(api(), REPO, entry, releaseAssets(rest[0]));
    return `Released ${entry.release} at ${entry.commit}: ${release.html_url}`;
  }
  if (command === "entry" && rest.length === 3) {
    const [version, commit, dir] = rest;
    const { release, entry } = await publishedRelease(api(), REPO, version, commit);
    writeFileSync(join(dir, "aid-release.json"), `${JSON.stringify(entry, null, 2)}\n`);
    return `${entry.release} is published at ${commit} (${release.html_url}); its entry is in ${join(dir, "aid-release.json")}.`;
  }
  if (command === "report" && rest.length <= 2 && (rest.length < 2 || rest[1] === "--refused")) {
    const client = api();
    const { number, created } = await reportFailure(client, REPO, { version: rest[0] || null, runUrl });
    const lines = [`${created ? "Opened" : "Commented on"} issue #${number}.`];
    if (rest[1] === "--refused") lines.push("The plan refused the release: running it again changes nothing, so the operator is not asked to.");
    else lines.push(await page(client, number, "AID's release (aid-release)"));
    return lines.join("\n");
  }
  if (command === "report-apps" && rest.length === 0) {
    const client = api();
    const { number, created } = await reportApps(client, REPO, { newrev: env.ZUUL_NEWREV, runUrl });
    return [`${created ? "Opened" : "Commented on"} issue #${number}.`, await page(client, number, "App publishing (aid-publish-apps)")].join("\n");
  }
  throw new Error("usage: github.mjs release <released dir> | entry <version> <commit> <released dir> | report <version> [--refused] | report-apps");
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try { console.log(await main(process.argv.slice(2))); }
  // The client's errors name the request and its status, never the token or an answer's body.
  catch (error) { console.error(`github: ${error.message}`); process.exitCode = error instanceof ReleaseError ? REFUSED : 1; }
}
