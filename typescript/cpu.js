import { Gaara, GaaraError } from "./index.js";
import { accountConfig, feature, operationDeadline, scripts, stillStarting, told } from "./create-options.js";
import { inspect, isDeepStrictEqual } from "node:util";
import { randomUUID } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";
import { createReadStream } from "node:fs";
import { mkdtemp, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, posix } from "node:path";
import { Readable } from "node:stream";

export class GaaraSandboxError extends GaaraError {
  constructor(message, statusCode, code = "sandbox_error") {
    super(code, message);
    this.name = new.target.name;
    this.statusCode = statusCode;
  }
}
export class GaaraNotFoundError extends GaaraSandboxError {}
export class GaaraAuthenticationError extends GaaraSandboxError {}
export class GaaraForbiddenError extends GaaraSandboxError {}
export class GaaraPlanRequiredError extends GaaraForbiddenError {}
export class GaaraRateLimitError extends GaaraSandboxError {}
export class GaaraConflictError extends GaaraSandboxError {}
export class GaaraBadRequestError extends GaaraSandboxError {}
export class GaaraValidationError extends GaaraBadRequestError {}
export class GaaraTimeoutError extends GaaraSandboxError {}
export class GaaraConnectionError extends GaaraSandboxError {}
export class GaaraInternalServerError extends GaaraSandboxError {}
export class GaaraServiceUnavailableError extends GaaraSandboxError {}
export class GaaraFileNotFoundError extends GaaraNotFoundError {}
export class GaaraFileAccessDeniedError extends GaaraForbiddenError {}
export class GaaraInvalidFilePathError extends GaaraBadRequestError {}
export class GaaraFileReadFailedError extends GaaraInternalServerError {}
export class GaaraProcessExecutionTimeoutError extends GaaraTimeoutError {}
export class GaaraProcessNotFoundError extends GaaraNotFoundError {}
export class GaaraGoneError extends GaaraSandboxError {}
export class GaaraSessionEndedError extends GaaraGoneError {}
export class GaaraCommandAlreadyCompletedError extends GaaraGoneError {}

const errors = new Map();
function register(codes, ErrorClass, status, safe) {
  for (const key of codes.split(" ")) errors.set(key, { ErrorClass, status, safe });
}
register("not_found", GaaraNotFoundError, 404, "The sandbox was not found.");
register("not_logged_in", GaaraAuthenticationError, 401, "Check your Gaara API key.");
register("key_no_right", GaaraForbiddenError, 403, "This API key can't do that. Create one with more permissions in the dashboard.");
// Not a missing sandbox. A caller may take that for a finished deletion.
register("environment_not_found", GaaraBadRequestError, 404, "This environment doesn't exist in the workspace of your API key.");
register("command_not_found", GaaraProcessNotFoundError, 404, "The command was not found.");
register("name_taken already_exists", GaaraConflictError, 409, "The requested name is already in use.");
register("not_empty", GaaraConflictError, 409, "The directory is not empty.");
register("sandbox_busy desktop_busy", GaaraConflictError, 409, "The sandbox is busy.");
register("sandbox_stopped sandbox_ended sandbox_queued queue_abandoned", GaaraConflictError, 409, "The sandbox is not running.");
register("capacity no_room no_capacity small_available", GaaraServiceUnavailableError, 503, "There is no available capacity for this sandbox.");
register("not_ready desktop_starting", GaaraServiceUnavailableError, 503, "The sandbox is not ready yet.");
register("server_busy creates_paused", GaaraServiceUnavailableError, 503, "Gaara is temporarily unavailable.");
register("network_unverified", GaaraServiceUnavailableError, 503, "Internet access could not be verified.");
register("sandbox_failed server_error", GaaraInternalServerError, 500, "The sandbox could not run the command.");
register("server_unreachable", GaaraConnectionError, undefined, "Could not reach the Gaara server.");
register("queue_timeout timeout", GaaraTimeoutError, undefined, "The command request timed out.");
register("plan_required", GaaraPlanRequiredError, 402, "You need a plan to start a sandbox.");
register("start_limit too_many_requests rate_limited state_change_limit", GaaraRateLimitError, 429, "Too many requests. Try again later.");
register("traffic_limit", GaaraRateLimitError, 429, "The account traffic limit was reached.");
register("command_record_limit", GaaraRateLimitError, 429, "The sandbox command limit was reached.");
register("stored_limit", GaaraForbiddenError, 403, "The account storage limit was reached.");
register("running_limit key_limit", GaaraForbiddenError, 403, "An account limit was reached.");
register("no_credit low_credit vm_paused_no_credit", GaaraForbiddenError, 403, "The account has insufficient credit.");
register("spending_limit", GaaraForbiddenError, 403, "The account spending limit was reached.");
register("network_blocked", GaaraForbiddenError, 403, "This sandbox has no internet access.");
register("account_suspended not_open payments_closed size_restricted", GaaraForbiddenError, 403, "This account cannot perform the requested operation.");
register("is_directory not_directory", GaaraInvalidFilePathError, 400, "The file or directory type is incorrect.");
register("too_large picture_too_large", GaaraBadRequestError, 413, "The request is too large.");
register("not_supported cannot_pause", GaaraBadRequestError, 400, "This sandbox does not support that operation.");
register("invalid_request", GaaraBadRequestError, 400, "Invalid command or environment.");
register("permission_denied", GaaraFileAccessDeniedError, 403, "Permission denied.");
register("file_not_found", GaaraFileNotFoundError, 404, "The file was not found.");
register("input_closed", GaaraCommandAlreadyCompletedError, 410, "The command input is closed.");
register("output_expired", GaaraGoneError, 410, "The command output has expired.");
register("name_in_use", GaaraConflictError, 409, "The requested name is already in use.");
// Not a conflict. A caller may repeat after one of those, and these commands may have run.
register("output_lost", GaaraSandboxError, 409, "The command ran, but its output couldn't be delivered. " +
  "It may be too large or not plain text. Write it to a file and download the file.");
register("outcome_unknown", GaaraSandboxError, 409, "The command may have run, but its result is unknown. " +
  "Check the sandbox before you run it again.");


function fail(feature) {
  throw new GaaraSandboxError("Gaara CPU sandboxes do not support " + feature + ".", 400, "not_supported");
}
function check(ok, message) {
  if (!ok) throw new GaaraValidationError(message, 400, "invalid_request");
}
function translated(e, sensitive = false) {
  if (e instanceof GaaraSandboxError || e?.name === "AbortError") return e;
  if (!(e instanceof GaaraError)) return new GaaraSandboxError("Could not complete the sandbox operation.");
  const { ErrorClass = GaaraSandboxError, status, safe } = errors.get(e.code) ?? {};
  const old = "This VM was made before variables were available. Create a new VM to use them.";
  // Don't repeat what the server said, and don't claim that a command never ran.
  const words = e.command_id && !["output_lost", "command_not_found", "output_expired"].includes(e.code)
    ? errors.get("outcome_unknown").safe : safe ?? "Gaara refused the command or environment.";
  const message = sensitive && e.message !== old && !e[told] ? words : e.message;
  const error = new ErrorClass(message, status, e.code);
  error.sandbox_id = e.sandbox_id;
  error.command_id = e.command_id;
  error.retry_after = e.retry_after;
  error.reason = e.reason;
  error.window = e.window;
  error.limit = e.limit;
  if (e.sandbox_id && !message.includes(e.sandbox_id)) {
    error.message += e.message.includes("The new sandbox was deleted.")
      ? " Deleted sandbox ID " + e.sandbox_id + "."
      : e.message === stillStarting ? " Its ID is " + e.sandbox_id + "."
      : " Sandbox " + e.sandbox_id + " may still exist and cost money. Check client.list().";
  }
  return error;
}
async function call(fn, sensitive) {
  try { return await fn(); } catch (e) { throw translated(e, sensitive); }
}
function deadline(seconds) {
  check(seconds == null || Number.isFinite(seconds) && seconds >= 0, "Expected a nonnegative timeout in seconds.");
  return seconds ? performance.now() + seconds * 1000 : Infinity;
}
function remaining(end) {
  if (performance.now() >= end) throw new GaaraTimeoutError("Sandbox operation timed out.", 408, "timeout");
  return end === Infinity ? 0 : (end - performance.now()) / 1000;
}
function record(v) { return !!v && typeof v === "object" && !Array.isArray(v); }
function fields(obj, allowed, defaults = {}) {
  check(record(obj), "Expected an options object.");
  for (const [k, v] of Object.entries(obj)) {
    if (v != null && !allowed.includes(k) && !(Object.hasOwn(defaults, k) && isDeepStrictEqual(v, defaults[k]))) fail(k);
  }
}
function unavailable(name) {
  return new Proxy({}, { get(_, key) {
    if (typeof key === "string" && key !== "then" && key !== "toJSON") return () => fail(name + "." + key);
  } });
}
function warnTarget(target) {
  if (target != null) process.emitWarning("target has no effect. Sandboxes run in Gaara's own location.");
}
export class Config {
  constructor(options = {}) {
    fields(options, ["apiKey", "target", "connectionPoolMaxsize", "requestTimeout"], { otelEnabled: false });
    warnTarget(options.target);
    Object.defineProperty(this, "apiKey", { value: options.apiKey });
    this.requestTimeout = options.requestTimeout;
    deadline(this.requestTimeout);
  }
  [inspect.custom]() { return "Config {}"; }
}
export const CodeLanguage = Object.freeze({ PYTHON: "python", JAVASCRIPT: "javascript", TYPESCRIPT: "typescript" });
export const SandboxState = Object.freeze({ STARTED: "started", STOPPED: "stopped", DELETED: "deleted",
  STARTING: "starting", STOPPING: "stopping", ERROR: "error" });
