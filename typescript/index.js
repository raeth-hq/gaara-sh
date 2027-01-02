export { formatPrice } from "./price.js";
import { Commands, validID } from "./commands.js";
import { FileOperations } from "./files.js";
import * as copies from "./snapshots.js";
export { Snapshot } from "./snapshots.js";
import { Desktop } from "./desktop.js";
import * as pause from "./mode.js";
import * as creation from "./create-options.js";
import { randomUUID } from "node:crypto";
import { channel } from "node:diagnostics_channel";
import { inspect } from "node:util";
import { setTimeout as sleep } from "node:timers/promises";

const maxFile = 8 * 1024 ** 2;
// Gaara-Knows says what this version understands, so the service can answer in the same words.
const client = { "Gaara-Client": "typescript", "Gaara-Knows": "two-modes" };
const reasons = new Map([
  ["sandbox_queued", "This new sandbox is still in line. Use delete() to leave the line."],
  ["environment_not_found", "This environment doesn't exist in the workspace of your API key."],
  ["key_no_right", "This API key can't do that. Create one with more permissions in the dashboard."],
  ["sandbox_stopped", "This sandbox is stopped."],
  ["cannot_pause", "This sandbox cannot be paused."],
  ["state_change_limit", "Too many changes to this sandbox. Wait a moment and try again."],
  ["command_record_limit", "This sandbox has reached 100,000 commands. Create a new sandbox to run more."],
  ["network_blocked", "Internet access isn't turned on for this account."],
  ["permission_denied", "The sandbox account does not have permission to access this file."],
  ["not_ready", "The sandbox is not ready yet. Try again in a few seconds."],
  ["output_lost", "The command ran, but its output couldn't be delivered. It may be too large or not plain text. " +
    "Write it to a file and download the file."],
  ["outcome_unknown", "The command may have run, but its result is unknown. Check the sandbox before you run it again."],
]);
// A sandbox that stopped by itself keeps its files and can go on.
const stopped = {
  sandbox_stopped: "This sandbox is stopped. Its files are kept. Start it again with start().",
  outcome_unknown: "The sandbox stopped while the command ran. Start it again, then check before you run the command again.",
};
const noOutputYet = "The command ran or may still be running, but its output isn't available yet.";
// The service says what an account can do without credit. These words are for an answer without its sentence.
const credit = [
  ["low_credit", "You don't have enough credit to start this sandbox."],
  ["vm_paused_no_credit", "The command stopped because your sandbox ran out of credit. Choose a plan and run a new command."],
];
const fallback = new Map([
  ...credit,
  ["plan_required", "You need a plan to start a sandbox."],
  ["start_limit", "The account has reached its start limit."],
  ["name_taken", "A sandbox with this name already exists. Choose another name."],
  ["capacity", "All machines are busy right now. Try again in a minute."],
  ["spending_limit", "You've reached your spending limit. Change it in the dashboard."],
  ["sandbox_ended", "This sandbox has reached its end. It can't be started again."],
]);
const known = new Set([
  ...fallback.keys(),
  "name_in_use", "snapshot_limit", "snapshot_no_space", "snapshot_not_ready", "invalid_state",
  "queue_timeout", "queue_abandoned",
  "not_logged_in", "traffic_limit", "no_credit", "not_open", "payments_closed", "account_suspended", "not_found",
  "file_not_found", "running_limit", "stored_limit", "server_busy", "creates_paused", "sandbox_busy",
  "sandbox_failed", ...reasons.keys(), "too_many_requests", "rate_limited", "network_unverified", "key_limit", "size_restricted", "too_large",
  "desktop_starting", "desktop_busy", "picture_too_large", "not_supported", "command_not_found",
  "invalid_request", "output_expired", "server_unreachable", "server_error", "small_available", "is_directory", "not_directory",
]);
const transient = new Set(["start_limit", "sandbox_busy", "not_ready", "too_many_requests", "rate_limited", "network_unverified"]);

export class GaaraError extends Error {
  constructor(code, message, retry_after = null, limit = null, retry_after_ms = null) {
    super(message);
    this.name = "GaaraError";
    this.code = code;
    this.retry_after = retry_after;
    this.limit = limit;
    this.retry_after_ms = retry_after_ms;
    this.reason = null;
    this.window = null;
    this.sandbox_id = null;
    // Set when the error is about a command that ran, may have run or may still be running.
    this.command_id = null;
  }
}

