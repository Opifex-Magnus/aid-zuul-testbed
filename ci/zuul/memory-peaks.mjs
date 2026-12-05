// memory-peaks.mjs: the launcher's admission figures from measured job pods (#2694; memory-admission.md, "Measuring").
//   node ci/zuul/memory-peaks.mjs --since 2026-12-03 [--until 2026-12-09] [--logs <url>] [--write]
// aid-zuul-config's base job writes job-memory.json into every pod node's logs: its label and job, the host's
// MemAvailable as the job started and ended, and the pod's cgroup memory.peak, memory.max and memory.events. This
// reads those records from the log store for each day of the window (UTC, both ends included), and prints each class's
// peaks, the host's MemAvailable at job starts with no other job pod running (idle) and with one (busy), and the figures
// that follow from them by the rules below. --write puts the figures into deploy/zuul/server/launcher/admission.json.
// With Node and no packages; ../zuul-memory.test.mjs runs it in CI's Node tests.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "../..");
export const ADMISSION = join(ROOT, "deploy/zuul/server/launcher/admission.json");
// From a box, the log store answers at the UI forwarder (deploy/zuul/web.md); a folder is listed as JSON on request.
export const LOGS = "http://zuul-logs:8080/logs";

// Each pod label's namespace: the provider of the label in aid-zuul-config's zuul.d/providers.yaml, and its connection's
// namespace in deploy/zuul/server/config/zuul.conf. ../zuul-memory.test.mjs holds these to the launcher's namespaces.
export const LABELS = {
  "aid-check-pod-node": "zuul-nodes",
  "aid-gate-pod-node": "zuul-gate",
  "aid-gate-compute-pod-node": "zuul-gate-compute",
  "aid-post-pod-node": "zuul-post",
};

// The rules. A class's expected peak is the largest peak seen plus HEADROOM, rounded up to STEP_MIB, and never above
// the pod's own limit (memory.max), which its peak can't pass. A class with fewer than MIN_JOBS records keeps its
// figure. The floor is no higher than the runbook's stop line (the current floor) and no higher than leaves the largest
// expected peak admissible at the host's ordinary idle MemAvailable: its IDLE_PERCENTILE-th percentile over job starts
// with no other job pod running, so that an idle host admits any pod, the deadlock of 2026-12-02 (#2558).
export const RULES = { headroom: 0.1, stepMiB: 256, minJobs: 20, idlePercentile: 5 };

// Per-request time and the requests in flight: one request is one folder's listing or one record, a fixed unit.
const REQUEST_SECONDS = 30;
const CONCURRENCY = 16;

const MIB = 1024 * 1024;
// What the producer writes (aid-zuul-config's playbooks/base/memory.yaml): times to the second, in UTC.
const TIME = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/;

// One job-memory.json as the measurement: MiB, times in milliseconds. Throws on a record of another shape, so that the
// collector counts it unreadable rather than measure from it: every field the figures use must be what the producer
// writes. Only `start` may be null (the pre-run wrote none), and `memory.max` the literal `max` (no limit).
export function parseRecord(record) {
  if (record?.version !== 1) throw new Error(`a memory record of version ${record?.version}, not 1`);
  const namespace = LABELS[record.label];
  if (!namespace) throw new Error(`a memory record of the label ${record.label}, which has no namespace here`);
  for (const name of ["build", "job", "pipeline"]) {
    if (typeof record[name] !== "string" || !/^[A-Za-z0-9._-]+$/.test(record[name])) throw new Error(`a memory record without a ${name}`);
  }
  const fail = (what) => {
    throw new Error(`the memory record of ${record.build}: ${what}`);
  };
  const moment = (value, name) => {
    if (typeof value?.at !== "string" || !TIME.test(value.at) || !Number.isFinite(Date.parse(value.at))) fail(`${name}.at is not a time`);
    const match = /^MemAvailable:\s+(\d+) kB$/.exec(typeof value.memAvailable === "string" ? value.memAvailable : "");
    if (!match) fail(`${name}.memAvailable is not MemAvailable in kB`);
    return { at: Date.parse(value.at), availableMiB: Number(match[1]) / 1024 };
  };
  const start = record.start === null ? null : moment(record.start, "start");
  const end = moment(record.end, "end");
  if (start && start.at > end.at) fail("it ends before it starts");
  const cgroup = record.cgroup ?? {};
  const text = (name) => (typeof cgroup[name] === "string" ? cgroup[name].trim() : "");
  if (!/^\d+$/.test(text("memory.peak")) || Number(text("memory.peak")) <= 0) fail("memory.peak is not a positive count of bytes");
  const max = text("memory.max");
  if (max !== "max" && !/^\d+$/.test(max)) fail("memory.max is neither bytes nor max");
  const events = {};
  for (const line of text("memory.events").split("\n")) {
    const match = /^([a-z_]+) (\d+)$/.exec(line);
    if (!match) fail(`memory.events has the line ${JSON.stringify(line)}`);
    events[match[1]] = Number(match[2]);
  }
  if (!("oom_kill" in events)) fail("memory.events has no oom_kill");
  return {
    build: record.build, job: record.job, pipeline: record.pipeline, label: record.label, namespace,
    peakMiB: Number(text("memory.peak")) / MIB,
    limitMiB: max === "max" ? null : Number(max) / MIB,
    oomKills: events.oom_kill,
    startAt: start?.at ?? null, endAt: end.at,
    startAvailableMiB: start?.availableMiB ?? null, endAvailableMiB: end.availableMiB,
  };
}