export class Resources { constructor(options = {}) { Object.assign(this, options); } }
export class CreateSandboxBaseParams {
  constructor(options = {}) { Object.assign(this, options); }
  [inspect.custom]() { return this.constructor.name + " {}"; }
  toJSON() { return {}; }
}
export class CreateSandboxFromImageParams extends CreateSandboxBaseParams {}
export class CreateSandboxFromSnapshotParams extends CreateSandboxBaseParams {}
export class ListSandboxesQuery { constructor(options = {}) { Object.assign(this, options); } }

const imageError = "Use the standard image with Ubuntu 24.04 and Python 3.12.";
export class Image {
  constructor(name) { this.name = name; }
  static base(name) { return new Image(name); }
  static debianSlim(version) { check(version === "3.12", imageError); return new Image("python:3.12-slim"); }
  static fromDockerfile() { fail("image builds"); }
  static fromDockerfileContent() { fail("image builds"); }
}
for (const name of ["pipInstall", "aptGet", "runCommands", "env", "workdir", "addLocalFile", "addLocalDir", "cmd", "entrypoint"]) {
  Image.prototype[name] = () => fail("image." + name);
}

const ownerKey = "gaara.sh/module", languageKey = "gaara.sh/code-language";
const reserved = key => key.startsWith("gaara.sh/");
const metadata = { names: /^[A-Za-z_][A-Za-z0-9_]{0,127}$/, reserved: ["HOME", "USER", "LOGNAME", "SHELL"],
  maxVars: 100, bytes: 65536, maxLabels: 18, keys: /^[A-Za-z0-9._/-]{1,63}$/, valueLength: 255 };
function validateLabels(labels) {
  check(record(labels) && Object.keys(labels).length <= metadata.maxLabels, "Supply at most 18 labels.");
  for (const [key, value] of Object.entries(labels)) {
    check(metadata.keys.test(key) && !reserved(key), "Invalid or reserved label key.");
    check(typeof value === "string" && [...value].length <= metadata.valueLength && !value.includes("\0"),
      "Invalid label value for " + key);
  }
}
function environment(env, vm = false) {
  check(record(env), "Expected environment variables.");
  if (vm) check(Object.keys(env).length <= metadata.maxVars, "Supply at most 100 variables.");
  let bytes = 0;
  for (const [name, value] of Object.entries(env)) {
    check(metadata.names.test(name), "Invalid environment variable name.");
    if (vm) check(!metadata.reserved.includes(name) && !name.startsWith("GAARA_"), "Reserved variable " + name);
    check(typeof value === "string" && !value.includes("\0") && Buffer.from(value).toString() === value,
      "Invalid environment variable " + name);
    bytes += name.length + Buffer.byteLength(value);
    if (vm) check(bytes <= metadata.bytes, "Environment variables exceed 64 KiB at " + name);
  }
}
function tags(language) {
  return { [ownerKey]: "cpu", ...(!language || language === "python" ? {} : { [languageKey]: language }) };
}
async function supports(api, key) {
  return call(() => api.supports(key));
}
async function createMetadata(api, p, language) {
  const out = {};
  if (p.envVars != null) {
    environment(p.envVars, true);
    if (Object.keys(p.envVars).length) {
      if (!await supports(api, "env")) fail("envVars on this SDK or server");
      out.env = { ...p.envVars };
    }
  }
  if (p.labels != null) validateLabels(p.labels);
  if (await supports(api, "labels")) out.labels = { ...p.labels, ...tags(language) };
  else if (Object.keys(p.labels ?? {}).length) fail("labels on this SDK or server");
  return out;
}
function capacities(config) {
  const sizes = new Map();
  for (const s of config.sizes ?? []) {
    if (!s || s.fits === false || !s.size || ![s.vcpu, s.memory_mb].every(n => Number.isInteger(n) && n > 0)) continue;
    // Only for choosing and showing: these sizes have at least this disk, also where the service doesn't say it.
    const disk = s.disk_gb ?? ({ small: 25, default: 50 })[s.size];
    if (disk != null && (!Number.isInteger(disk) || disk < 1)) continue;
    sizes.set(s.size, { size: s.size, cpu: s.vcpu, memory: s.memory_mb / 1024, disk, stated: s.disk_gb });
  }
  return sizes;
}
function fits(size, request = {}) {
  fields(request, ["cpu", "memory", "disk"]);
  return ["cpu", "memory", "disk"].every(k => {
    if (request[k] == null) return true;
    check(Number.isInteger(request[k]) && request[k] > 0, "Invalid resource " + k);
    return size[k] >= request[k];
  });
}
function select(sizes, request) {
  const [size] = [...sizes.values()].filter(s => fits(s, request))
    .sort((a, b) => a.cpu - b.cpu || a.memory - b.memory || (a.disk ?? Infinity) - (b.disk ?? Infinity));
  check(size, "No offered CPU size fits the requested resources.");
  return size;
}
// Whether the new sandbox has what its size promises. A bigger disk is fine.
function confirms(raw, size, disk) {
  if (!size || raw.size !== size.size) return false;
  const { vcpu, memory_mb, disk_gb } = raw.info;
  return [[vcpu, size.cpu], [memory_mb, size.memory * 1024]].every(([have, want]) => have == null || have === want) &&
    (disk_gb == null || !disk || Number.isInteger(disk_gb) && disk_gb >= disk);
}
function mode(stop) {
  check(Number.isInteger(stop) && stop >= 0 && stop <= 1440, "autoStopInterval must be 0 to 1440 minutes.");
  return stop ? { mode: "standby", idleMinutes: stop } : { mode: "always-on" };
}
function idle(stop, after) {
  check(Number.isInteger(after) && after >= -1, "Invalid autoDeleteInterval.");
  if (after === -1) return null;
  check(stop > 0, "autoDeleteInterval and ephemeral require autoStopInterval of at least 1.");
  check(stop + after <= 1440, "Combined auto-stop and auto-delete cannot exceed 24 hours.");
  return (stop + after) * 60;
}
function ttl(minutes) {
  check(Number.isFinite(minutes) && minutes >= 0 && minutes <= 1440, "ttlMinutes must be between zero and 24 hours.");
  const seconds = minutes * 60;
  check(seconds < 30 || Number.isInteger(seconds), "Specify a TTL in whole seconds.");
  return seconds;
}
function archive(interval) {
  check(Number.isInteger(interval) && interval >= 0, "Invalid autoArchiveInterval.");
  process.emitWarning("autoArchiveInterval has no effect on storage or pricing.");
}
async function discard(box, field) {
  let receipt;
  try { receipt = await box.delete(); } catch { /* No confirmation. */ }
  const action = receipt?.ok === true || receipt?.deleted === true
    ? "Deleted sandbox " + box.id + "."
    : "Sandbox " + box.id + " may still exist and cost money. Check client.list().";
  const error = new GaaraSandboxError("Gaara did not confirm " + field + ". " + action);
  error.sandbox_id = box.id;
  throw error;
}

