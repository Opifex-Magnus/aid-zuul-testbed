// Which instance of the build farm a `dev` client builds on (#2626, #2861; ci/zuul/two-hosts.md, "The farm", "Who picks").
//
// Bazel can't change its instance during a build, so a client picks once, before Bazel starts: it writes a small blob
// unique to it (its id, the time and random bytes) to `dev` through the farm's frontend, reads it back, and asks
// `ActionCache/GetActionResult` for that fresh digest (expecting `NOT_FOUND`), each call with a deadline of `deadlineMs`
// (ci/farm-probe.json, the one place for the names and the deadline). Only all three passing counts: Write+Read proves
// `frontend -> storage-0` CAS (never an empty-blob read, which bb-storage answers without storage, nor FindMissingBlobs,
// which the frontend's existence cache can answer alone), and GetActionResult proves `frontend -> usage -> storage-0`
// ActionCache (#2861). On any failure the client builds on `dev/cold`, the cold instance (whose ActionCache bypasses
// `usage` and `storage-0`), through an rc line for Bazel's `remote` config: a main-tier configuration (ci-main,
// zuul-post) names `main` after it, so it keeps `main`.
//
// The two callers, each with the TLS and the credential its Bazel uses:
//   zuul  a job's pre-run (ci/downloads.py prepare --farm-probe): the executor of .bazelrc's `zuul` config, the farm CA
//         of `remote`, and the credential helper the node's system rc (/etc/bazel.bazelrc) names for that host.
//   box   a box's tools/bazel (ci/box-bazel.mjs): `remote`'s executor, CA and credential helper.
//
//   node ci/farm-probe.mjs zuul|box [--pipeline P] [--id ID] [--executor URL] [--ca PATH] [--credential-helper PATH]
//                                   [--node-rc PATH]
// prints one JSON object: {instance, probed, cold, message, rc}; rc is the bazelrc text to add, or null.
// The gRPC calls are hand-encoded over node:http2 (ByteStream Write/Read and ActionCache GetActionResult): no dependency.
import { createHash, randomBytes, randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import http2 from "node:http2";
import { hostname } from "node:os";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

export const root = resolve(import.meta.dirname, "..");
export const settings = JSON.parse(readFileSync(resolve(import.meta.dirname, "farm-probe.json"), "utf8"));

/** The bazelrc text that makes Bazel's `remote` config, and so every `dev` client config, use instance. */
export const instanceRc = (instance, config = settings) => `common:${config.bazelConfig} --remote_instance_name=${instance}\n`;

// ---- bazelrc ------------------------------------------------------------------------------------------------------

const read = (path) => { try { return readFileSync(path, "utf8"); } catch { return null; } };

/** The last value of `common:<config> --<flag>=<value>` in an rc file's text, or null. */
export function rcFlag(text, config, flag) {
  let value = null;
  for (const line of (text ?? "").split("\n")) {
    const match = line.trim().match(/^common:(\S+)\s+--([a-z_]+)=(\S*)$/);
    if (match && match[1] === config && match[2] === flag) value = match[3];
  }
  return value;
}

/** Where and how a client reaches the farm, as its Bazel does; or {skip} when it is not a farm client. */
export function clientFor(kind, { workspace = root, nodeRc = "/etc/bazel.bazelrc", executor, ca, credentialHelper } = {}) {
  if (kind !== "zuul" && kind !== "box") throw new Error(`farm-probe: unknown client ${kind}, not zuul or box`);
  const rc = read(resolve(workspace, ".bazelrc"));
  executor ??= rcFlag(rc, kind === "zuul" ? "zuul" : "remote", "remote_executor");
  // Bazel reads --tls_certificate from the checkout's root.
  ca ??= rcFlag(rc, "remote", "tls_certificate");
  if (!executor || !ca) throw new Error("farm-probe: .bazelrc names no remote executor or farm CA");
  const url = new URL(executor);
  if (!credentialHelper) {
    const spec = rcFlag(kind === "zuul" ? read(nodeRc) : rc, "remote", "credential_helper");
    const [host, path] = spec?.split(/=(.*)/s) ?? [];
    if (!path || host !== url.hostname) {
      return { skip: kind === "zuul" ? `${nodeRc} names no farm credential helper for ${url.hostname}: not a farm client` : `.bazelrc names no credential helper for ${url.hostname}` };
    }
    credentialHelper = path.replaceAll("%workspace%", workspace);
  }
  return { executor, ca: resolve(workspace, ca), credentialHelper };
}

/** The gRPC metadata the credential helper gives for uri, as Bazel asks it (`<helper> get`, the request on stdin). */
export function credentialMetadata(helper, uri, { timeoutMs = settings.credentialTimeoutMs, env = process.env } = {}) {
  // The box wrapper's diagnostics directory is for Bazel's own helper calls.
  const { AID_BAZEL_CREDENTIAL_DIAGNOSTICS: _, ...rest } = env;
  // The answer holds the credential: never logged, never in an error.
  const answer = spawnSync(helper, ["get"], { input: JSON.stringify({ uri }), encoding: "utf8", timeout: timeoutMs,
    env: rest, stdio: ["pipe", "pipe", "ignore"], maxBuffer: 1024 * 1024 });
  if (answer.error?.code === "ETIMEDOUT") throw new Error(`the credential helper gave no answer within ${timeoutMs / 1000} s`);
  if (answer.error || answer.status !== 0) throw new Error(`the credential helper failed (${answer.error?.code ?? `exit ${answer.status ?? answer.signal}`})`);
  let headers;
  try { headers = JSON.parse(answer.stdout).headers ?? {}; } catch { throw new Error("the credential helper's answer is not JSON"); }
  const metadata = {};
  for (const [name, values] of Object.entries(headers)) {
    if (!/^[A-Za-z0-9-]+$/.test(name) || !Array.isArray(values) || !values.every((value) => typeof value === "string")) {
      throw new Error("the credential helper's answer has a malformed header");
    }
    metadata[name.toLowerCase()] = values.length === 1 ? values[0] : values;
  }
  return metadata;
}

// ---- Protocol Buffers and gRPC over HTTP/2: ByteStream Write/Read and ActionCache GetActionResult ------------------

const varint = (value) => {
  const bytes = [];
  let n = BigInt(value);
  do {
    let byte = Number(n & 0x7fn);
    n >>= 7n;
    if (n) byte |= 0x80;
    bytes.push(byte);
  } while (n);
  return Buffer.from(bytes);
};
/** A message from [number, value] fields: a number or boolean is a varint, a string or Buffer length-delimited. */
export function encode(fields) {
  return Buffer.concat(fields.filter(([, value]) => value !== undefined).map(([number, value]) => {
    if (typeof value === "number" || typeof value === "boolean") return Buffer.concat([varint(number << 3), varint(Number(value))]);
    const bytes = Buffer.from(value);
    return Buffer.concat([varint((number << 3) | 2), varint(bytes.length), bytes]);
  }));
}
/** A message's fields: number -> [value, ...]; a varint as a Number, a length-delimited field as a Buffer. */
export function decode(buffer) {
  const fields = {};
  let at = 0;
  const next = () => {
    let n = 0n, shift = 0n, byte;
    do {
      if (at >= buffer.length) throw new Error("truncated protobuf");
      byte = buffer[at++];
      n |= BigInt(byte & 0x7f) << shift;
      shift += 7n;
    } while (byte & 0x80);
    return n;
  };
  while (at < buffer.length) {
    const key = Number(next());
    const [number, type] = [key >> 3, key & 7];
    let value;
    if (type === 0) value = Number(next());
    else if (type === 2) { const length = Number(next()); value = buffer.subarray(at, at + length); at += length; }
    else if (type === 1) { value = buffer.subarray(at, at + 8); at += 8; }
    else if (type === 5) { value = buffer.subarray(at, at + 4); at += 4; }
    else throw new Error(`protobuf wire type ${type}`);
    if (at > buffer.length) throw new Error("truncated protobuf");
    (fields[number] ??= []).push(value);
  }
  return fields;
}

export const frame = (message) => { const head = Buffer.alloc(5); head.writeUInt32BE(message.length, 1); return Buffer.concat([head, message]); };
function unframe(buffer) {
  const messages = [];
  let at = 0;
  while (at < buffer.length) {
    if (buffer.length - at < 5 || buffer[at] !== 0) throw new Error("a malformed or compressed gRPC message");
    const length = buffer.readUInt32BE(at + 1);
    if (buffer.length - at - 5 < length) throw new Error("a truncated gRPC message");
    messages.push(buffer.subarray(at + 5, at + 5 + length));
    at += 5 + length;
  }
  return messages;
}

const codes = ["OK", "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND", "ALREADY_EXISTS",
  "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION", "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED",
  "INTERNAL", "UNAVAILABLE", "DATA_LOSS", "UNAUTHENTICATED"];
const GRPC_NOT_FOUND = 5;
const short = (text) => (text.length > 200 ? `${text.slice(0, 200)}…` : text);
// A refused connection or a certificate the CA doesn't vouch for reaches the stream as a cancel; say what caused it.
const reason = (error) => {
  const cause = error.cause ?? error;
  return new Error(cause.code ? `${cause.code}: ${short(cause.message)}` : short(cause.message));
};

/**
 * One unary or server-streaming call with one request message, on its own connection: the deadline covers connecting
 * too. Resolves to the response messages; rejects with a short reason (with `.grpcStatus` for non-zero gRPC statuses).
 */
export function call({ executor, ca, metadata = {}, path, message, deadlineMs = settings.deadlineMs }) {
  const url = new URL(executor);
  if (url.protocol !== "grpcs:" && url.protocol !== "grpc:") throw new Error(`farm-probe: ${executor} is not grpcs:// or grpc://`);
  const origin = `${url.protocol === "grpcs:" ? "https" : "http"}://${url.host}`;
  return new Promise((resolvePromise, rejectPromise) => {
    let session, stream, settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      stream?.close(http2.constants.NGHTTP2_CANCEL);
      session?.destroy();
      if (error) rejectPromise(error); else resolvePromise(value);
    };
    const timer = setTimeout(() => finish(new Error(`no answer within ${deadlineMs / 1000} s`)), deadlineMs);
    try {
      session = http2.connect(origin, url.protocol === "grpcs:" ? { ca: readFileSync(ca) } : {});
    } catch (error) { return finish(new Error(error.message)); }
    session.on("error", (error) => finish(reason(error)));
    stream = session.request({ ":method": "POST", ":path": path, "content-type": "application/grpc", te: "trailers",
      "grpc-timeout": `${deadlineMs}m`, ...metadata });
    const chunks = [];
    let headers = {};
    stream.on("response", (answer) => { headers = { ...answer }; });
    stream.on("trailers", (trailers) => { headers = { ...headers, ...trailers }; });
    stream.on("data", (chunk) => chunks.push(chunk));
    stream.on("error", (error) => finish(reason(error)));
    stream.on("close", () => {
      if (headers[":status"] !== undefined && Number(headers[":status"]) !== 200) return finish(new Error(`HTTP ${headers[":status"]}`));
      const status = headers["grpc-status"];
      if (status === undefined) return finish(new Error("the call ended without a gRPC status"));
      if (Number(status) !== 0) {
        let detail = headers["grpc-message"] ?? "";
        try { detail = decodeURIComponent(detail); } catch {}
        const error = new Error(`${codes[Number(status)] ?? `status ${status}`}${detail ? `: ${short(detail)}` : ""}`);
        error.grpcStatus = Number(status);
        return finish(error);
      }
      try { finish(null, unframe(Buffer.concat(chunks))); } catch (error) { finish(error); }
    });
    stream.end(frame(message));
  });
}

