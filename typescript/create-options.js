import { GaaraError } from "./index.js";

// How long a request waits whose sandbox may have to wake first. That is a little longer than the service
// itself takes, so its answer comes first. Reading the settings wakes nothing.
export const waking = 95000;
export const reading = 60000;
// Internal operation deadline from the CPU client. The public timeout is a VM lifetime.
export const operationDeadline = Symbol("operationDeadline");
export const accountConfig = Symbol("accountConfig");
export const told = Symbol("told");
// Our own scripts that go out with the caller's variables. A sentence may share words with them.
export const scripts = new Set();
export const stillStarting = "The sandbox is still starting. Get it later with its ID, don't create a second one.";

const invalid = message => new GaaraError("invalid_request", message);
const SIGN_IN = "gaaraSignIn: false";

function entries(values, limit) {
  if (!values || typeof values !== "object" || ![null, Object.prototype].includes(Object.getPrototypeOf(values)) ||
      Reflect.ownKeys(values).length > limit || Reflect.ownKeys(values).length !== Object.keys(values).length) {
    throw invalid("Supply a string map with at most " + limit + " entries.");
  }
  return Object.entries(values);
}

const validName = name => typeof name === "string" && /^[A-Za-z_][A-Za-z_0-9]{0,127}$/.test(name) &&
  !["HOME", "USER", "LOGNAME", "SHELL"].includes(name) && !name.startsWith("GAARA_");

export function environment(values) {
  const pairs = entries(values, 100);
  let size = 0;
  for (const [key, value] of pairs) {
    if (!validName(key)) throw invalid("Invalid or reserved environment variable name.");
    if (typeof value !== "string" || value.includes("\0") || !value.isWellFormed()) {
      throw invalid("Supply environment values as UTF-8 text without NUL.");
    }
    size += key.length + Buffer.byteLength(value);
  }
  if (size > 65536) throw invalid("Environment variables exceed 64 KiB.");
  return Object.fromEntries(pairs);
}

export function labels(values, filter = false) {
  const pairs = entries(values, 20);
  for (const [key, value] of pairs) {
    if (!/^[A-Za-z0-9._/-]{1,63}$/.test(key)) throw invalid("Invalid label key.");
    if (filter && value === null) continue;
    if (typeof value !== "string" || !value.isWellFormed() || [...value].length > 255) {
      throw invalid("Supply label values of up to 255 characters.");
    }
  }
  return Object.fromEntries(pairs);
}

export const names = value => Array.isArray(value) && value.length <= 100 &&
  value.every(validName) && new Set(value).size === value.length;

export const feature = (config, word) => Array.isArray(config.features) && config.features.includes(word);

export function requireFeature(config, word) {
  if (!feature(config, word)) throw new GaaraError("not_supported", "This server doesn't support " + word + ".");
}

export function settings({ timeout, idleTimeout, internet, env, labels: tags, gaaraSignIn }) {
  const body = {};
  for (const [field, seconds, min] of [["timeout", timeout, 30], ["idle_timeout", idleTimeout, 60]]) {
    if (seconds === undefined) continue;
    if (!Number.isInteger(seconds) || seconds < min || seconds > 86400) {
      throw new GaaraError("invalid_request", "Use a whole number from " + min + " to 86400 seconds for " +
        (field === "timeout" ? "timeout" : "idleTimeout") + ".");
    }
    body[field] = seconds;
  }
  if (internet !== undefined) {
    if (typeof internet !== "boolean") throw new GaaraError("invalid_request", "Use true or false for internet.");
    body.internet = internet;
  }
  if (env !== undefined) body.env = environment(env);
  if (tags !== undefined) body.labels = labels(tags);
  if (gaaraSignIn !== undefined && typeof gaaraSignIn !== "boolean") throw invalid("Use true or false for gaaraSignIn.");
  if (gaaraSignIn === false) body.gaara_sign_in = false; // Signed in is what the server does by itself, so it isn't asked for.
  return body;
}

// Every create says when the sandbox stops. Left out, the server decides.
export function autoStop(seconds) {
  if (seconds === undefined) return { auto_stop: "default" };
  if (seconds !== null && (!Number.isInteger(seconds) || seconds < 60)) {
    throw invalid("Use a whole number of at least 60 seconds for autoStop, or null to turn it off.");
  }
  return { auto_stop: seconds };
}

const namesTime = body => typeof body.auto_stop === "number";

// A server without auto-stop ignores the field, so a time must not get lost there.
export function checkAutoStop(config, body) {
  if (!namesTime(body)) return;
  if (!feature(config, "auto-stop")) {
    throw new GaaraError("not_supported", "This server doesn't support autoStop. No sandbox was created.");
  }
  const longest = config.auto_stop?.max_seconds;
  if (body.auto_stop > longest) throw invalid("Use at most " + longest + " seconds for autoStop.");
}

export const timed = body => body.timeout !== undefined || body.idle_timeout !== undefined;