export class SnapshotService {
  #client;
  constructor(client) { this.#client = client; }
  async #collection() {
    if (!await supports(this.#client._api, "snapshot")) fail("snapshots on this server");
    return this.#client._api.snapshots;
  }
  async get(name) {
    const collection = await this.#collection();
    return call(() => collection.get(name));
  }
  async list(query = {}, oldLimit) {
    if (typeof query === "number" || oldLimit !== undefined) {
      query = { page: typeof query === "number" ? query : undefined, limit: oldLimit };
    }
    fields(query, ["page", "limit", "sourceSandboxId"]);
    const { page = 1, limit, sourceSandboxId } = query;
    for (const n of [page, limit]) if (n !== undefined)
      check(Number.isSafeInteger(n) && n > 0, "Use a positive page and limit.");
    const collection = await this.#collection();
    let all = await call(() => collection.list());
    if (sourceSandboxId != null) all = all.filter(item => item.sourceId === sourceSandboxId);
    const width = limit ?? Math.max(1, all.length), start = (page - 1) * width;
    return { items: all.slice(start, start + width), total: all.length, page, totalPages: Math.ceil(all.length / width) };
  }
  async delete(snapshot) {
    const collection = await this.#collection();
    await call(() => collection.delete(typeof snapshot === "string" ? snapshot : snapshot?.id));
  }
  async create() { fail("snapshot creation from an image"); }
  async activate() { fail("snapshot activation"); }
}
function sameNetwork(source, copy) {
  if (!Object.hasOwn(source.info, "network")) return true;
  const before = source.info.network, after = copy.info.network;
  if (!record(before) || !record(after) || !["open", "none", "allow"].includes(before.mode) ||
      before.mode !== after.mode) return false;
  const entries = [before, after].map(policy =>
    policy.mode !== "allow" && policy.allow === undefined ? [] : policy.allow);
  if (!entries.every(items => Array.isArray(items) && items.every(item => typeof item === "string"))) return false;
  return isDeepStrictEqual(new Set(entries[0]), new Set(entries[1]));
}

// autoStopInterval is the pause. Without a limit of their own these sandboxes run on.
// An account that can't turn auto-stop off gets the longest time that it can have.
function autoStop(config) {
  const most = config.auto_stop?.most_seconds;
  if (most === null || Number.isSafeInteger(most) && most >= 60) return most;
  return null;
}

function copyLimits(source) {
  const options = {};
  if (source.idleTimeout != null) options.idleTimeout = source.idleTimeout;
  if (source.expiresAt != null) {
    const seconds = Math.floor((Date.parse(source.expiresAt) - Date.now()) / 1000);
    if (!(seconds >= 30 && seconds <= 86400)) fail("fork with remaining lifetime outside 30 seconds to 24 hours");
    options.timeout = seconds;
  }
  return options;
}

export class Client {
  constructor(options) {
    const config = options instanceof Config ? options : new Config(options);
    const apiKey = config.apiKey ?? process.env.GAARA_API_KEY;
    if (!apiKey) throw new GaaraAuthenticationError("Set GAARA_API_KEY or provide apiKey.", 401);
    let url;
    try { url = new URL(process.env.GAARA_URL || "https://app.gaara.sh"); }
    catch { throw new GaaraValidationError("Invalid GAARA_URL."); }
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    check(!url.username && !url.password && (url.origin === "https://app.gaara.sh" ||
      local && ["http:", "https:"].includes(url.protocol)), "Use Gaara or a local test server.");
    try { this._api = new Gaara({ apiKey, url: url.origin }); } catch (e) { throw translated(e, true); }
    this._requestTimeout = config.requestTimeout;
    this._desktops = new Set();
    this._languages = new Map();
    this._sessions = new Map();
    this._terminals = new Map();
    this._timers = new Map();
    this._sizes = new Map();
    this.snapshot = new SnapshotService(this);
    this.volume = unavailable("volume");
    this.secret = unavailable("secret");
  }
  get v0() { return this; }
  toJSON() { return {}; }
  [inspect.custom]() { return "Client {}"; }
  async [Symbol.asyncDispose]() {}
  async _config(own) {
    const config = await call(() => own ? this._api[accountConfig]() : this._api.config());
    this._sizes = capacities(config);
    return config;
  }
  async create(p = {}, options = {}) {
    fields(options, ["timeout", "onSnapshotCreateLogs", "signal"]);
    fields(p, ["name", "timeout", "signal", "target", "language", "snapshot", "image", "resources", "ephemeral", "autoStopInterval",
      "autoDeleteInterval", "autoArchiveInterval", "ttlMinutes", "networkBlockAll", "labels", "envVars"],
      { public: false, kvm: false, spot: false, autoPauseInterval: 0, user: "gaara", secrets: {}, volumes: [] });
    warnTarget(p.target);
    const end = Math.min(deadline(options.timeout ?? 60), deadline(p.timeout), deadline(this._requestTimeout));
    const signal = options.signal ?? p.signal;
    signal?.throwIfAborted();
    const language = p.language ?? "python";
    check(Object.values(CodeLanguage).includes(language), "Choose python, javascript or typescript.");
    const image = p.image instanceof Image ? p.image.name : p.image;
    if (p.image != null) check(["ubuntu:24.04", "python:3.12", "python:3.12-slim"].includes(image), imageError);
    const stop = p.autoStopInterval ?? 15;
    const settings = mode(stop);
    if (p.name != null) settings.name = p.name;
    check(p.ephemeral == null || typeof p.ephemeral === "boolean", "ephemeral must be a boolean.");
    const idleTimeout = idle(stop, p.ephemeral ? 0 : p.autoDeleteInterval ?? -1);
    if (idleTimeout) settings.idleTimeout = idleTimeout;
    const seconds = ttl(p.ttlMinutes ?? 0);
    if (seconds) settings.timeout = Math.max(seconds, 30);
    if (p.autoArchiveInterval != null) archive(p.autoArchiveInterval);
    if (p.networkBlockAll != null) {
      check(typeof p.networkBlockAll === "boolean", "networkBlockAll must be a boolean.");
      settings.internet = !p.networkBlockAll;
    }
    const config = await this._config(true);
    // Without cpu, memory or disk, the service gives the account's own size.
    const asked = ["cpu", "memory", "disk"].some(k => p.resources?.[k] != null);
    let copied;
    if (p.snapshot != null) {
      check(p.image == null, "Choose either a snapshot or an image.");
      const snap = await this.snapshot.get(p.snapshot);
      const capacity = this._sizes.get(snap.size);
      if (!capacity) fail("the snapshot's CPU size");
      copied = { ...capacity, disk: snap.diskGb };
      check(fits(copied, p.resources), "The requested resources exceed the snapshot size.");
      settings.fromSnapshot = snap.id;
      settings.size = snap.size;
    } else {
      const { size } = select(this._sizes, p.resources);
      if (asked) settings.size = size;
    }
    settings.autoStop = autoStop(config);
    settings[operationDeadline] = end;
    if (signal) settings.signal = signal;
    Object.assign(settings, await createMetadata(this._api, p, language));
    remaining(end);
    let raw;
    try { raw = await call(() => this._api.create(settings), !!settings.env); }
    catch (err) {
      if (err instanceof GaaraTimeoutError && !(settings.fromSnapshot && err.sandbox_id) && !err.message.startsWith(stillStarting)) {
        err.message = "Create timed out (" + (err.sandbox_id ?? "no ID returned") +
          (settings.name ? ", requested name " + settings.name : "") + "). Check client.list() before retrying. Charges may apply.";
      }
      if (err.code === "not_supported" && (seconds || idleTimeout)) err.message = "Gaara lifetime support is required. " + err.message;
      throw err;
    }
    const offlineRestore = settings.fromSnapshot && settings.internet === false;
    if (offlineRestore && raw.internet !== false) return discard(raw, "disabled internet");
    const size = this._sizes.get(settings.size ?? raw.size);
    // A copy has the disk of its snapshot, whatever a new sandbox of this size gets.
    const disk = copied ? copied.disk : Math.max(size?.stated ?? 0, p.resources?.disk ?? 0);
    if (!confirms(raw, size, disk)) return discard(raw, "the CPU size");
    if (settings.env || settings.labels) {
      let fetched;
      try { fetched = await this._api.get(raw.id); } catch { return discard(raw, "sandbox metadata"); }
      if (fetched.id !== raw.id || settings.labels && !isDeepStrictEqual(fetched.info.labels, settings.labels) ||
          settings.env && !Object.keys(settings.env).every(k => fetched.info.env_names?.includes(k))) {
        return discard(raw, "sandbox metadata");
      }
      if (offlineRestore && fetched.internet !== false) return discard(raw, "disabled internet");
      raw = fetched;
    }
    this._languages.set(raw.id, language);
    const sandbox = new Sandbox(this, raw);
    sandbox.snapshot = p.snapshot;
    sandbox._timer(seconds, performance.now());
    return sandbox;
  }
  async get(id) {
    check(typeof id === "string" && id, "Supply a sandbox ID or name.");
    const raw = await call(() => this._api.get(id));
    if (!this._sizes.has(raw.size)) await this._config();
    return new Sandbox(this, raw);
  }
  async *list(query = {}, ...rest) {
    if (rest.length) fail("separate list pagination arguments");
    const ranges = [["Cpu", "cpu"], ["MemoryGiB", "memory"], ["DiskGiB", "disk"]];
    fields(query, ["labels", "id", "name", "states", "isPublic", "limit",
      ...ranges.flatMap(([field]) => ["min" + field, "max" + field])]);
    if (query.limit != null) check(Number.isInteger(query.limit) && query.limit > 0, "Use a positive page size.");
    if (query.states != null) check(Array.isArray(query.states), "states must be an array.");
    for (const k of ["id", "name"]) if (query[k] != null) check(typeof query[k] === "string", "Invalid " + k);
    for (const [field] of ranges) for (const k of ["min" + field, "max" + field]) {
      if (query[k] != null) check(Number.isInteger(query[k]) && query[k] >= 0, "Invalid " + k);
    }
    if (query.labels != null) validateLabels(query.labels);
    const filtered = Object.keys(query.labels ?? {}).length > 0;
    if (filtered && !await supports(this._api, "labels")) fail("list label filters on this SDK or server");
    await this._config();
    const data = await call(() => filtered ? this._api.list({ labels: query.labels }) : this._api.list());
    for (const raw of data) {
      if (query.isPublic) continue;
      if (filtered && !Object.entries(query.labels).every(([k, v]) => raw.info.labels?.[k] === v))
        throw new GaaraSandboxError("Gaara did not apply the requested label filter.");
      const box = new Sandbox(this, raw, true);
      if (["id", "name"].some(k => query[k] && !box[k]?.toLowerCase().startsWith(query[k].toLowerCase()))) continue;
      if (query.states?.length && !query.states.includes(box.state)) continue;
      if (ranges.every(([field, key]) => {
        const min = query["min" + field], max = query["max" + field];
        if ((min != null || max != null) && box[key] == null) fail("list filter with unknown " + key);
        return !(box[key] < min || box[key] > max);
      })) yield box;
    }
  }
  async start(box, timeout) { await box.start(timeout); }
  async stop(box) { await box.stop(); }
  async delete(box, timeout, wait) { await box.delete(timeout, wait); }
  async fork() { fail("fork"); }
}

const states = { running: "started", ready: "started", frozen: "stopped", paused: "stopped", saved: "stopped",
  waking: "starting", freezing: "stopping", failed: "error", damaged: "error" };

export class Sandbox {
  #listed;
  constructor(client, box, listed = false) {
    this._client = client;
    this._box = box;
    this.#listed = listed;
    const labels = box.info.labels;
    const language = client._languages.has(box.id) ? client._languages.get(box.id) : (labels && (labels[languageKey] ?? "python"));
    this.language = Object.values(CodeLanguage).includes(language) ? language : undefined;
    this.process = new Process(this);
    this.fs = new FileSystem(this);
    this.git = new Git(this);
    this.computerUse = new ComputerUse(this);
    this.codeInterpreter = unavailable("codeInterpreter");
    this.snapshot = box.info.from_snapshot_id;
  }
  [inspect.custom]() { return "Sandbox " + this.id; }
  toJSON() { return { id: this.id, name: this.name, state: this.state, cpu: this.cpu, memory: this.memory, disk: this.disk }; }
  get id() { return this._box.id; }
  get name() { return this._box.name; }
  get state() { return states[this._box.state] ?? this._box.state; }
  get cpu() { return this._box.info.vcpu ?? this._client._sizes.get(this._box.size)?.cpu; }
  get memory() { return this._box.info.memory_mb / 1024 || this._client._sizes.get(this._box.size)?.memory; }
  get disk() { return this._box.info.disk_gb ?? this._client._sizes.get(this._box.size)?.disk; }
  get public() { return false; }
  get networkBlockAll() { return typeof this._box.internet === "boolean" ? !this._box.internet : undefined; }
  async createSnapshot(name, timeout = 60, includeMemory = false) {
    deadline(timeout);
    if (includeMemory !== false) fail("memory snapshots");
    check(typeof name === "string" && name.trim(), "Supply a snapshot name.");
    if (!await supports(this._client._api, "snapshot")) fail("createSnapshot on this server");
    await call(() => this._box.snapshot(name));
  }
  async fork(params = {}, timeout = 60) {
    fields(params, ["name", "signal"]);
    params.signal?.throwIfAborted();
    const end = Math.min(deadline(timeout), deadline(this._client._requestTimeout));
    const api = this._client._api;
    const config = await call(() => api[accountConfig]());
    if (!feature(config, "fork")) fail("fork on this server");
    const labels = feature(config, "labels");
    const source = await call(() => api.get(this.id));
    check(source.id === this.id, "Unexpected fork source.");
    const { language } = new Sandbox(this._client, source);
    const internet = source.internet === true;
    // Let the app inherit restrictions. An explicit true would open all destinations.
    const options = copyLimits(source);
    options.autoStop = autoStop(config);
    options[operationDeadline] = end;
    if (params.signal) options.signal = params.signal;
    if (params.name !== undefined) options.name = params.name;
    remaining(end);
    const copy = await call(() => source.fork(options));
    check(copy.id !== this.id, "Unexpected fork identity. Check client.list().");
    if (copy.internet !== internet) return discard(copy, "the source internet setting");
    if (!sameNetwork(source, copy)) return discard(copy, "the source network rules");
    if (copy.size !== source.size || copy.mode !== source.mode || copy.idleMinutes !== source.idleMinutes)
      return discard(copy, "the source size and pause mode");
    if (labels) {
      const wanted = tags(language);
      try { await copy.setLabels(wanted); } catch { return discard(copy, "copy labels"); }
      if (!isDeepStrictEqual(copy.info.labels, wanted)) return discard(copy, "copy labels");
    }
    this._client._languages.set(copy.id, language);
    return new Sandbox(this._client, copy);
  }
  get user() { return this._box.info.user ?? "gaara"; }
  get env() { fail("returning environment values. Read them inside the VM"); }
  get envVars() { return this.env; }
  get labels() { return Object.fromEntries(Object.entries(this._box.info.labels ?? {}).filter(([k]) => !reserved(k))); }
  get autoStopInterval() { return this._box.mode === "always-on" ? 0 : this._box.idleMinutes; }
  get autoDeleteInterval() {
    const idle = this._box.idleTimeout;
    if (idle == null) return -1;
    if (!this.autoStopInterval || idle % 60 || idle < this.autoStopInterval * 60) fail("independent idle timeout conversion");
    return idle / 60 - this.autoStopInterval;
  }
  async _ours() {
    return this._client._languages.has(this.id) ||
      this._box.info.labels?.[ownerKey] === "cpu" && await supports(this._client._api, "labels");
  }
  _timer(seconds, start) {
    const timers = this._client._timers;
    clearTimeout(timers.get(this.id));
    timers.delete(this.id);
    if (seconds > 0 && seconds < 30) {
      const timer = setTimeout(() => {
        if (timers.get(this.id) === timer) this.delete().catch(() => process.emitWarning("Early TTL cleanup failed. Check the sandbox."));
      }, Math.max(0, start + seconds * 1000 - performance.now()));
      timers.set(this.id, timer.unref());
    }
  }
  async refreshData() {
    const raw = await call(() => this._client._api.get(this.id));
    check(raw.id === this.id, "Unexpected sandbox identity.");
    this._box = raw;
  }
  async _wait(state, end) {
    while (this.state !== state) {
      if (["deleted", "error"].includes(this.state)) throw new GaaraSandboxError("Sandbox is " + this.state);
      remaining(end);
      try { await this.refreshData(); }
      catch (e) {
        if (state === "deleted" && e instanceof GaaraNotFoundError) break;
        throw e;
      }
      if (this.state !== state && !["error", "deleted"].includes(this.state)) await sleep(Math.min(200, end - performance.now()));
    }
  }
  async waitUntilStarted(timeout = 60) { await this._wait("started", deadline(timeout)); }
  async waitUntilStopped(timeout = 60) { await this._wait("stopped", deadline(timeout)); }
  async start(timeout = 60) {
    const end = deadline(timeout);
    await call(() => this._box.wake().catch(cause => {
      if (cause.code !== "sandbox_stopped") throw cause;
      return this._box.start();
    }));
    await this._wait("started", end);
    if (this._box.idleTimeout && (await this.process._run(["true"], 30)).exitCode) {
      throw new GaaraSandboxError("Could not reset the idle timer after wake.");
    }
  }
  async stop(timeout = 60, force = false) {
    const end = deadline(timeout);
    if (force) fail("force stop");
    await this.refreshData();
    if (this._box.mode === "standby" && this.autoStopInterval &&
        this._box.idleTimeout === this.autoStopInterval * 60 && await this._ours()) return this.delete(remaining(end));
    await call(() => this._box.pause());
    await this._wait("stopped", end);
  }
  async delete(timeout = 60, wait = false) {
    const end = deadline(timeout);
    if (this.#listed && !await this._ours())
      throw new GaaraForbiddenError("This sandbox was not made by this module. Open it with client.get(ID) to delete it.");
    await call(() => this._box.delete());
    this._timer(0);
    for (const map of [this._client._desktops, this._client._languages, this._client._sessions, this._client._terminals]) map.delete(this.id);
    if (wait) await this._wait("deleted", end);
    this._box.info.state = "deleted";
  }
  async updateEnv(env, options = {}) {
    fields(options, ["unset"]);
    environment(env, true);
    const unset = options.unset ?? [];
    check(Array.isArray(unset) && unset.every(k => typeof k === "string"), "Supply variable names to unset.");
    environment(Object.fromEntries(unset.map(k => [k, ""])), true);
    if (!await supports(this._client._api, "env")) fail("updateEnv on this server");
    const remove = [...new Set(unset)].filter(k => !Object.hasOwn(env, k));
    if (Object.keys(env).length || remove.length) await call(() => this._box.setEnv({ set: { ...env }, unset: remove }), true);
  }
  async setLabels(labels) {
    validateLabels(labels);
    if (!this.language || !await supports(this._client._api, "labels")) fail("setLabels");
    const internal = Object.fromEntries(Object.entries(this._box.info.labels ?? {}).filter(([k]) => reserved(k)));
    const updated = { ...labels, ...internal, ...(this._client._languages.has(this.id) ? tags(this.language) : {}) };
    check(Object.keys(updated).length <= 20, "Too many labels including reserved labels.");
    await call(() => this._box.setLabels(updated));
    if (!isDeepStrictEqual(this._box.info.labels, updated)) throw new GaaraSandboxError("Gaara did not confirm the labels.");
    return this.labels;
  }
  async _lifetime() {
    if (!await supports(this._client._api, "lifetime")) fail("changing lifetime limits");
  }
  async setTtl(minutes) {
    const seconds = ttl(minutes);
    await this._lifetime();
    const started = performance.now();
    await call(() => this._box.setLifetime({ timeout: seconds ? Math.max(30, seconds) : null }));
    this._timer(seconds, started);
  }
  async setAutoDeleteInterval(interval) {
    await this._lifetime();
    await this.refreshData();
    await call(() => this._box.setLifetime({ idleTimeout: idle(this.autoStopInterval, interval) }));
  }
  async setAutostopInterval(interval) {
    const change = async n => call(() => this._box.setMode(mode(n).mode, mode(n).idleMinutes));
    mode(interval);
    await this.refreshData();
    const old = this.autoStopInterval, before = this._box.idleTimeout;
    if (before == null) return change(interval).then(() => {});
    await this._lifetime();
    const next = idle(interval, this.autoDeleteInterval);
    const limit = value => call(() => this._box.setLifetime({ idleTimeout: value }));
    const extend = interval > old;
    await (extend ? limit(next) : change(interval));
    try { await (extend ? change(interval) : limit(next)); }
    catch (e) {
      try { await (extend ? limit(before) : change(old)); }
      catch { throw new GaaraSandboxError("Check the mode and idle timeout of sandbox " + this.id); }
      throw e;
    }
  }
  async setAutoArchiveInterval(interval) { archive(interval); }
  async getWorkDir() { return "/workspace"; }
  async getUserHomeDir() {
    const res = await this.process._run(["sh", "-c", 'printf %s "$HOME"'], 30);
    if (res.exitCode || !res.result) throw new GaaraSandboxError("Cannot determine home directory.");
    return res.result;
  }
  async getUserRootDir() { return this.getUserHomeDir(); }
}
for (const method of ["createSshAccess", "validateSshAccess", "revokeSshAccess", "getPreviewLink", "getSignedPreviewUrl",
  "expireSignedPreviewUrl", "archive", "recover", "resize", "waitForResizeComplete", "setPublic",
  "updateSecrets", "updateNetworkSettings", "setAutoPauseInterval", "refreshActivity", "getMetricsLatest",
  "getMetrics", "uploadUrl", "downloadUrl", "rotateSigningKey", "createLspServer"]) {
  Sandbox.prototype[method] = async () => fail(method);
}

const loginShell = 'for s in zsh bash sh; do if command -v "$s" >/dev/null; then exec "$s" -c "$1"; fi; done';
const sessionShell = "\nreadonly _gs_dir=\"$1\"\nif [ \"$2\" = first ]; then\n    /bin/mkdir -m 700 -- \"$_gs_dir\" || exit 125\nfi\n_gs_names=$(compgen -e)\nfor _gs_name in $_gs_names; do\n    printf -v \"_gs_initial_$_gs_name\" '%s' \"${!_gs_name}\"\ndone\nif [ \"$2\" != first ]; then\n    source \"$_gs_dir/state\" || exit 125\nfi\n_gs_save() {\n    umask 077\n    {\n        printf 'cd -- %q || exit 125\\n' \"$PWD\"\n        for _gs_name in $(compgen -e); do\n            case $_gs_name in PWD|OLDPWD|SHLVL|_) continue;; esac\n            _gs_before=\"_gs_initial_$_gs_name\"\n            if [[ -z ${!_gs_before+x} || ${!_gs_before} != \"${!_gs_name}\" ]]; then\n                printf 'export %s=%q\\n' \"$_gs_name\" \"${!_gs_name}\"\n            fi\n        done\n        for _gs_name in $_gs_names; do\n            if [[ -z ${!_gs_name+x} ]]; then printf 'unset %s\\n' \"$_gs_name\"; fi\n        done\n    } > \"$_gs_dir/next\" && /bin/mv -f -- \"$_gs_dir/next\" \"$_gs_dir/state\"\n}\ntrap _gs_save EXIT\n_gs_command=$3\nshift 3\neval -- \"$_gs_command\"\n";
function checked(status) {
  if (status.timed_out || status.end_reason === "time_limit") throw new GaaraProcessExecutionTimeoutError("Command timed out.");
  if (status.skipped || status.truncated) throw new GaaraSandboxError("Command output was truncated.");
  if (status.end_reason && status.end_reason !== "exited") {
    const reasons = { stopped: "stopped", vm_deleted: "sandbox deleted", vm_paused_no_credit: "insufficient credit" };
    throw new GaaraSandboxError("Command ended early. " + (reasons[status.end_reason] ?? "Unexpected termination."));
  }
  return status.exit_code;
}
const logWindow = 16 << 20;
const warnLostLogs = () => process.emitWarning("Older command output is missing. Only retained logs are available.");
async function availableLogs(handle) {
  const out = [], err = [];
  let exitCode, skipped = false, bytes = 0;
  while (bytes < logWindow) {
    const chunk = await handle.read({ wait: 0 });
    if (!chunk) break;
    skipped ||= !!chunk.skipped;
    out.push(chunk.stdout);
    err.push(chunk.stderr);
    if (chunk.state === "finished") {
      exitCode = (await handle.wait()).exit_code;
      break;
    }
    if (!chunk.stdout.length && !chunk.stderr.length) break;
    bytes += chunk.stdout.length + chunk.stderr.length;
  }
  if (skipped) warnLostLogs();
  const stdout = Buffer.concat(out).toString(), stderr = Buffer.concat(err).toString();
  return { stdout, stderr, output: stdout + stderr, exitCode };
}
async function drain(handle, onStdout, onStderr) {
  let skipped = false;
  const out = new TextDecoder(), err = new TextDecoder();
  let stdout = "", stderr = "";
  async function deliver(a, b) {
    stdout += a;
    stderr += b;
    if (a) await onStdout?.(a);
    if (b) await onStderr?.(b);
  }
  for await (const chunk of handle) {
    skipped ||= !!chunk.skipped;
    await deliver(out.decode(chunk.stdout, { stream: true }), err.decode(chunk.stderr, { stream: true }));
  }
  await deliver(out.decode(), err.decode());
  const status = await handle.wait();
  if (skipped || status.skipped) {
    if (!onStdout && !onStderr) throw new GaaraSandboxError("Command output was truncated.");
    warnLostLogs();
  }
  return { stdout, stderr, output: stdout + stderr, exitCode: onStdout || onStderr ? status.exit_code : checked(status) };
}
function byId(map, id, message) {
  if (!map.has(id)) throw new GaaraNotFoundError(message, 404);
  return map.get(id);
}
function lookup(map, id) {
  if (!map.has(id)) map.set(id, new Map());
  return map.get(id);
}
function dimensions(cols, rows) {
  check([cols, rows].every(n => Number.isInteger(n) && n >= 1 && n <= 65535), "Invalid terminal dimensions.");
  return { cols, rows };
}
class PtyHandle {
  #input = Buffer.alloc(0);
  #queue = Promise.resolve();
  #timer;
  #done;
  #connected = true;
  constructor(handle, info, onData) {
    this._handle = handle;
    this.info = info;
    this._connect(onData);
  }
  get id() { return this.info.id; }
  get exitCode() { return this.info.exitCode; }
  get isConnected() { return this.#connected && this.info.active; }
  _connect(onData) {
    this.#connected = true;
    this._data = onData;
    this.#done ??= call(async () => {
      try {
        for await (const chunk of this._handle) {
          if (this.#connected && chunk.stdout.length) await this._data?.(chunk.stdout);
        }
        const result = await this._handle.wait();
        this.info.exitCode = result.exit_code;
        if (result.end_reason !== "stopped") checked(result);
        return { exitCode: this.info.exitCode };
      } finally { this.info.active = false; }
    }, true);
    this.#done.catch(() => {});
  }
  async waitForConnection() { check(this.#connected, "Terminal is disconnected."); }
  _flush() {
    clearTimeout(this.#timer);
    const data = this.#input;
    this.#input = Buffer.alloc(0);
    if (data.length) this.#queue = this.#queue.then(() => call(() => this._handle.write(data), true));
    return this.#queue;
  }
  async sendInput(value) {
    check(this.isConnected, "Terminal is closed.");
    check(typeof value === "string" || value instanceof Uint8Array, "Invalid terminal input.");
    const data = Buffer.from(value);
    this.#input = Buffer.concat([this.#input, data]);
    if (data.length !== 1 || data[0] < 32 || this.#input.length >= 64) return this._flush();
    clearTimeout(this.#timer);
    this.#timer = setTimeout(() => this._flush().catch(() => {}), 10);
  }
  async resize(cols, rows) {
    const size = dimensions(cols, rows);
    await call(() => this._handle.resize(cols, rows));
    Object.assign(this.info, size);
  }
  async wait() { await this._flush(); return this.#done; }
  async disconnect() {
    await this._flush();
    this.#connected = false;
    this._data = undefined;
  }
  async kill() {
    clearTimeout(this.#timer);
    this.#input = Buffer.alloc(0);
    await call(() => this._handle.stop());
  }
}

export class Process {
  constructor(box) { this.box = box; }
  get _commands() { return this.box._box.commands; }
  get _sessions() { return lookup(this.box._client._sessions, this.box.id); }
  get _terminals() { return lookup(this.box._client._terminals, this.box.id); }
  async _start(argv, options, cwd, env) {
    if (env != null) {
      environment(env, true);
      if (Object.keys(env).length) {
        if (!await supports(this.box._client._api, "command_env")) fail("command environment variables without command_env");
        options.env = { ...env };
      }
    }
    if (cwd != null) {
      check(typeof cwd === "string" && cwd, "Invalid working directory.");
      argv = ["sh", "-c", 'CDPATH="" cd -- "$1" && shift && exec "$@"', "cwd",
        cwd.startsWith("/") ? cwd : "./" + cwd, ...argv];
    }
    check(argv.every(x => typeof x === "string" && !x.includes("\0")), "Invalid command arguments.");
    check(Buffer.byteLength(JSON.stringify(argv)) <= 30000, "Command exceeds 30,000 bytes. Upload a file instead.");
    return call(() => this._commands.start(argv, options), true);
  }
  async _run(argv, timeout, cwd, env) {
    const handle = await this._start(argv, { timeout, keepBackground: true }, cwd, env);
    const { stdout, stderr, exitCode } = await call(() => drain(handle), true);
    return { exitCode, result: stdout, stderr, artifacts: { stdout, get charts() { fail("chart metadata"); } } };
  }
  async executeCommand(command, cwd, env, timeout) {
    return this._run(["sh", "-c", loginShell, "shell", command], timeout, cwd, env);
  }
  async codeRun(code, params = {}, timeout) {
    fields(params, ["argv", "env"]);
    check(typeof code === "string" && Array.isArray(params.argv ?? []), "Invalid program or arguments.");
    const language = this.box.language;
    if (!language) fail("codeRun with unknown language. Use executeCommand with an explicit interpreter");
    const argv = language === "python" ? ["python3", "-c", code] :
      ["node", ...(language === "typescript" ? ["--input-type=commonjs-typescript"] : []), "-e", "\n" + code, "--", "code"];
    const result = await this._run([...argv, ...(params.argv ?? [])], timeout, undefined, params.env);
    if (result.exitCode === 127 && result.stderr.includes("not found")) fail(language + " runtime on this image");
    if (language === "typescript" && result.stderr.includes("--input-type must be")) fail("TypeScript on this runtime");
    return result;
  }
  async createSession(id) {
    check(typeof id === "string" && id.length > 0, "Supply a session ID.");
    if (this._sessions.has(id)) throw new GaaraConflictError("Session already exists.");
    this._sessions.set(id, { path: "/tmp/gaara-session-" + randomUUID(), jobs: new Map() });
  }
  _session(id) { return byId(this._sessions, id, "Unknown session in this client."); }
  _job(id, cmd) { return byId(this._session(id).jobs, cmd, "Unknown command in this session."); }
  async getSession(id) {
    const session = this._session(id);
    const jobs = [...session.jobs.values()];
    const pending = jobs.filter(j => j.info.exitCode == null);
    if (pending.length) {
      const rows = await call(() => this._commands.list());
      for (const job of pending) {
        if (!rows.some(r => r.command_id === job.info.id && r.state === "running")) {
          job.info.exitCode = (await call(() => job.handle.wait())).exit_code;
        }
      }
    }
    return { sessionId: id, commands: jobs.map(j => ({ ...j.info })) };
  }
  async listSessions() { return Promise.all([...this._sessions.keys()].map(id => this.getSession(id))); }
  async getSessionCommand(id, cmd) {
    await this.getSession(id);
    return { ...this._job(id, cmd).info };
  }
  async executeSessionCommand(id, req, timeout) {
    fields(req, ["command", "runAsync", "suppressInputEcho"]);
    check(typeof req.command === "string" && typeof (req.runAsync ?? false) === "boolean", "Invalid session command.");
    const session = this._session(id);
    if (session.busy) throw new GaaraConflictError("Another command is running.");
    session.busy = true;
    try {
      if ((await this.getSession(id)).commands.some(j => j.exitCode == null)) throw new GaaraConflictError("Another command is running.");
      const handle = await this._start(["bash", "--noprofile", "--norc", "-c", sessionShell, "session", session.path,
        session.jobs.size ? "next" : "first", req.command], { timeout, keepBackground: true, stdin: !!req.runAsync });
      const info = { id: handle.id, command: req.command };
      session.jobs.set(handle.id, { info, handle });
      if (req.runAsync) return { cmdId: handle.id };
      const logs = await call(() => drain(handle), true);
      info.exitCode = logs.exitCode;
      return { cmdId: handle.id, ...logs };
    } finally { session.busy = false; }
  }
  async getSessionCommandLogs(id, cmd, onStdout, onStderr) {
    const job = this._job(id, cmd);
    const handle = await call(() => this._commands.attach(cmd));
    const result = await call(() => onStdout || onStderr
      ? drain(handle, onStdout, onStderr) : availableLogs(handle), true);
    job.info.exitCode = result.exitCode;
    if (!onStdout && !onStderr) return result;
  }
  async sendSessionCommandInput(id, cmd, data) {
    const job = this._job(id, cmd);
    if (job.info.exitCode != null) throw new GaaraCommandAlreadyCompletedError("Command has already completed.");
    check(typeof data === "string", "Expected text for session input.");
    await call(() => job.handle.write(data.endsWith("\n") ? data : data + "\n"), true);
  }
  async deleteSession(id) {
    const session = this._session(id);
    if (session.busy) throw new GaaraConflictError("Session command is in progress.");
    for (const job of session.jobs.values()) {
      if (job.info.exitCode == null) {
        await call(() => job.handle.stop());
        job.info.exitCode = (await call(() => job.handle.wait())).exit_code;
      }
    }
    if (session.jobs.size) {
      const result = await this._run(["sh", "-c",
        'rm -f -- "$1/state" "$1/next" && { [ ! -d "$1" ] || rmdir -- "$1"; }', "cleanup", session.path], 30);
      if (result.exitCode) throw new GaaraSandboxError("Could not remove session state.");
    }
    this._sessions.delete(id);
  }
  async getEntrypointSession() { fail("entrypoint sessions"); }
  async getEntrypointLogs() { fail("entrypoint logs"); }
  _pty(id) { return byId(this._terminals, id, "Unknown terminal in this client."); }
  async createPty(options = {}) {
    fields(options, ["id", "cwd", "envs", "cols", "rows", "onData"]);
    const { id = randomUUID(), cwd, envs, cols = 80, rows = 24, onData } = options;
    check(typeof id === "string" && id, "Invalid terminal ID.");
    if (this._terminals.get(id)?.info.active) throw new GaaraConflictError("Terminal already exists.");
    const pty = dimensions(cols, rows);
    const handle = await this._start(["bash", "-i"], { pty }, cwd, envs);
    const term = new PtyHandle(handle, { id, cwd: cwd ?? "/workspace", ...pty, active: true, createdAt: new Date() }, onData);
    this._terminals.set(id, term);
    return term;
  }
  async connectPty(id, options = {}) {
    fields(options, ["onData"]);
    const term = this._pty(id);
    term._connect(options.onData);
    return term;
  }
  async getPtySessionInfo(id) { return { ...this._pty(id).info }; }
  async listPtySessions() { return [...this._terminals.values()].map(t => ({ ...t.info })); }
  async resizePtySession(id, cols, rows) {
    await this._pty(id).resize(cols, rows);
    return this.getPtySessionInfo(id);
  }
  async killPtySession(id) { await this._pty(id).kill(); }
}

const fileQuery = "\nimport fnmatch, json, os, stat, sys, tempfile\nfrom pathlib import Path\nop, pattern, value, *paths = sys.argv[1:]\nout = []\ndef fail(error):\n    raise error\nif op == \"replace\":\n    for path in paths:\n        try:\n            p = Path(path)\n            meta = p.lstat()\n            if not stat.S_ISREG(meta.st_mode):\n                raise OSError()\n            data = p.read_bytes()\n            result = data.replace(pattern.encode(), value.encode())\n            if result != data:\n                tmp = None\n                try:\n                    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False) as f:\n                        tmp = f.name\n                        f.write(result)\n                        f.flush()\n                        os.fchown(f.fileno(), meta.st_uid, meta.st_gid)\n                        os.fchmod(f.fileno(), stat.S_IMODE(meta.st_mode))\n                        os.fsync(f.fileno())\n                    os.replace(tmp, p)\n                    tmp = None\n                finally:\n                    if tmp is not None:\n                        os.unlink(tmp)\n            out.append(dict(file=path, success=True))\n        except OSError:\n            out.append(dict(file=path, success=False, error=\"Could not replace file contents\"))\nelse:\n    root = paths[0]\n    tree = os.walk(root, onerror=fail) if os.path.isdir(root) else [(os.path.dirname(root), [], [os.path.basename(root)])]\n    for folder, dirs, files in tree:\n        for name in sorted(dirs + files):\n            path = os.path.join(folder, name)\n            if op == \"search\":\n                if fnmatch.fnmatchcase(name, pattern):\n                    out.append(path)\n            elif stat.S_ISREG(os.lstat(path).st_mode):\n                with open(path, encoding=\"utf-8\", errors=\"replace\") as source:\n                    for number, line in enumerate(source, 1):\n                        if pattern in line:\n                            out.append(dict(file=path, line=number, content=line.rstrip(\"\\r\\n\")))\nprint(json.dumps(out))\n";
function fileMode(mode) {
  check(typeof mode === "string" && /^0?[0-7]{3}$/.test(mode), "Supply octal permissions such as 755.");
  return parseInt(mode, 8);
}
function fileInfo(row, path) {
  return { name: row.name, isDir: row.type === "dir", size: row.size, mode: row.mode, modTime: row.modified,
    permissions: row.mode.toString(8).padStart(3, "0"), owner: row.owner, group: row.group, path };
}
function transfer(options) {
  if (typeof options === "number") options = { timeout: options };
  fields(options, ["timeout", "signal", "onProgress"]);
  const end = deadline(options.timeout ?? 1800);
  function verify() {
    if (options.signal?.aborted) throw new GaaraSandboxError("File transfer cancelled.");
    remaining(end);
  }
  verify();
  return { verify, ...options };
}
async function fileCall(fn) {
  try { return await fn(); }
  catch (e) {
    if (e.code === "not_found" && e.message === "A file or folder is missing.") {
      throw new GaaraFileNotFoundError(e.message, 404, "file_not_found");
    }
    throw translated(e);
  }
}
function commandLimit(seconds, fallback) {
  deadline(seconds);
  return seconds == null ? fallback : Math.ceil(seconds) || undefined;
}
export class FileSystem {
  constructor(box) { this.box = box; }
  get files() { return this.box._box.files; }
  async uploadFile(source, remotePath, timeout = 1800) {
    deadline(timeout);
    await fileCall(() => this.files.upload(source, remotePath, { overwrite: true }));
  }
  async downloadFile(path, localPath, timeout = 1800) {
    if (typeof localPath === "number") { timeout = localPath; localPath = undefined; }
    deadline(timeout);
    if (localPath == null) return Buffer.from(await fileCall(() => this.files.readBytes(path)));
    await fileCall(() => this.files.download(path, localPath, { overwrite: true }));
  }
  async downloadFiles(files, timeout = 1800) {
    const end = deadline(timeout), results = [];
    check(Array.isArray(files), "Supply an array of files.");
    for (const { source, destination } of files) {
      const left = remaining(end);
      try {
        const data = await this.downloadFile(source, destination, left);
        results.push({ source, result: data ?? destination });
      } catch (e) { results.push({ source, error: e.message, errorDetails: { code: e.code } }); }
    }
    return results;
  }
  async uploadFiles(files, timeout = 1800) {
    check(Array.isArray(files), "Supply an array of files.");
    const end = deadline(timeout);
    for (const file of files) await this.uploadFile(file.source, file.destination, remaining(end));
  }
  async uploadFileStream(source, path, options = {}) {
    const { verify, signal, onProgress } = transfer(options);
    async function* parts() {
      let bytesSent = 0;
      const input = typeof source === "string" ? createReadStream(source, { signal }) :
        source instanceof Uint8Array ? [source] : source;
      for await (const chunk of input) {
        verify();
        bytesSent += Buffer.byteLength(chunk);
        onProgress?.({ bytesSent });
        verify();
        yield chunk;
      }
      verify();
    }
    await fileCall(() => this.files.upload(parts(), path, { overwrite: true }));
  }
  async downloadFileStream(path, options = {}) {
    const { verify, signal, onProgress } = transfer(options);
    const dir = await call(() => mkdtemp(join(tmpdir(), "gaara-cpu-")));
    const local = join(dir, "download");
    try {
      await fileCall(() => this.files.download(path, local, { overwrite: false }));
      verify();
      const totalBytes = (await stat(local)).size;
      async function* chunks() {
        let bytesReceived = 0;
        for await (const chunk of createReadStream(local, { signal })) {
          verify();
          bytesReceived += chunk.length;
          onProgress?.({ bytesReceived, totalBytes });
          yield chunk;
        }
      }
      const stream = Readable.from(chunks(), { objectMode: false, signal });
      stream.once("close", () => rm(dir, { recursive: true, force: true }).catch(() =>
        process.emitWarning("Could not remove temporary download.")));
      return stream;
    } catch (e) {
      await rm(dir, { recursive: true, force: true });
      throw translated(e);
    }
  }
  async createFolder(path, mode) {
    const bits = fileMode(mode);
    await fileCall(() => this.files.mkdir(path, { parents: true }));
    await fileCall(() => this.files.chmod(path, bits));
  }
  async deleteFile(path, recursive = false) { await fileCall(() => this.files.remove(path, { recursive })); }
  async moveFiles(source, destination) { await fileCall(() => this.files.move(source, destination, { overwrite: true })); }
  async setFilePermissions(path, params) {
    fields(params, ["mode", "owner", "group"]);
    const { owner, group, mode } = params;
    const bits = mode == null ? null : fileMode(mode);
    if (owner != null || group != null) {
      for (const v of [owner, group]) if (v != null) check(typeof v === "string" && /^[\w.-]+$/.test(v), "Invalid owner or group.");
      const who = (owner ?? "") + (group ? ":" + group : "");
      const result = await call(() => this.box._box.commands.run(["chown", "-h", "--", who, path], { root: true }));
      if (result.exit_code) throw new GaaraFileAccessDeniedError("Could not change file ownership as root.");
    }
    if (bits != null) await fileCall(() => this.files.chmod(path, bits, { root: owner != null }));
  }
  async getFileDetails(path) {
    return fileInfo(await fileCall(() => this.files.stat(path)), posix.resolve("/workspace", path));
  }
  async listFiles(path, options = {}) {
    fields(options, ["depth"]);
    const depth = options.depth ?? 1;
    check(Number.isInteger(depth) && depth >= 1, "depth must be at least 1.");
    const pending = [[posix.resolve("/workspace", path), depth]], results = [];
    for (const [dir, count] of pending) {
      for (const item of await fileCall(() => this.files.list(dir))) {
        const info = fileInfo(item, posix.join(dir, item.name));
        results.push(info);
        if (info.isDir && count > 1) pending.push([info.path, count - 1]);
      }
    }
    return results;
  }
  async _query(op, files, pattern, value, timeout) {
    check(Array.isArray(files) && typeof pattern === "string" && pattern, "Expected paths and a nonempty pattern.");
    const result = await this.box.process._run(["python3", "-ISB", "-c", fileQuery, op, pattern, value, ...files],
      commandLimit(timeout, 300));
    if (result.exitCode) throw new GaaraFileReadFailedError("Could not " + op + " the specified files.");
    return call(() => JSON.parse(result.result));
  }
  async searchFiles(path, pattern, timeout) { return { files: await this._query("search", [path], pattern, "", timeout) }; }
  async findFiles(path, pattern, timeout) { return this._query("find", [path], pattern, "", timeout); }
  async replaceInFiles(files, pattern, newValue, timeout) { return this._query("replace", files, pattern, newValue, timeout); }
}

function gitName(name) {
  check(typeof name === "string" && name && !/^[-]|[\n\r\0]/.test(name), "Invalid git argument.");
  return name;
}
function gitUrl(url) {
  gitName(url);
  check(!/^[^:/]+:\/\/[^/]*@|[?#]/.test(url), "Pass username and password instead of putting them in the URL.");
  const host = url.split("/")[2];
  if (!/^https:\/\/[^/?#@%]+(?:\/.*)?$/.test(url) || /[\s\\\x00-\x1f\x7f]/.test(url) ||
      host.endsWith(":") || !URL.canParse(url) || new URL(url).port === "0")
    fail("git URLs other than plain HTTPS without credentials");
  return url;
}
// Git appends get, store or erase. Only get can return credentials.
const gitHelper = 'credential.helper=!f() { [ "$1" = get ] || return 0; p= h=; ' +
  'while IFS= read -r line && [ -n "$line" ]; do ' +
  'case "$line" in protocol=*) p=${line#protocol=} ;; host=*) h=${line#host=} ;; esac; done; ' +
  'if [ "$p" = https ] && [ "$h" = "$CPU_GIT_HOST" ]; then ' +
  "printf 'username=%s\\npassword=%s\\n' \"$CPU_GIT_USER\" \"$CPU_GIT_PASSWORD\"; fi; }; f";
scripts.add(loginShell).add(gitHelper);

function diagnostic(text, env) {
  if (env) {
    const password = env.CPU_GIT_PASSWORD;
    const basic = Buffer.from(env.CPU_GIT_USER + ":" + password).toString("base64");
    const encoded = encodeURIComponent(password);
    const strict = encoded.replace(/[!'()*]/g, c => "%" + c.charCodeAt(0).toString(16).toUpperCase());
    text = text.replaceAll(basic, "[redacted]");
    for (const value of [strict, encoded, strict.replaceAll("%2F", "/")]) {
      const lower = value.replace(/%[A-F0-9]{2}/g, m => m.toLowerCase());
      text = text.replaceAll(value, "[redacted]").replaceAll(lower, "[redacted]");
    }
    text = text.replaceAll(password, "[redacted]");
  }
  return text.replace(/([a-z][a-z0-9+.-]*:\/\/)[^/\s]*@/ig, "$1")
    .replace(/(https?:\/\/[^\s?#]+)[?#]\S+/ig, "$1")
    .replace(/(authorization:|password:|token:)[^\n]*/ig, "[redacted]")
    .replace(/[\x00-\x09\x0b-\x1f\x7f]/g, "").trim().slice(-1000);
}
export class Git {
  constructor(box) { this.box = box; }
  async _run(path, args, timeout, absent, auth, url) {
    let env;
    if (auth) {
      env = { ...auth, CPU_GIT_HOST: gitUrl(url).split("/")[2], GIT_TRACE_REDACT: "1" };
      args = ["-c", "credential.helper=", "-c", gitHelper, ...args];
    }
    const result = await this.box.process._run(["env", "GIT_TERMINAL_PROMPT=0", "git", ...args],
      commandLimit(timeout, 1800), path, env);
    if (result.exitCode) {
      if (result.exitCode === absent) return;
      throw new GaaraSandboxError("Git command failed with exit code " + result.exitCode + ". " +
        diagnostic(result.stderr || result.result, env));
    }
    return result.result.replace(/\n+$/, "");
  }
  _network() {
    if (this.box._box.internet !== true) throw new GaaraSandboxError("This sandbox has no internet access.");
  }
  async _credentials(username, password) {
    this._network();
    if (username == null && password == null) return;
    username ??= "git";
    check([username, password].every(v => typeof v === "string" && v && !/[\0\r\n]/.test(v) &&
      Buffer.from(v).toString() === v), "Supply a password or token and an optional single-line username.");
    if (!await supports(this.box._client._api, "command_env")) fail("git credentials without command_env");
    return { CPU_GIT_USER: username, CPU_GIT_PASSWORD: password };
  }
  async clone(url, path, branch, commitId, username, password, insecureSkipTls, depth, timeout) {
    const auth = await this._credentials(username, password);
    if (insecureSkipTls) fail("insecureSkipTls");
    const args = ["clone"];
    if (branch != null) args.push("--branch", gitName(branch));
    if (depth != null) {
      check(Number.isInteger(depth) && depth >= 1, "Use a positive clone depth.");
      args.push("--depth", String(depth));
    }
    if (commitId != null) gitName(commitId);
    await this._run(undefined, [...args, "--", gitUrl(url), path], timeout, undefined, auth, url);
    if (commitId != null) await this.checkoutBranch(path, commitId, timeout);
  }
  async _sync(action, path, username, password, branch, remote, upstream, timeout) {
    const auth = await this._credentials(username, password);
    const args = [action];
    if (upstream) args.push("--set-upstream");
    let url;
    if (remote != null || branch != null || upstream || auth) {
      const name = gitName(remote ?? "origin");
      check(/^[\w.-]+$/.test(name), "Expected a remote name.");
      if (auth) {
        const flags = action === "push" ? ["--push", "--all"] : [];
        url = await this._run(path, ["remote", "get-url", ...flags, name], timeout);
      }
      args.push(name);
    }
    if (branch != null || upstream) args.push(gitName(branch ?? "HEAD"));
    await this._run(path, args, timeout, undefined, auth, url);
  }
  async push(path, username, password, branch, remote, setUpstream, timeout) {
    await this._sync("push", path, username, password, branch, remote, setUpstream, timeout);
  }
  async pull(path, username, password, branch, remote, timeout) {
    await this._sync("pull", path, username, password, branch, remote, false, timeout);
  }
  async init(path, bare = false, initialBranch, timeout) {
    const args = ["init"];
    if (bare) args.push("--bare");
    if (initialBranch != null) args.push("--initial-branch", gitName(initialBranch));
    await this._run(undefined, [...args, "--", path], timeout);
  }
  async add(path, files, timeout) {
    check(Array.isArray(files) && files.length, "Specify files to add.");
    await this._run(path, ["add", "--", ...files], timeout);
  }
  async commit(path, message, author, email, allowEmpty, timeout) {
    const args = ["-c", "user.name=" + author, "-c", "user.email=" + email, "commit", "-m", message];
    if (allowEmpty) args.push("--allow-empty");
    await this._run(path, args, timeout);
    return { sha: await this._run(path, ["rev-parse", "HEAD"], timeout) };
  }
  async branches(path, timeout) {
    return { branches: (await this._run(path, ["branch", "--format=%(refname:short)"], timeout)).split("\n").filter(Boolean) };
  }
  async createBranch(path, name, timeout) { await this._run(path, ["branch", gitName(name)], timeout); }
  async checkoutBranch(path, branch, timeout) { await this._run(path, ["checkout", gitName(branch), "--"], timeout); }
  async deleteBranch(path, name, timeout) { await this._run(path, ["branch", "-d", gitName(name)], timeout); }
  async status(path, timeout) {
    const [header, ...rows] = (await this._run(path, ["status", "--porcelain=v1", "-bz"], timeout)).split("\0");
    check(header.startsWith("## "), "Invalid git status.");
    const [branch, upstream = ""] = header.slice(3).split("...");
    const fileStatus = [];
    for (let i = 0; i < rows.length && rows[i]; i++) {
      const row = rows[i];
      const extra = /[RC]/.test(row.slice(0, 2)) ? rows[++i] : "";
      fileStatus.push({ name: row.slice(3), staging: row[0], worktree: row[1], extra });
    }
    return { currentBranch: branch.replace(/^(No commits yet on |Initial commit on )/, ""), fileStatus,
      ahead: Number(upstream.match(/ahead (\d+)/)?.[1] ?? 0), behind: Number(upstream.match(/behind (\d+)/)?.[1] ?? 0),
      branchPublished: !!upstream && !upstream.includes("[gone]") };
  }
  async reset(path, mode, target, files, timeout) {
    check(["soft", "hard", "mixed", "merge", "keep"].includes(mode ?? "mixed"), "Invalid reset mode.");
    if (files != null) check(Array.isArray(files) && files.length && (!mode || mode === "mixed"), "Invalid reset paths.");
    await this._run(path, ["reset", ...(mode && !files ? ["--" + mode] : []),
      gitName(target ?? "HEAD"), "--", ...(files ?? [])], timeout);
  }
  async restore(path, files, staged, worktree, source, timeout) {
    check(Array.isArray(files) && files.length && (worktree !== false || staged), "Invalid restore paths or destination.");
    const args = ["restore"];
    if (staged) args.push("--staged");
    if (worktree) args.push("--worktree");
    if (source != null) args.push("--source", gitName(source));
    await this._run(path, [...args, "--", ...files], timeout);
  }
  async remoteAdd(path, name, url, fetch, overwrite, timeout) {
    if (fetch) this._network();
    gitUrl(url);
    gitName(name);
    const action = overwrite && await this.remoteGet(path, name, timeout) ? "set-url" : "add";
    await this._run(path, ["remote", action, name, url], timeout);
    if (fetch) await this._run(path, ["fetch", name], timeout);
  }
  async remoteGet(path, name, timeout) {
    const url = await this._run(path, ["remote", "get-url", gitName(name)], timeout, 2);
    return url && gitUrl(url);
  }
  async remotes(path, timeout) {
    const remotes = [];
    for (const name of (await this._run(path, ["remote"], timeout)).split("\n").filter(Boolean))
      remotes.push({ name, url: await this.remoteGet(path, name, timeout) });
    return { remotes };
  }
  async _config(key, value, scope, path, timeout) {
    check(["global", "local", "system"].includes(scope) && (scope !== "local" || path), "Invalid config scope or path.");
    if (!["user.name", "user.email", "init.defaultBranch", "core.autocrlf"].includes(key)) fail("this git config key");
    if (value === undefined) return this._run(path, ["config", "--" + scope, "--get", key], timeout, 1);
    await this._run(path, ["config", "--" + scope, key, value], timeout);
  }
  async setConfig(key, value, scope = "global", path, timeout) {
    check(typeof value === "string", "Invalid git config value.");
    await this._config(key, value, scope, path, timeout);
  }
  async getConfig(key, scope = "global", path, timeout) { return this._config(key, undefined, scope, path, timeout); }
  async configureUser(name, email, scope, path, timeout) {
    await this.setConfig("user.name", name, scope, path, timeout);
    await this.setConfig("user.email", email, scope, path, timeout);
  }
  async dangerouslyAuthenticate() { fail("storing git credentials"); }
}

const stoppedMessage = "The desktop stays available at no extra charge. Normal sandbox rates still apply.";
class ComputerUse {
  constructor(box) {
    const service = () => box._box.desktop;
    async function picture(format = "png") {
      const img = await call(() => service().screenshot({ format, max_width: 4096, max_height: 4096 }));
      if (img.width !== img.screen_width || img.height !== img.screen_height) fail("desktop coordinates on a scaled screen");
      return img;
    }
    async function pointer(action, args, modifiers) {
      if (modifiers?.length) fail("mouse modifiers");
      const img = await picture();
      await call(() => service()[action](img, ...args));
    }
    this.start = async () => {
      await picture();
      box._client._desktops.add(box.id);
      return { message: "Desktop is ready" };
    };
    this.stop = async () => { process.emitWarning(stoppedMessage); return { message: stoppedMessage }; };
    this.getStatus = async () => {
      if (!box._client._desktops.has(box.id)) fail("checking desktop status before start() in this client");
      await picture();
      return { status: "active" };
    };
    this.recording = unavailable("computerUse.recording");
    this.accessibility = unavailable("computerUse.accessibility");
    this.mouse = {
      async move(x, y) { await pointer("move", [x, y]); return { x, y }; },
      async click(x, y, button = "left", double = false, clicks, modifiers) {
        if (clicks != null && ![1, 2].includes(clicks)) fail("this mouse click count");
        if (clicks != null) double = clicks === 2;
        await pointer(double ? "double_click" : "click", [x, y, button], modifiers);
        return { x, y, button, double, success: true };
      },
      async drag(startX, startY, endX, endY, button = "left", modifiers) {
        if (button !== "left") fail("alternate drag buttons");
        await pointer("drag", [[startX, startY], [endX, endY]], modifiers);
        return { startX, startY, endX, endY, success: true };
      },
      async scroll(x, y, direction, amount = 1, modifiers) {
        check(Number.isInteger(amount) && amount > 0 && ["left", "right", "up", "down"].includes(direction), "Invalid scroll.");
        const delta = { up: [0, -amount], down: [0, amount], left: [-amount, 0], right: [amount, 0] }[direction];
        await pointer("scroll", [x, y, ...delta], modifiers);
        return true;
      },
    };
    this.keyboard = {
      async type(text, delay = 0) {
        check(typeof text === "string" && Number.isInteger(delay) && delay >= 0, "Invalid text or delay.");
        if (!delay) { await call(() => service().type(text), true); return; }
        let first = true;
        // The desktop turns CR LF into one Enter only when both arrive together.
        for (const step of text.match(/\r\n|./gsu) ?? []) {
          if (!first) await sleep(delay);
          await call(() => service().type(step), true);
          first = false;
        }
      },
      async press(key, modifiers = []) { await call(() => service().key([...modifiers, key].join("+")), true); },
      async hotkey(keys) { await call(() => service().key(keys), true); },
    };
    this.screenshot = {
      async takeFullScreen(showCursor = false) { return this.takeCompressed({ showCursor }); },
      async takeCompressed(options = {}) {
        fields(options, ["format"], { showCursor: false, scale: 1 });
        const img = await picture(options.format);
        const screenshot = Buffer.from(img.data).toString("base64");
        return { width: img.width, height: img.height, format: img.format, screenshot, data: screenshot };
      },
    };
    this.display = {
      async getWindows() {
        const { windows } = await call(() => service().windows());
        return { count: windows.length, windows: windows.map(title => ({ title, get id() { fail("window IDs"); } })) };
      },
      async getInfo() {
        const { width, height } = await picture();
        const primaryDisplay = { width, height, x: 0, y: 0 };
        return { primaryDisplay, displays: [primaryDisplay], displayCount: 1 };
      },
    };
    for (const [target, methods] of [[this, ["getProcessStatus", "getProcessLogs", "getProcessErrors", "restartProcess"]],
      [this.mouse, ["down", "up", "getPosition"]], [this.keyboard, ["up", "down"]],
      [this.screenshot, ["takeRegion", "takeCompressedRegion"]]]) {
      for (const name of methods) target[name] = async () => fail("computerUse." + name);
    }
  }
}