const invalid = message => new GaaraError("invalid_request", message);
const serverError = () => new GaaraError("server_error", "Gaara returned an unexpected response.");
const tooLarge = () => new GaaraError("too_large", "Files must be at most 8 MiB.");
const lostCreate = "The sandbox may have been created. Check with client.list() before trying again.";
const timedOut = () => new GaaraError("timeout", "The Gaara request timed out.");
const hasId = box => typeof box?.id === "string" && box.id && !/^[.]{1,2}$/.test(box.id);
const route = id => "/" + encodeURIComponent(id);

function workspacePath(path) {
  if (typeof path === "string") {
    path = path.replace(/\/{2,}/g, "/");
    if (path === "/workspace" || path === "/workspace/") path = ".";
    else if (path.startsWith("/workspace/")) path = path.slice("/workspace/".length);
  }
  if (typeof path !== "string" || !path || path.includes("\0") || path.split("/").includes("..") ||
      path.startsWith("/") || !path.isWellFormed()) throw invalid("Use a path in /workspace, such as notes.txt or /workspace/notes.txt.");
  return encodeURIComponent(path);
}

// Not every server keeps command IDs. This probe is public.
async function supportsReplay(base, deadline) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), Math.min(900, deadline - performance.now()));
  try {
    const res = await fetch(new URL("/api/config", base), { headers: client, redirect: "error", signal: controller.signal });
    return res.ok && (await readBody(res, false, controller.signal, undefined, 65536)).engine === true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
}

// A refused command or variable must not come back in a message. Our own field names and scripts don't count.
function repeats(text, body = {}) {
  const given = JSON.stringify(Object.values(body).flat().filter(value => !creation.scripts.has(value)));
  return [/\s+/, /[^\p{L}\p{N}_]+/u].flatMap(gap => String(text).split(gap))
    .map(word => word.replace(/^[^\p{L}\p{N}_]+|[^\p{L}\p{N}_]+$/gu, ""))
    .some(word => word.length > 3 && given.includes(JSON.stringify(word).slice(1, -1)));
}

const startLimit = data => data?.code === "start_limit" || data?.code === "too_many_requests" && data.reason === "start_limit";

function responseError(data, header, key, own) {
  const code = data?.code;
  let detail = data?.error;
  const command = validID(data?.command_id) && !data.command_id.includes(key) ? data.command_id : null;
  let told = false;
  const limited = startLimit(data);
  const words = fallback.get(limited ? "start_limit" : code);
  if (!known.has(code) || words || own) {
    const text = typeof detail === "string" ? detail.trim() : "";
    const safe = key && text && text.length < 400 && !text.includes(key) &&
      !/\bHTTP\b|^\d{3}\b|[{}\p{C}\p{Zl}\p{Zp}]|\b\w+_\w+\b/iu.test(text);
    if (own) {
      told = !!safe;
      detail = safe ? text : words;
    }
    else if (words) detail = safe ? text : words;
    else if (safe && typeof code === "string" && /^[a-z][a-z0-9_]{1,39}$/.test(code) && !code.includes(key)) detail = text;
    else {
      const error = Object.assign(serverError(), { command_id: command });
      if (code !== undefined) error.retryable = false;
      return error;
    }
  }
  const retry = Number(header ?? data.retry_after ?? NaN);
  const message = command && code === "not_ready" ? noOutputYet : (data.stop_reason && stopped[code]) ?? reasons.get(code) ??
    (typeof detail === "string" && detail && !detail.includes(key) ? detail : "Gaara could not complete the request.");
  const error = new GaaraError(data.code, message, Number.isFinite(retry) && retry >= 0 ? retry : null,
    Number.isSafeInteger(data.limit) ? data.limit : null,
    Number.isSafeInteger(data.retry_after_ms) && data.retry_after_ms >= 0 ? data.retry_after_ms : null);
  error.command_id = command;
  if (limited) {
    error.reason = "start_limit";
    if (["minute", "hour", "day"].includes(data.window)) error.window = data.window;
  }
  if (told) Object.defineProperty(error, creation.told, { value: true });
  // A new refusal can share a name with a local failure such as timeout.
  if (!known.has(code)) error.retryable = false;
  if (data.code === "snapshot_limit") {
    if (typeof data.limit === "string" && !data.limit.includes(key)) error.limit = data.limit;
    if (Number.isSafeInteger(data.max) && data.max >= 0) error.max = data.max;
  }
  if (data.code === "low_credit") {
    error.needed_micros = Number.isSafeInteger(data.needed_micros) ? data.needed_micros : null;
    error.credit_micros = Number.isSafeInteger(data.credit_micros) ? data.credit_micros : null;
  }
  return error;
}

