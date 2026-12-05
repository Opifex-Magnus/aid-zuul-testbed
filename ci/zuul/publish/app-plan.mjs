// Recover published app versions whose index write failed, including on a later, unrelated push (#1760).
import { execFileSync } from "node:child_process";
import { appendFileSync, existsSync, readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";
import { readApp } from "../../app-image.mjs";
import { publicationPolicy } from "../../image-policy.mjs";
import { publishesHere } from "../../publisher.mjs";

// Moved, so that the index writers can use them without importing this module (#180): re-exported for its callers.
export { currentIndex } from "../../release-index.mjs";
export { registryDigest } from "../../release-registry.mjs";
import { currentIndex } from "../../release-index.mjs";
import { registryDigest } from "../../release-registry.mjs";

export async function appPlan({ root = process.cwd(), env = process.env, index = () => currentIndex(root), lookup = registryDigest,
  selected = (app) => publicationPolicy(app, env, undefined, root), notice = (message) => {
    console.log(message);
    if (env.GITHUB_STEP_SUMMARY) appendFileSync(env.GITHUB_STEP_SUMMARY, `${message}\n`);
  } } = {}) {
  if (!publishesHere(env, root)) return [];
  if (env.GITHUB_EVENT_NAME !== "push" || env.GITHUB_REF !== "refs/heads/main" || env.CI_RUNNER !== "self-hosted") {
    throw new Error("app publication requires a self-hosted push to main");
  }
  const released = index();
  const plan = [];
  for (const app of readdirSync(join(root, "apps")).sort()) {
    if (!existsSync(join(root, "apps", app, "ci/check-image.sh"))) continue;
    const source = await readApp(app, { root });
    const changed = selected(app);
    const entry = released.apps[app]?.versions[source.declaration.version];
    if (entry && !changed) continue;
    const digest = await lookup(source.repository, source.declaration.version, { env });
    if (digest) {
      const declaration = source.releaseDeclaration(source.declaration, digest);
      if (entry) {
        if (!isDeepStrictEqual(entry, declaration)) throw new Error(`${app}: published version differs from the source or registry; bump its version`);
        notice(`${app} ${source.declaration.version} is already published; its payload change needs a version bump.`);
        continue;
      }
      plan.push({ app, digest });
    } else if (entry) {
      throw new Error(`${app}: indexed version is missing from the registry`);
    } else if (changed) plan.push({ app, digest: null });
  }
  return plan;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const plan = await appPlan();
    // Write only a complete plan: a failed lookup cannot leave a partial list for the next stage.
    writeFileSync(process.argv[2], plan.map(({ app, digest }) => `${app} ${digest ?? "build"}\n`).join(""));
  } catch (error) { console.error(`app-plan: ${error.message}`); process.exitCode = 1; }
}