/** The probe's blob: unique to the client and to this call, never empty. */
export const blobFor = (id) => Buffer.from(`AID build farm probe (ci/farm-probe.mjs)\nclient ${id}\nat ${new Date().toISOString()}\nnonce ${randomBytes(16).toString("hex")}\n`);

/**
 * Writes blob to instance, reads it back, and checks ActionCache/GetActionResult for that fresh digest
 * (expecting NOT_FOUND, traversing frontend -> usage -> storage-0). Resolves to {ok, reason, ms}; never rejects.
 */
export async function roundTrip({ executor, ca, metadata, instance, blob, deadlineMs = settings.deadlineMs }) {
  const started = Date.now();
  const hash = createHash("sha256").update(blob).digest("hex");
  // REAPI's resource names: no digest function in the path for SHA-256, as Bazel sends them.
  const step = async (name, run) => {
    try { return await run(); } catch (error) { throw new Error(`${name}: ${error.message}`); }
  };
  try {
    await step("write", async () => {
      const [response, ...rest] = await call({ executor, ca, metadata, deadlineMs, path: "/google.bytestream.ByteStream/Write",
        message: encode([[1, `${instance}/uploads/${randomUUID()}/blobs/${hash}/${blob.length}`], [2, 0], [3, true], [10, blob]]) });
      if (!response || rest.length) throw new Error("not one WriteResponse");
      const committed = decode(response)[1]?.[0] ?? 0;
      if (committed !== blob.length) throw new Error(`${committed} bytes committed, not ${blob.length}`);
    });
    await step("read", async () => {
      const responses = await call({ executor, ca, metadata, deadlineMs, path: "/google.bytestream.ByteStream/Read",
        message: encode([[1, `${instance}/blobs/${hash}/${blob.length}`], [2, 0], [3, 0]]) });
      const back = Buffer.concat(responses.flatMap((response) => decode(response)[10] ?? []));
      if (!back.equals(blob)) throw new Error(back.length === blob.length ? "other bytes back than were written" : `${back.length} bytes back, not the ${blob.length} written`);
    });
    await step("action-cache", async () => {
      try {
        await call({ executor, ca, metadata, deadlineMs, path: "/build.bazel.remote.execution.v2.ActionCache/GetActionResult",
          message: encode([[1, instance], [2, encode([[1, hash], [2, blob.length]])]]) });
      } catch (error) {
        if (error.grpcStatus === GRPC_NOT_FOUND) return;
        throw error;
      }
      throw new Error("unexpected ActionResult for a fresh probe digest");
    });
    return { ok: true, ms: Date.now() - started };
  } catch (error) {
    return { ok: false, reason: error.message, ms: Date.now() - started };
  }
}