async function readBody(response, binary, signal, timer, maxBytes) {
  const header = response.headers.get("content-length");
  const length = header === null ? null : Number(header);
  if (length > maxBytes) throw binary ? tooLarge() : serverError();
  if (!response.body) throw serverError();
  const reader = response.body.getReader();
  const abort = () => reader.cancel().catch(() => {});
  signal.addEventListener("abort", abort, { once: true });
  try {
    let bytes = new Uint8Array(length ?? 4096);
    let used = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (signal.aborted) throw timedOut();
      if (done) break;
      if (binary && value.length) timer.refresh();
      const end = used + value.length;
      if (end > maxBytes) throw binary ? tooLarge() : serverError();
      if (end > bytes.length) {
        const larger = new Uint8Array(Math.min(maxBytes, Math.max(end, 2 * bytes.length)));
        larger.set(bytes);
        bytes = larger;
      }
      bytes.set(value, used);
      used = end;
    }
    if (length !== null && used !== length) throw serverError();
    const body = bytes.subarray(0, used);
    if (binary) return body;
    let data;
    try { data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body)); }
    catch { throw serverError(); }
    if (!data || typeof data !== "object" || Array.isArray(data)) throw serverError();
    return data;
  } finally {
    signal.removeEventListener("abort", abort);
    reader.releaseLock();
  }
}

// A fetch call can fail during DNS, TCP or TLS, before sending any HTTP.
// Match Undici's body-sent event to this attempt even with concurrent creates.
const bodySent = channel("undici:request:bodySent");
function watchCreate(id) {
  let sent = false;
  const onSent = ({ request }) => {
    if (request.headers?.includes?.(id)) sent = true;
  };
  bodySent.subscribe(onSent);
  return {
    get sent() { return sent; },
    close() { bodySent.unsubscribe(onSent); },
  };
}