// Nearest rank: the smallest value with at least p% of the values at or below it.
export function percentile(values, p) {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.max(0, Math.ceil((p / 100) * sorted.length) - 1)];
}

const round = (value) => (value === null ? null : Math.round(value));
const spread = (values) => ({
  count: values.length, min: round(percentile(values, 0)), p5: round(percentile(values, 5)),
  p50: round(percentile(values, 50)), p95: round(percentile(values, 95)), max: round(percentile(values, 100)),
});

// The host's MemAvailable at each job start, idle when no other record's pod was running then. Times are to the second,
// so another pod that started in the same second counts as running: a tie never makes a start idle.
export function startsByLoad(records) {
  const spans = records.filter((r) => r.startAt !== null);
  const idle = [];
  const busy = [];
  for (const record of spans) {
    const others = spans.some((o) => o !== record && o.startAt <= record.startAt && record.startAt < o.endAt);
    (others ? busy : idle).push(record.startAvailableMiB);
  }
  return { idle, busy };
}

// The report and the figures, from the records and the current admission.json.
export function summarize(records, current, rules = RULES) {
  const notes = [];
  const classes = {};
  const expectedMiB = {};
  for (const namespace of Object.keys(current.expectedMiB)) {
    const mine = records.filter((r) => r.namespace === namespace);
    const peaks = mine.map((r) => r.peakMiB);
    // The cap is the largest limit any of the class's pods had (none if one had no limit): a pod's peak can't pass its
    // own limit, so the cap never falls below a peak seen, even when the window spans a change of the pods' template.
    const limits = [...new Set(mine.map((r) => r.limitMiB))];
    const limit = limits.length === 0 || limits.includes(null) ? null : Math.max(...limits);
    if (limits.length > 1) notes.push(`${namespace}: its pods had different limits in the window: ${limits.map((v) => (v === null ? "max" : round(v))).join(", ")}`);
    classes[namespace] = {
      peakMiB: spread(peaks), limitMiB: limit === null ? null : round(limit),
      oomKills: mine.reduce((sum, r) => sum + r.oomKills, 0),
      jobs: Object.fromEntries([...new Set(mine.map((r) => r.job))].sort()
        .map((job) => [job, round(Math.max(...mine.filter((r) => r.job === job).map((r) => r.peakMiB)))])),
    };
    if (mine.length < rules.minJobs) {
      expectedMiB[namespace] = current.expectedMiB[namespace];
      notes.push(`${namespace}: ${mine.length} records, fewer than ${rules.minJobs}: keeps ${current.expectedMiB[namespace]}`);
      continue;
    }
    const wanted = Math.ceil((Math.max(...peaks) * (1 + rules.headroom)) / rules.stepMiB) * rules.stepMiB;
    expectedMiB[namespace] = limit === null ? wanted : Math.min(wanted, Math.floor(limit));
  }
  const { idle, busy } = startsByLoad(records);
  let floorMiB = current.floorMiB;
  if (idle.length < rules.minJobs) {
    notes.push(`${idle.length} idle starts, fewer than ${rules.minJobs}: the floor keeps ${current.floorMiB}`);
  } else {
    const ordinary = percentile(idle, rules.idlePercentile);
    const room = Math.floor((ordinary - Math.max(...Object.values(expectedMiB))) / rules.stepMiB) * rules.stepMiB;
    floorMiB = Math.max(0, Math.min(current.floorMiB, room));
    if (room < 0) notes.push(`the ordinary idle host (${round(ordinary)} MiB) can't hold the largest expected peak: floor 0`);
  }
  return {
    records: records.length, classes,
    availableMiB: { idle: spread(idle), busy: spread(busy) },
    admission: { floorMiB, rampSeconds: current.rampSeconds, expectedMiB },
    notes,
  };
}