/**
 * Picks the instance for a client: settings.warm after a full round trip + action-cache lookup, settings.cold after
 * any failure, and nothing (probed false) for a main-tier pipeline or a node that is not a farm client.
 */
export async function pick({ kind, pipeline, id, config = settings, env = process.env, ...where }) {
  if (pipeline && config.mainPipelines.includes(pipeline)) {
    return { probed: false, instance: null, cold: false, rc: null, message: `farm: not probed: ${pipeline} is main-tier and builds on main` };
  }
  let client;
  try { client = clientFor(kind, where); } catch (error) { client = { error: error.message }; }
  if (client.skip) return { probed: false, instance: null, cold: false, rc: null, message: `farm: not probed: ${client.skip}` };
  const cold = (executor, reason) => ({
    probed: true, instance: config.cold, cold: true, rc: instanceRc(config.cold, config),
    message: `farm: ${config.warm} ${reason.startsWith("action-cache:") ? "did not answer an action-cache lookup" : "did not take and give back a blob"} through ${executor} (${reason}), so Bazel builds on ${config.cold}, the cold cache (ci/zuul/two-hosts.md, "Who picks")`,
  });
  if (client.error) return cold("the farm", client.error);
  let metadata;
  try {
    metadata = credentialMetadata(client.credentialHelper, client.executor.replace(/^grpcs?:/, (scheme) => (scheme === "grpcs:" ? "https:" : "http:")), { timeoutMs: config.credentialTimeoutMs, env });
  } catch (error) { return cold(client.executor, error.message); }
  const blob = blobFor(id || `${kind} ${hostname()}`);
  const result = await roundTrip({ ...client, metadata, instance: config.warm, blob, deadlineMs: config.deadlineMs });
  if (!result.ok) return cold(client.executor, result.reason);
  return { probed: true, instance: config.warm, cold: false, rc: null,
    message: `farm: ${config.warm} took and gave back a blob and checked the action cache through ${client.executor} in ${result.ms} ms, so Bazel builds on ${config.warm}` };
}