class Transport {
  #key;
  #base;
  #parallel;
  #environment;
  #environmentUntil = 0;
  constructor(apiKey, url, environment) {
    if (apiKey !== undefined && (typeof apiKey !== "string" || !/^[!-~]*$/.test(apiKey))) throw invalid("Invalid API key.");
    this.#key = apiKey;
    if (environment !== undefined && (typeof environment !== "string" || !/^[a-z0-9][a-z0-9-]{0,39}$/i.test(environment))) {
      throw invalid("Invalid environment name. Use letters, numbers and dashes.");
    }
    this.#environment = environment;
    let parsed;
    try { parsed = new URL(url); } catch { throw invalid("Invalid Gaara URL."); }
    if (!["https:", "http:"].includes(parsed.protocol) || parsed.username || parsed.password || /[?#]/.test(url)) {
      throw invalid("Invalid Gaara URL.");
    }
    this.#base = parsed.href.replace(/\/+$/, "") + "/v1/sandboxes";
  }

  async config(deadline) {
    return this.request("GET", "/api/config", { config: true, deadline, maxJson: 65536 });
  }

  // Ask once whether the server takes several file requests for one sandbox at a time.
  parallelFiles() {
    return this.#parallel ??= this.request("GET", "/api/config", { config: "create", deadline: performance.now() + 2000 })
      .then(config => creation.feature(config, "parallel_files")).catch(() => false);
  }

  // Never send an environment to a server that would ignore it and use the default one.
  async #chooseEnvironment(deadline, signal, create) {
    if (performance.now() >= this.#environmentUntil) {
      try {
        await this.request("GET", "/api/config", { config: "create", deadline: Math.min(deadline, performance.now() + 10000), signal });
        if (performance.now() >= this.#environmentUntil) {
          throw new GaaraError("not_supported", "Environments aren't available for this account yet. " +
            "Leave out environment and unset GAARA_ENVIRONMENT to go on without one.");
        }
      } catch (error) {
        // It was never sent, so nothing can have been created.
        if (create && error instanceof GaaraError) error.retryable = false;
        throw error;
      }
    }
    return { "Gaara-Environment": this.#environment };
  }

  async request(method, path, { body, binary = false, createKey, create = !!createKey,
    signal, slow, share, replay = true, command = false, maxJson = maxFile, config = false, snapshots = false,
    sensitive = false, deadline = performance.now() + (config ? creation.reading : creation.waking) } = {}) {
    const authenticate = !config || config === "create";
    if (authenticate && !this.#key) throw new GaaraError("not_logged_in", "Supply an API key or set GAARA_API_KEY.");
    const headers = { ...client, "Accept-Encoding": "identity" };
    if (authenticate) headers.Authorization = "Bearer " + this.#key;
    if (this.#environment && !config) Object.assign(headers, await this.#chooseEnvironment(deadline, signal, create));
    const base = snapshots ? this.#base.replace(/sandboxes$/, "snapshots") : this.#base;
    const endpoint = config ? new URL("/api/config", base) : base + path;
    if (create) headers["Idempotency-Key"] = createKey ?? randomUUID();
    if (body !== undefined) headers["Content-Type"] = binary ? "application/octet-stream" : "application/json";
    const payload = binary ? body : JSON.stringify(body);
    // Resume live calls in Commands with the original job ID and offsets.
    const liveCommand = command && !path.endsWith("/exec");
    // These features guarantee create replay with the original key.
    // Callers supplying a key own their retry loop.
    const making = create && (!path || path.endsWith("/fork"));
    const guardedCreate = create && !createKey && (creation.timed(body) || !!body.env || !!body.labels);
    let retries = 0, safe = method === "GET" || guardedCreate;
    sensitive ||= !!(path.endsWith("/env") || body?.env);
    for (;;) {
      signal?.throwIfAborted();
      const remaining = deadline - performance.now();
      if (remaining <= 0) throw timedOut();
      const controller = new AbortController();
      const abort = () => controller.abort();
      signal?.addEventListener("abort", abort, { once: true });
      // Keep retry readiness separate from transfer time. Fetch does not
      // expose upload progress, so allow one extra second per 32 KiB.
      const started = performance.now();
      // Pieces of one copy share a slow connection.
      const rate = share ? 24000 / share : 32768;
      const budget = binary ? creation.waking + Math.ceil((body?.byteLength ?? 0) / rate) * 1000 :
        createKey ? Math.min(remaining, 20000) : remaining;
      const timer = setTimeout(() => controller.abort(), Math.ceil(budget));
      let error, busy = false, refused = false;
      const attempt = create && watchCreate(headers["Idempotency-Key"]);
      try {
        const res = await fetch(endpoint, {
          method, headers, body: payload, redirect: "manual", signal: controller.signal,
        });
        const download = res.ok && binary && method === "GET";
        if (download && (res.status !== 200 || res.headers.has("content-range") ||
          res.headers.get("content-type")?.split(";")[0] !== "application/octet-stream")) throw serverError();
        const limit = config ? 65536 : command ? 24 * 1024 ** 2 : maxJson;
        const gateway = liveCommand && res.status >= 500;
        const data = await readBody(res, download, controller.signal, timer, limit).catch(cause => {
          if (gateway) throw Object.assign(serverError(), { retryable: true });
          throw cause;
        });
        if (res.ok) {
          if (this.#environment && config === "create") {
            this.#environmentUntil = creation.feature(data, "workspaces") ? performance.now() + 60000 : 0;
          }
          if (!download) {
            delete data.env;
            if (Array.isArray(data.sandboxes)) for (const box of data.sandboxes) delete box?.env;
          }
          return data;
        }
        if (gateway && (!data.code || data.code === "invalid_request")) {
          throw Object.assign(serverError(), { retryable: true });
        }
        if (method === "POST" && path.endsWith("/save") && data?.code === "sandbox_busy") {
          data.error = "Pause the sandbox with box.pause() before calling box.save().";
          throw responseError(data, res.headers.get("retry-after"), this.#key);
        }
        if (method === "PATCH" && body?.mode && (data.code === "not_supported" || res.status === 409 && data.code !== "sandbox_busy")) {
          const reason = data.error;
          const safe = typeof reason === "string" && reason.trim() && reason.length <= 400 &&
            !/[\p{C}\p{Zl}\p{Zp}]/u.test(reason) && !reason.includes(this.#key);
          throw new GaaraError("not_supported", safe ? reason : "This server doesn't support that pause mode.");
        }
        // The service's own sentence about an order says when to try again, or why this time can't be chosen.
        const own = making && (data.code === "server_busy" || data.code === "plan_required" || startLimit(data) ||
          sensitive && data.code === "invalid_request" && ![undefined, "default"].includes(body?.auto_stop));
        if (!replay || config || sensitive) {
          if (!own || repeats(data.error, body)) delete data.error;
          if (typeof data.limit === "string") delete data.limit;
        }
        const header = res.headers.get("retry-after");
        error = responseError(data, header, this.#key, own);
        // Only an explicit busy refusal is safe even without replay support.
        busy = making && [429, 503].includes(res.status) &&
          error.code === "server_busy" && /^[0-9]+(?:\.[0-9]+)?$/.test(header ?? "") &&
          error.retry_after !== null && error.retry_after <= 20;
        if (liveCommand && data.code === "server_error") error.retryable = true;
        // A copy passes slow, hears of a refusal and sends less at a time.
        refused = !!slow && (res.status === 429 || error.code === "server_busy");
        if (refused && error.retry_after === null && /^[0-9]{1,6}(?:\.[0-9]+)?$/.test(header ?? "")) {
          error.retry_after = Number(header);
        }
      } catch (cause) {
        if (controller.signal.aborted) throw attempt?.sent ? new GaaraError("timeout", lostCreate) : timedOut();
        controller.abort();
        if (cause instanceof GaaraError) {
          if (attempt?.sent) throw new GaaraError(cause.code, lostCreate);
          throw cause;
        }
        const cut = ["ECONNRESET", "EPIPE", "UND_ERR_SOCKET", "UND_ERR_RES_CONTENT_LENGTH_MISMATCH"]
          .includes(cause.cause?.code ?? cause.code);
        if (cut && (!create || guardedCreate) && !liveCommand && replay && retries < 2 && performance.now() + 100 < deadline) {
          if (!safe && body?.command_id) safe = await supportsReplay(this.#base, deadline);
          if (safe) {
            await sleep(100 * ++retries, undefined, { signal });
            continue;
          }
        }
        const host = new URL(this.#base).host;
        const problem = new GaaraError("server_unreachable", attempt?.sent ? lostCreate :
          "Can't reach " + (this.#key ? host.replaceAll(this.#key, "[redacted]") : host));
        problem.network = true;
        if (replay && !sensitive && (!this.#key ||
            !inspect(cause, { depth: null, maxStringLength: null, showHidden: true }).includes(this.#key))) {
          problem.cause = cause;
        }
        throw problem;
      } finally {
        signal?.removeEventListener("abort", abort);
        if (attempt) attempt.close();
        clearTimeout(timer);
      }
      if (busy) {
        const delay = Math.max(50, Math.ceil((error.retry_after + Math.random()) * 1000));
        if (performance.now() + delay >= deadline) throw error;
        await sleep(delay, undefined, { signal });
        continue;
      }
      const delay = Math.max(50, (error.retry_after ?? 1) * 1000);
      const stateChange = error.code === "state_change_limit" && method === "POST" && /\/(freeze|wake)$/.test(path);
      if (!replay || !(stateChange || refused || transient.has(error.code)) || performance.now() + delay >= deadline) throw error;
      slow?.(started);
      await sleep(delay, undefined, { signal });
    }
  }

  async ready(box, deadline, allowFailed = false, settings, verify) {
    if (!hasId(box)) throw serverError();
    const id = box.id;
    while (["starting", "waking"].includes(box.state)) {
      if (performance.now() + 1000 >= deadline) throw timedOut();
      await sleep(1000);
      box = await this.request("GET", route(id),
        { deadline: Math.min(deadline, performance.now() + 60000), sensitive: !!settings?.env });
      if (verify) await verify(box);
      if (box.id !== id) throw serverError();
      if (settings) await creation.confirm(this, box, settings);
    }
    if (!allowFailed && (box.state === "failed" || box.state === "damaged")) {
      throw new GaaraError("sandbox_failed", "The sandbox failed to start.");
    }
    return box;
  }
}

export class Gaara {
  #transport;
  constructor({ apiKey = process.env.GAARA_API_KEY, url = process.env.GAARA_URL || "https://app.gaara.sh",
    environment = process.env.GAARA_ENVIRONMENT || undefined } = {}) {
    this.#transport = new Transport(apiKey, url, environment);
    this.snapshots = new copies.Snapshots(this.#transport);
  }

  config() { return this.#transport.config(); }
  // With the key, so that the sizes, their disks and what the account gets without a size are its own.
  [creation.accountConfig]() { return this.#transport.request("GET", "/api/config", { config: "create", maxJson: 65536 }); }

  async supports(word) {
    return creation.feature(await this.#transport.request("GET", "/api/config", { config: "create" }), word);
  }

  /** From a snapshot, files and environment variables are copied as they are, including passwords
   * and keys. The copy starts signed out of known logins.
   * Omit internet to use the snapshot's saved setting. If unknown, internet access is off.
   * Labels and time limits are not inherited. The new sandbox costs the usual rate.
   * With gaaraSignIn: false, the gaara command inside the new sandbox isn't signed in.
   * autoStop is a number of seconds. Then the sandbox stops and keeps its files. null turns this off. */
  async create(name, size, options) {
    if (name && typeof name === "object" && !Array.isArray(name) && size === undefined && options === undefined) {
      ({ name, size, ...options } = name);
    }
    if (size && typeof size === "object" && !Array.isArray(size) && options === undefined) {
      ({ size, ...options } = size);
    }
    if ([name, size].some(value => value !== undefined && typeof value !== "string")) {
      throw invalid("Supply a name and size as text.");
    }
    if (options === undefined) options = {};
    if (!options || typeof options !== "object" || Array.isArray(options) ||
        Object.keys(options).some(k => !["mode", "idleMinutes", "timeout", "idleTimeout", "internet", "fromSnapshot", "env", "labels", "gaaraSignIn", "autoStop", "signal"].includes(k))) {
      throw invalid("Check the sandbox create options.");
    }
    const { mode, idleMinutes, signal } = options;
    signal?.throwIfAborted();
    const limit = options[creation.operationDeadline] ?? Infinity;
    const deadline = Math.min(performance.now() + creation.waking, limit);
    const asked = mode === undefined && idleMinutes === undefined ? undefined :
      pause.setting(mode === undefined ? "standby" : mode, idleMinutes); // Only standby has idle minutes.
    const settings = { ...creation.settings(options), ...creation.autoStop(options.autoStop) };
    if ("fromSnapshot" in options) {
      const info = await copies.restore(this.#transport, options.fromSnapshot, { name, size }, asked, settings, deadline, signal);
      return new Sandbox(this.#transport, info);
    }
    const config = await creation.config(this.#transport, settings);
    if (asked) await pause.available(this.#transport, asked, config);
    const data = await this.#transport.request("POST", "", {
      body: { name, size, ...asked, ...settings }, create: true, deadline, signal,
    });
    if (!hasId(data)) throw new GaaraError("server_error", lostCreate);
    try {
      await creation.confirm(this.#transport, data, settings);
      if (data.mode !== undefined) pause.verify(data, asked, name);
      // The order may have used up its time. Unless the caller gave a limit, the start gets as much again.
      const end = limit < Infinity ? limit : performance.now() + creation.waking;
      const info = await this.#transport.ready(data, end, false, settings);
      pause.verify(info, asked, name);
      return new Sandbox(this.#transport, info);
    } catch (error) {
      throw creation.unusable(error, data);
    }
  }

  async list(options = {}) {
    if (!options || typeof options !== "object" || Array.isArray(options) ||
        Object.keys(options).some(key => key !== "labels")) throw invalid("Supply list options with labels.");
    const tags = options.labels === undefined ? [] : Object.entries(creation.labels(options.labels, true));
    if (tags.length && !await this.supports("labels")) throw new GaaraError("not_supported", "This server doesn't support labels.");
    const query = new URLSearchParams(tags.map(([key, value]) => ["label", value === null ? key : key + ":" + value]));
    const { sandboxes } = await this.#transport.request("GET", query.size ? "?" + query : "");
    if (!Array.isArray(sandboxes) || !sandboxes.every(hasId)) throw serverError();
    for (const { labels } of sandboxes) {
      if (tags.some(([key, value]) => !labels || typeof labels !== "object" || Array.isArray(labels) ||
          !Object.hasOwn(labels, key) || typeof labels[key] !== "string" ||
          (value !== null && labels[key] !== value))) throw serverError();
    }
    return sandboxes.map(box => new Sandbox(this.#transport, box));
  }

  async get(nameOrId) {
    if (typeof nameOrId !== "string" || !nameOrId) throw invalid("Supply a sandbox name or ID.");
    const deadline = performance.now() + creation.waking;
    let id = nameOrId;
    if (!/^(?:sbx_[\w-]+|[a-f0-9]{12}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12})$/i.test(id)) {
      const boxes = await this.list();
      if (!boxes.some(box => box.id === id)) {
        const matches = boxes.filter(box => box.name === nameOrId);
        if (!matches.length) throw new GaaraError("not_found", "Sandbox not found.");
        if (matches.length > 1) throw invalid("More than one sandbox has this name. Use a sandbox ID.");
        id = matches[0].id;
      }
    }
    const data = await this.#transport.request("GET", route(id), { deadline });
    if (data.id !== id) throw serverError();
    const info = await this.#transport.ready(data, deadline, true);
    return new Sandbox(this.#transport, info);
  }
}

class Files extends FileOperations {
  #request;
  constructor(request, ...rest) { super(request, ...rest); this.#request = request; }

  async read(path) {
    const bytes = await this.#request("GET", "/files/raw?path=" + workspacePath(path), { binary: true });
    try { return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes); }
    catch { throw invalid("This file is not UTF-8 text. Use readBytes()."); }
  }

  async write(path, content) {
    if (typeof content === "string" && content.isWellFormed()) content = Buffer.from(content);
    if (!(content instanceof Uint8Array)) throw invalid("Supply UTF-8 text or bytes.");
    if (content.length > maxFile) throw tooLarge();
    const result = await this.#request("PUT", "/files/raw?path=" + workspacePath(path),
      { binary: true, body: Uint8Array.from(content) });
    if (result.written !== true || result.bytes !== content.length) throw serverError();
    return result;
  }

}

export class Sandbox {
  #transport;
  constructor(transport, info) {
    this.#transport = transport;
    this.info = info;
    const request = (method, path, options) => transport.request(method, route(info.id) + path, options);
    this.commands = new Commands(request);
    this.files = new Files(request, this.commands, () => transport.parallelFiles());
    this.desktop = new Desktop(request, deadline => transport.config(deadline), new Map([...reasons, ...credit]));
  }
  get id() { return this.info.id; }
  get name() { return this.info.name; }
  get state() { return this.info.state; }
  get size() { return this.info.size; }
  get mode() { return this.info.mode; }
  get idleMinutes() { return this.info.idle_minutes; }
  get expiresAt() { return this.info.expires_at; }
  get idleTimeout() { return this.info.idle_timeout; }
  get idleExpiresAt() { return this.info.idle_expires_at; }
  get endReason() { return this.info.end_reason; }
  get internet() { return this.info.internet; }
  get chargedSince() { return this.info.charged_since; }
  get queuePosition() { return this.info.queue_position; }
  get stopReason() { return this.info.stop_reason; }
  get canRestart() { return this.info.can_restart; }
  get autoStop() { return this.info.auto_stop; }
  get runUntil() { return this.info.run_until; }
  get pauseReason() { return this.info.pause_reason; }
  get stopsAt() { return this.info.stops_at; }
  get stopsIn() { return this.info.stops_in; }
  get stoppedAt() { return this.info.stopped_at; }
  get endsAt() { return this.info.ends_at; }
  get endsIn() { return this.info.ends_in; }

  async setMode(mode, idleMinutes) {
    const asked = pause.setting(mode, idleMinutes);
    this.info = await pause.change(this.#transport, route(this.id), this.info, asked);
    pause.verify(this.info, asked, this.name);
    return this.info;
  }

  get labels() { return this.info.labels ?? {}; }

  async #require(word) {
    creation.requireFeature(await this.#transport.request("GET", "/api/config", { config: "create" }), word);
  }

  #names({ names }, added = [], removed = []) {
    if (!creation.names(names)) throw serverError();
    if (added.some(key => !names.includes(key)) || removed.some(key => names.includes(key))) {
      throw new GaaraError("server_error", "The server didn't confirm the environment change. Check envNames().");
    }
    this.info.env_names = [...names].sort();
    return [...this.info.env_names];
  }

  async envNames() {
    await this.#require("env");
    return this.#names(await this.#transport.request("GET", route(this.id) + "/env"));
  }

  async setEnv(options) {
    if (arguments.length !== 1 || !options || typeof options !== "object" ||
        ![null, Object.prototype].includes(Object.getPrototypeOf(options)) ||
        Reflect.ownKeys(options).some(key => key !== "set" && key !== "unset")) {
      throw invalid("Supply an object with set or unset.");
    }
    const { set = {}, unset = [] } = options;
    const values = creation.environment(set);
    if (!creation.names(unset) || unset.some(key => Object.hasOwn(values, key)) ||
        !(unset.length || Object.keys(values).length)) {
      throw invalid("Supply variables to set or names to unset without overlap.");
    }
    const body = { set: values, unset: [...unset] };
    const data = await this.#put("env", body);
    return this.#names(data, Object.keys(values), body.unset);
  }

  async #put(word, body) {
    await this.#require(word);
    try {
      return await this.#transport.request("PUT", route(this.id) + "/" + word, { body, replay: false });
    } catch (error) {
      if (word === "env" && error.code === "not_supported") {
        throw new GaaraError(error.code, "This sandbox doesn't support environment variables. Create a new sandbox to use them.");
      }
      if (!["server_unreachable", "server_error", "timeout"].includes(error.code)) throw error;
      throw new GaaraError(error.code, word === "env"
        ? "The environment may have changed. Check in the sandbox before trying again."
        : "The sandbox settings may have changed. Check client.get() before trying again.");
    }
  }

  async #change(word, body) {
    const info = await this.#put(word, body);
    if (info.id !== this.id) throw new GaaraError("server_error", "Couldn't confirm the sandbox ID. Check client.get() before retrying.");
    const field = creation.mismatch(info, body);
    if (field) throw new GaaraError("server_error", "The server didn't confirm " + field +
      ". The change may have taken effect. Check client.get() before retrying.");
    this.info = info;
    return info;
  }

  async setLabels(labels) {
    return this.#change("labels", { labels: creation.labels(labels) });
  }

  async setLifetime(options) {
    return this.#change("lifetime", creation.lifetime(options));
  }

  run(command, options) { return this.commands.run(command, options); }

  pause() { return this.#store("/freeze"); }
  save() { return this.#store("/save"); }

  /** A snapshot is currently free. Files and environment variables are copied as they are,
   * including passwords and keys. Copies start signed out of known logins.
   * The snapshot stores the internet setting. If unknown, internet access is off.
   * Labels and time limits are not inherited. */
  snapshot(name) { return copies.take(this.#transport, this.info, name); }

  /** A fork costs the usual sandbox rate. Files and environment variables are copied as they are,
   * including passwords and keys. It starts signed out of known logins.
   * Omit internet to inherit the source setting. If unknown, internet access is off.
   * Labels and time limits are not inherited.
   * With gaaraSignIn: false, the gaara command inside the copy isn't signed in.
   * autoStop works as in create(). It is not inherited. */
  async fork(options) {
    return new Sandbox(this.#transport, await copies.fork(this.#transport, this.id, options));
  }

  async #store(path) {
    const data = await this.#transport.request("POST", route(this.id) + path);
    if (data.id !== this.id) throw serverError();
    this.info = data;
    return data;
  }

  async wake() {
    const deadline = performance.now() + creation.waking;
    const data = await this.#transport.request("POST", route(this.id) + "/wake", { deadline });
    if (data.id !== this.id) throw serverError();
    this.info = await this.#transport.ready(data, deadline);
    return this.info;
  }

  // Sends one order, and sends it again only with the same key, so that it counts once.
  async #order(word, body, deadline, unsure) {
    await this.#require("auto-stop");
    const data = await copies.post(this.#transport, route(this.id) + "/" + word, body, deadline, undefined,
      unsure + " Check client.get() before trying again.");
    if (data.id !== this.id) throw serverError();
    return data;
  }

  /** Adds seconds to the time until this sandbox stops. A stopped one starts again with this time and costs money.
   * The result has extended_by, the seconds that were really added: fewer at the end of the sandbox,
   * and 0 if it doesn't stop by itself. */
  async extend(seconds) {
    if (!Number.isInteger(seconds) || seconds < 60) throw invalid("Use a whole number of at least 60 seconds.");
    const data = await this.#order("extend", { seconds }, performance.now() + creation.waking, "The time may have been added.");
    // These describe the order and not the sandbox.
    this.info = { ...data };
    for (const key of ["extended_by", "cut_to_end", "started", "repeated", "message"]) delete this.info[key];
    return data;
  }

  /** Starts a stopped sandbox with its own autoStop. It costs money while it runs. */
  async start() {
    const deadline = performance.now() + creation.waking;
    const data = await this.#order("start", {}, deadline, "The sandbox may be running and costing money.");
    this.info = await this.#transport.ready(data, deadline);
    return this.info;
  }

  /** Deletes the sandbox and its files for good. If its server doesn't answer right now, the result has
   * deletion: "waiting". The sandbox is off your list, and its files are deleted when the server is back. */
  delete() { return this.#transport.request("DELETE", route(this.id)); }
}