const days = (since, until) => {
  const out = [];
  for (let day = Date.parse(`${since}T00:00:00Z`); day <= Date.parse(`${until}T00:00:00Z`); day += 86400000) {
    out.push(new Date(day).toISOString().slice(0, 10));
  }
  if (out.length === 0) throw new Error(`no day from ${since} to ${until}`);
  return out;
};

async function get(url) {
  const response = await fetch(url, { headers: { accept: "application/json" }, signal: AbortSignal.timeout(REQUEST_SECONDS * 1000) });
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
  return response.json();
}

async function pool(items, work) {
  const results = [];
  let next = 0;
  const worker = async () => {
    while (next < items.length) {
      const index = next++;
      results[index] = await work(items[index]);
    }
  };
  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, items.length) }, worker));
  return results;
}

// Every record of the window. A build without one (a job with no pod, or from before the base job made them) is
// skipped; a record that can't be read or parsed is counted in `unreadable` with its reason, never dropped silently.
export async function collect({ logs = LOGS, since, until }) {
  const builds = [];
  for (const day of days(since, until ?? since)) {
    const listing = (await get(`${logs}/${day}/`)) ?? [];
    for (const entry of listing) if (entry.is_dir) builds.push(`${logs}/${day}/${entry.name.replace(/\/$/, "")}`);
  }
  const unreadable = [];
  const seen = new Set();
  const records = [];
  for (const result of await pool(builds, async (build) => {
    try {
      const record = await get(`${build}/job-memory.json`);
      return record === null ? null : parseRecord(record);
    } catch (error) {
      unreadable.push(`${build}: ${error.message}`);
      return null;
    }
  })) {
    if (result && !seen.has(result.build)) {
      seen.add(result.build);
      records.push(result);
    }
  }
  return { builds: builds.length, records, unreadable };
}

function parseArgs(argv) {
  const options = { logs: LOGS, write: false };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--write") options.write = true;
    else if (["--since", "--until", "--logs"].includes(arg) && i + 1 < argv.length) options[arg.slice(2)] = argv[++i];
    else throw new Error(`usage: node ci/zuul/memory-peaks.mjs --since <YYYY-MM-DD> [--until <YYYY-MM-DD>] [--logs <url>] [--write]; not ${arg}`);
  }
  for (const name of ["since", "until"]) {
    if (options[name] !== undefined && !/^\d{4}-\d\d-\d\d$/.test(options[name])) throw new Error(`--${name} is a day, YYYY-MM-DD`);
  }
  if (!options.since) throw new Error("--since <YYYY-MM-DD> is required");
  return options;
}

export async function main(argv, admissionFile = ADMISSION) {
  const options = parseArgs(argv);
  const current = JSON.parse(readFileSync(admissionFile, "utf8"));
  const { builds, records, unreadable } = await collect(options);
  const report = { window: { since: options.since, until: options.until ?? options.since }, builds, unreadable, ...summarize(records, current) };
  if (options.write) {
    // Figures from part of the window would look measured: none are written while a record could not be read.
    if (unreadable.length) throw new Error(`${unreadable.length} records could not be read; nothing written: ${unreadable[0]}`);
    writeFileSync(admissionFile, `${JSON.stringify(report.admission, null, 2)}\n`);
  }
  return report;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).then(
    (report) => console.log(JSON.stringify(report, null, 2)),
    (error) => {
      console.error(`memory-peaks: ${error.message}`);
      process.exit(1);
    },
  );
}