/** True when a box command builds and its configuration is a `dev` one: no main-tier config, no local build. */
export function boxProbes(args, command, config = settings) {
  if (!["build", "test", "run", "coverage"].includes(command)) return false;
  const configs = new Set(args.flatMap((arg, i) => arg.startsWith("--config=") ? [arg.slice(9)] : arg === "--config" ? [args[i + 1]] : []));
  if (configs.has("local") || config.mainConfigs.some((name) => configs.has(name))) return false;
  // A caller that names its instance or executor chose for itself.
  return !args.some((arg) => /^--(?:remote_instance_name|remote_executor)(?:=|$)/.test(arg));
}

export async function cli(argv, { env = process.env, out = process.stdout } = {}) {
  const [kind, ...rest] = argv;
  const options = {};
  const names = { "--pipeline": "pipeline", "--id": "id", "--executor": "executor", "--ca": "ca", "--credential-helper": "credentialHelper", "--node-rc": "nodeRc" };
  const usage = `usage: farm-probe.mjs zuul|box ${Object.keys(names).map((name) => `[${name} VALUE]`).join(" ")}`;
  if (kind !== "zuul" && kind !== "box") throw new Error(usage);
  for (let i = 0; i < rest.length; i += 2) {
    if (!names[rest[i]] || rest[i + 1] === undefined) throw new Error(usage);
    options[names[rest[i]]] = rest[i + 1];
  }
  const result = await pick({ kind, env, ...options });
  out.write(`${JSON.stringify(result)}\n`);
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  cli(process.argv.slice(2)).then((code) => { process.exitCode = code; }, (error) => {
    console.error(error.message);
    process.exitCode = 2;
  });
}
