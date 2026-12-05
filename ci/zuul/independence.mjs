// CI's runtime routes must keep working when AID is down (#1506).
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const runtimeDirectories = [
  "deploy/zuul/server", "deploy/zuul/executor", "deploy/zuul/node", "deploy/zuul/namespace",
  "deploy/build-farm/server", "deploy/build-farm/server-cold", "deploy/build-farm/runners", "deploy/build-farm/namespace",
  "ci/zuul/playbooks", "ci/zuul/zuul.d",
];
// Optional consumers (events, UIs and monitoring) deliberately live outside this set. [web] root is a report
// link, supplied by a Secret, rather than an HTTP dependency. Reject ingress addresses anywhere in these files.
const ingress = /hooks_?url|\/hooks\/zuul-hooks|\baid-(?:ingress|gateway)\b|\baid-apps(?![-\w])|\baid\.[\w.<>{}-]+\.ts\.net/ig;
function files(root, directory) {
  return readdirSync(join(root, directory), { withFileTypes: true }).flatMap((entry) => {
    const path = `${directory}/${entry.name}`;
    return entry.isDirectory() ? files(root, path) : [path];
  });
}

// Step 29's forwarder (#1528) is AID's apps' way to zuul-web and the logs, on aid-apps. It must stay apart from step 14's:
// another Compose project, another address, never on ci_zuul_hooks, and not let in by the webhook policy.
function uiForwarder(runbook, hooks, policies) {
  const problems = [];
  const step = runbook.split("\n29. **")[1]?.split("\n30. **")[0] ?? "";
  const yaml = step.match(/```yaml\n([\s\S]*?)\n\s*```/)?.[1];
  if (!yaml) return ["deploy/thunderbox/zuul.md: step 29 has no UI forwarder YAML"];
  const code = (text) => text.split("\n").filter((line) => !/^\s*#/.test(line)).join("\n");
  const project = (text) => code(text ?? "").match(/^\s*name: (\S+)\s*$/m)?.[1];
  const address = (text) => code(text ?? "").match(/ipv4_address: (\S+)/)?.[1];
  if (/ci_zuul_hooks/.test(code(yaml))) problems.push("deploy/thunderbox/zuul.md: step 29's UI forwarder joins ci_zuul_hooks");
  if (!project(yaml) || project(yaml) === project(hooks)) {
    problems.push("deploy/thunderbox/zuul.md: step 29's UI forwarder is not a Compose project of its own");
  }
  const ui = address(yaml);
  if (!ui || ui === address(hooks)) problems.push("deploy/thunderbox/zuul.md: step 29's UI forwarder has no address of its own");
  const webHooks = policies.split(/^---$/m).find((doc) => /^\s*name: web-hooks\s*$/m.test(doc)) ?? "";
  const admitted = [...code(webHooks).matchAll(/cidr: (\S+)/g)].map((m) => m[1]);
  if (admitted.join(",") !== `${address(hooks)}/32`) {
    problems.push(`deploy/zuul/namespace/networkpolicy.yaml: web-hooks lets in ${admitted.join(", ") || "nothing"}, not only the webhook forwarder`);
  }
  return problems;
}

// The mini PC's copies (#2627, deploy/minipc/ci): the two forwarders are the runbook's (and so ThunderBox's), the Funnel
// node passes the payload path alone and keeps its state on tank/ci, and the relay that stands in for the UI forwarder
// while AID runs on ThunderBox (#2615) publishes on the mini PC's tailnet address alone, from a network of its own, takes
// that network's gateway alone (Tailscale's masquerade), and joins no client network.
export const minipcDirectory = "deploy/minipc/ci";
const services = (text) => text.split("\n").filter((line) => !/^\s*#/.test(line)).join("\n").replace(/^[\s\S]*?^name: /m, "name: ");
function minipc(root, read, step14, step29) {
  const problems = [];
  const path = (name) => `${minipcDirectory}/${name}`;
  const file = (name) => { try { return read(path(name)); } catch { problems.push(`${path(name)}: missing`); return null; } };
  // The runbook indents each copy by its list item's depth: the first line's indent, off every line.
  const unindent = (yaml) => {
    const depth = yaml?.match(/^ */)[0].length ?? 0;
    return yaml?.split("\n").map((line) => line.slice(Math.min(depth, line.match(/^ */)[0].length))).join("\n") ?? "";
  };
  for (const [name, copy, step] of [["zuul-forward.yml", step14, "14"], ["zuul-ui-forward.yml", step29, "29"]]) {
    const text = file(name);
    if (text !== null && services(text).trim() !== services(unindent(copy)).trim()) {
      problems.push(`${path(name)}: not the runbook's copy (deploy/thunderbox/zuul.md, step ${step})`);
    }
  }
  const hooks = file("zuul-hooks.yml");
  if (hooks !== null) {
    const code = services(hooks);
    if (!/^name: ci-zuul-hooks$/m.test(code)) problems.push(`${path("zuul-hooks.yml")}: not the project ci-zuul-hooks`);
    if (!/^\s+name: ci_zuul_hooks\n\s+internal: true$/m.test(code)) problems.push(`${path("zuul-hooks.yml")}: ci_zuul_hooks is not internal`);
    if (!/^\s+source: \/srv\/ci\/zuul-hooks\/state$/m.test(code) || !/create_host_path: false/.test(code)) {
      problems.push(`${path("zuul-hooks.yml")}: the state is not /srv/ci/zuul-hooks/state, or compose may create it empty`);
    }
    if (!/^\s+TS_HOSTNAME: zuul-hooks$/m.test(code)) problems.push(`${path("zuul-hooks.yml")}: the node is not zuul-hooks`);
  }
  const serve = file("zuul-hooks-serve.json");
  if (serve !== null) {
    const handlers = Object.values(JSON.parse(serve).Web ?? {}).flatMap((site) => Object.entries(site.Handlers ?? {}));
    const payload = "/api/connection/github/payload";
    if (handlers.length !== 1 || handlers[0][0] !== payload || handlers[0][1].Proxy !== `http://zuul-web:9000${payload}`) {
      problems.push(`${path("zuul-hooks-serve.json")}: the Funnel passes more than the payload path to zuul-web:9000`);
    }
  }
  const relay = file("zuul-ui-relay.yml");
  if (relay !== null) {
    const code = services(relay);
    if (/aid-apps|ci_zuul_hooks/.test(code)) problems.push(`${path("zuul-ui-relay.yml")}: the relay joins a client network`);
    if (!/^name: ci-zuul-ui$/m.test(code)) problems.push(`${path("zuul-ui-relay.yml")}: not the UI forwarder's project, so both could run`);
    if ([...code.matchAll(/ipv4_address: (\S+)/g)].map((m) => m[1]).join() !== "172.31.250.15,172.31.254.18") {
      problems.push(`${path("zuul-ui-relay.yml")}: not the UI forwarder's address on ci_runners and .18 on its own network`);
    }
    // Docker publishes no port of an internal network (the mini PC's ci_runners is one), so the published ports arrive
    // on the relay's own network, whose gateway is where Tailscale's masquerade delivers them (#2627, #2624).
    const own = /^ {2}out:\n {4}name: ci_zuul_ui_relay\n {4}ipam:\n {6}config:\n {8}- subnet: 172\.31\.254\.16\/29\n {10}gateway: 172\.31\.254\.17$/m;
    if (!own.test(code) || /^ {2}out:\n(?: {4}.*\n)*? {4}internal: true$/m.test(code)) {
      problems.push(`${path("zuul-ui-relay.yml")}: the published ports have no network of their own, ci_zuul_ui_relay, 172.31.254.16/29`);
    }
    const listeners = [...code.matchAll(/TCP4-LISTEN:(\d+),([^" ]*)/g)];
    const fenced = /^\s+out=172\.31\.254\.18$/m.test(code) && /^\s+PEER=172\.31\.254\.17$/m.test(code);
    if (!fenced || listeners.length !== 2 || listeners.some(([, , options]) => !options.includes("bind=$$out,range=$$PEER/32"))) {
      problems.push(`${path("zuul-ui-relay.yml")}: a listener is not on its own network, or takes more than that network's gateway`);
    }
    const ports = [...code.matchAll(/^\s+- "(.*)"$/gm)].map((m) => m[1]);
    const published = ["${CI_MINIPC_ADDRESS:?the mini PC's tailnet address, in .env}:30900:9000",
      "${CI_MINIPC_ADDRESS:?the mini PC's tailnet address, in .env}:30901:8080"];
    if (ports.join() !== published.join()) problems.push(`${path("zuul-ui-relay.yml")}: publishes ${ports.join(", ") || "nothing"}, not the two ports on the mini PC's tailnet address alone`);
  }
  return problems;
}

export function checkIndependence(root) {
  const problems = [];
  const read = (path) => readFileSync(join(root, path), "utf8");
  const inspect = (path, text) => {
    for (const [index, line] of text.split("\n").entries()) {
      // Explanatory comments and Markdown aren't executable routes; job names such as aid-apps-lint are fine.
      if (/^\s*#/.test(line)) continue;
      for (const match of line.matchAll(ingress)) problems.push(`${path}:${index + 1}: CI names AID's ingress (${match[0]})`);
    }
  };
  for (const directory of runtimeDirectories) {
    for (const path of files(root, directory).filter((path) => !path.endsWith(".md"))) inspect(path, read(path));
  }
  const runbook = read("deploy/thunderbox/zuul.md");
  const step = runbook.split("14. **")[1]?.split("14a. **")[0] ?? "";
  const forwarder = step.match(/```yaml\n([\s\S]*?)\n    ```/)?.[1];
  if (!forwarder) problems.push("deploy/thunderbox/zuul.md: step 14 has no forwarder YAML");
  else {
    inspect("deploy/thunderbox/zuul.md (forwarder)", forwarder);
    if (!/^\s+name: ci_zuul_hooks\s*$/m.test(forwarder) || /ZUUL_FORWARD_NETWORK/.test(forwarder)) {
      problems.push("deploy/thunderbox/zuul.md: forwarder must use ci_zuul_hooks without ZUUL_FORWARD_NETWORK");
    }
    if (/TCP4-LISTEN:8080|zuul-logs/.test(forwarder)) problems.push("deploy/thunderbox/zuul.md: CI forwarder exposes optional logs");
  }
  const ui = uiForwarder(runbook, forwarder, read("deploy/zuul/namespace/networkpolicy.yaml"));
  problems.push(...ui);
  const step29 = runbook.split("\n29. **")[1]?.split("\n30. **")[0]?.match(/```yaml\n([\s\S]*?)\n\s*```/)?.[1];
  problems.push(...minipc(root, read, forwarder, step29));
  const starts = [...step.matchAll(/^    sudo docker compose -f (zuul-(?:hooks|forward)\.yml) up -d$/gm)].map((m) => m[1]);
  if (starts.join(",") !== "zuul-hooks.yml,zuul-forward.yml") problems.push("deploy/thunderbox/zuul.md: start hooks before forwarder");
  const url = "https://zuul-hooks.taila5826.ts.net/api/connection/github/payload";
  const appURL = read("deploy/zuul/github.md").match(/^- \*\*Webhook URL:\*\* `([^`]+)`/m)?.[1];
  const webhookStep = runbook.split("15. **")[1]?.split("16. **")[0] ?? "";
  if (appURL !== url || !webhookStep.includes(`\`${url}\``)) problems.push("Webhook URL must be Zuul's dedicated Funnel payload URL");
  return problems;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const problems = checkIndependence(join(dirname(fileURLToPath(import.meta.url)), "../.."));
  for (const problem of problems) console.error(`PROBLEM: ${problem}`);
  if (problems.length) process.exitCode = 1;
  else console.log("CI independence: runtime routes and webhook forwarder do not name AID's ingress; the UI forwarder is separate; the mini PC's copies match");
}