// This check is account-specific. The public client.config() stays anonymous.
export async function config(transport, body) {
  const required = ["env", "labels"].filter(word => body[word] !== undefined);
  if (!timed(body) && !required.length && !namesTime(body)) return;
  let config;
  try {
    config = await transport.request("GET", "/api/config", { config: "create" });
  } catch (error) {
    if (error.code === "not_logged_in") throw error;
    if (required.length || namesTime(body)) throw new GaaraError("not_supported", "Couldn't confirm the requested settings. No sandbox was created.");
    throw new GaaraError("not_supported", "Couldn't confirm sandbox time limits. No sandbox was created.");
  }
  for (const word of required) requireFeature(config, word);
  if (timed(body) && !feature(config, "lifetime")) {
    throw new GaaraError("not_supported", "This server doesn't support sandbox time limits. No sandbox was created.");
  }
  checkAutoStop(config, body);
  return config;
}

function expires(info) {
  // The absolute clock starts at the first running state.
  const date = info.expires_at;
  if (date === null) return ["queued", "starting", "waking"].includes(info.state);
  if (typeof date !== "string" || !/^\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(date)) return false;
  // Date.parse alone rolls an invalid day into the following month.
  const day = date.slice(0, 10);
  return !day.startsWith("0000") && Number.isFinite(Date.parse(date)) && new Date(day).toISOString().startsWith(day);
}

export function lifetime(options) {
  if (!options || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(key => !["timeout", "idleTimeout"].includes(key))) {
    throw invalid("Supply timeout or idleTimeout.");
  }
  const { timeout, idleTimeout } = options;
  const body = settings({ timeout: timeout ?? undefined, idleTimeout: idleTimeout ?? undefined });
  if (timeout === null) body.timeout = null;
  if (idleTimeout === null) body.idle_timeout = null;
  if (!timed(body)) throw invalid("Supply timeout or idleTimeout.");
  return body;
}

export function mismatch(info, body) {
  if (body.env !== undefined) {
    const keys = Object.keys(body.env);
    if (!names(info.env_names) || !keys.every(key => info.env_names.includes(key)) ||
        (!body.from_snapshot && keys.length !== info.env_names.length)) return "env_names";
  }
  if (body.labels !== undefined) {
    const tags = info.labels;
    if (!tags || typeof tags !== "object" || Array.isArray(tags) ||
        Object.keys(tags).length !== Object.keys(body.labels).length ||
        Object.entries(body.labels).some(([k, v]) => !Object.hasOwn(tags, k) || tags[k] !== v)) return "labels";
  }
  if (body.timeout !== undefined && (body.timeout === null ? info.expires_at !== null : !expires(info))) return "timeout";
  if (body.idle_timeout !== undefined && body.idle_timeout !== info.idle_timeout) return "idleTimeout";
  // Older servers with no network support omit this field.
  if (body.internet !== undefined && body.internet !== info.internet &&
      !(body.internet === false && info.internet === undefined)) return "internet";
  // Without auto-stop a server says nothing about it, and then nothing stops the sandbox.
  if (![undefined, "default"].includes(body.auto_stop) && body.auto_stop !== (info.auto_stop ?? null)) return "autoStop";
  if (body.gaara_sign_in === false && info.gaara_sign_in !== false) return SIGN_IN;
}

// A server that can't sign in the gaara command inside a sandbox says nothing about it.
async function signsNobodyIn(transport, info) {
  if (info.gaara_sign_in !== undefined) return false;
  try {
    const { features } = await transport.request("GET", "/api/config", { config: "create" });
    return Array.isArray(features) && !features.includes("self-key");
  } catch {
    return false;
  }
}

// Why a sandbox that was just ordered can't be used. The order arrived, so another one would make a second sandbox.
export function unusable(error, box) {
  if (!(error instanceof GaaraError)) return error;
  const own = (code, message) => Object.defineProperty(new GaaraError(code, message), told, { value: true });
  if (box.state === "starting") {
    // No server had room for it. Nothing was made, so there is no ID to look for.
    if (error.code === "not_found") return own("server_busy", "The sandbox couldn't start. You weren't charged.");
    if (error.code === "timeout") error = own("timeout", stillStarting);
  }
  error.sandbox_id = box.id;
  return error;
}

// For a create, the caller checks the ID. A fork also needs a confirmed source before cleanup.
export async function confirm(transport, info, body, fork) {
  if (fork && (info.id !== fork.id || fork.id === fork.source || info.forked_from !== fork.source)) {
    throw new GaaraError("server_error", "Couldn't confirm the copy in sandbox " + fork.id +
      ". It was kept and may cost money. Check client.list() before trying again.");
  }
  const field = fork && body.internet !== undefined && info.internet !== body.internet
    ? "internet" : mismatch(info, body);
  if (!field || field === SIGN_IN && await signsNobodyIn(transport, info)) return;
  let deleted = false;
  try {
    const receipt = await transport.request("DELETE", "/" + encodeURIComponent(info.id));
    deleted = receipt.ok === true || receipt.deleted === true;
  } catch { /* Report the original mismatch and the need for manual cleanup. */ }
  const target = fork ? "Sandbox " + fork.id : "The sandbox";
  // Trying again doesn't change what a server can do, and each try would start another sandbox.
  throw new GaaraError(field === SIGN_IN ? "not_supported" : "server_error", "The server didn't confirm " + field + ". " + (deleted
    ? "The new sandbox was deleted."
    : "Deletion could not be confirmed. " + target + " may cost money. Check client.list() and call sandbox.delete()."));
}
