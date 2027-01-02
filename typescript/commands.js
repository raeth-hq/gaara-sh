import { randomUUID } from "node:crypto";
import timers from "node:timers/promises";
import { GaaraError } from "./index.js";
import { environment, requireFeature, waking } from "./create-options.js";
import { Input, wrap } from "./input.js";

const collection = "/commands";
export const validID = id => typeof id === "string" && /^[\w-][\w.-]{0,255}$/.test(id);
const readPath = (id, out, err, wait) => collection + "/" + id + "?stdout=" + out + "&stderr=" + err + "&wait=" + wait;
const stopPath = id => collection + "/" + id + "/stop";
const reasons = ["exited", "time_limit", "stopped", "vm_deleted", "vm_paused_no_credit"];
const invalid = message => new GaaraError("invalid_request", message);
const named = (error, command_id) => Object.assign(error, { command_id: error.command_id ?? command_id });
const cutOff = id => named(new GaaraError("outcome_unknown",
  "The command was cut off, and its result is unknown. Check the sandbox before you run it again."), id);
const ended = "This sandbox has reached its end. It can't be started again.";
const rests = "The sandbox stopped while the command ran. The command goes on when the sandbox starts again.";
const unexpected = () => new GaaraError("server_error", "Gaara returned an unexpected command response.");

const longLimit = 86400;
function payload(command, options, max) {
  const start = max === longLimit;
  const allowed = start ? ["timeout", "root", "keepBackground", "stdin", "pty", "env"] : ["timeout", "root", "env"];
  if (!options || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(key => !allowed.includes(key))) {
    throw invalid("Use command options { " + allowed.join(", ") + " }.");
  }
  const { timeout, root = false, env } = options;
  const keepBackground = start ? options.keepBackground : undefined;
  if (keepBackground !== undefined && typeof keepBackground !== "boolean") {
    throw invalid("Use true or false for keepBackground.");
  }
  if (typeof root !== "boolean") throw invalid("Use true or false for root.");
  if (timeout !== undefined && (!Number.isInteger(timeout) || timeout < 1 || timeout > max)) {
    throw invalid("Timeout must be a whole number from 1 to " + max + " seconds.");
  }
  const argv = typeof command === "string" ? ["sh", "-c", command] : command;
  if (!Array.isArray(argv) || !argv.length || !argv[0] ||
      !argv.every(arg => typeof arg === "string" && !arg.includes("\0") && arg.isWellFormed()) ||
      Buffer.byteLength(JSON.stringify(argv)) > 30000) throw invalid("Invalid command or arguments over 30 KB.");
  return { command: [...argv], command_id: randomUUID(), timeout, ...(root && { root }),
    ...(env !== undefined && { env: environment(env) }),
    ...(keepBackground !== undefined && { keep_background: keepBackground }) };
}

function retryable(error, method) {
  if (error.retryable === false) return false;
  return error.network || error.retryable || ["timeout", "server_unreachable"].includes(error.code) ||
    (method === "GET" && error.code === "server_error");
}

// A lost start can be replayed only with exactly the same ID and arguments.
// HTTP readiness retries and the per-request deadline belong to the transport.
async function call(request, method, path, body, poll = false) {
  const stopping = path.endsWith("/stop"), id = body?.command_id ?? path.split(/[/?]/)[2];
  let until = stopping ? performance.now() + 120000 : undefined;
  for (let attempt = 0; ; attempt++) {
    try {
      const deadline = stopping ? Math.min(until, performance.now() + waking) : undefined;
      return await request(method, path, { body, command: true, deadline, replay: !poll });
    } catch (error) {
      if (["output_lost", "outcome_unknown"].includes(error.code)) throw named(error, id);
      if (body?.root && ["not_supported", "invalid_request"].includes(error.code)) {
        throw new GaaraError(error.code, "The server refused this command with root access.");
      }
      if (path === "/exec" || !retryable(error, method)) throw error;
      if (poll) {
        // Retry one lost response at the same offsets, without sleeping.
        if (!attempt && error.network) continue;
        throw error;
      }
      until ??= performance.now() + 120000;
      const left = until - performance.now();
      if (left > 0) {
        const delay = Math.min(5000, 250 * 2 ** attempt);
        await timers.setTimeout(stopping ? Math.min(left, delay) : delay);
        if (!stopping || performance.now() < until) continue;
      }
      throw named(new GaaraError(error.code, "Lost connection. Command " + id + " may still be running and incurring charges."), id);
    }
  }
}

function account(user = "root") {
  if (user !== "gaara" && user !== "root") throw unexpected();
  return user;
}

async function checkUser(data, root, handle) {
  if (account(data.user) !== "root" && root) {
    if (handle && data.state !== "finished") await handle.stop();
    throw new GaaraError("not_supported", "The command did not run as root. Check for changes before retrying.");
  }
}

function decode(value) {
  if (typeof value !== "string") throw unexpected();
  const bytes = Buffer.from(value, "base64");
  if (bytes.toString("base64") !== value) throw unexpected();
  return bytes;
}

class CommandHandle {
  #request;
  #root;
  #user;
  #out = 0;
  #err = 0;
  #skipped = 0;
  #result;
  #cut = false;
  #reading = false;
  #input;

  constructor(request, body, data) {
    // Retain only the redaction flag. A later read or stop can fail too.
    this.#request = body.env ? (method, path, options) => request(method, path, { ...options, sensitive: true }) : request;
    this.#root = body.root;
    this.#input = new Input(request, body.command_id, data !== undefined);
    this.#user = data && account(data.user);
    Object.defineProperties(this, {
      id: { value: body.command_id, enumerable: true },
      user: { get: () => this.#user, enumerable: true },
    });
  }

  write(value) { return this.#input.write(value); }
  closeInput() { return this.#input.close(); }
  resize(cols, rows) { return this.#input.resize(cols, rows); }

  async read(options = {}) {
    if (!options || typeof options !== "object" || ![null, Object.prototype].includes(Object.getPrototypeOf(options)) ||
        Reflect.ownKeys(options).some(key => key !== "wait")) throw invalid("Supply read options with wait.");
    const { wait = 20 } = options;
    if (!Number.isInteger(wait) || wait < 0 || wait > 20) throw invalid("Use a whole number from 0 to 20 for wait.");
    if (this.#result) return null;
    if (this.#cut) throw cutOff(this.id);
    if (this.#reading) throw invalid("Read a command from one consumer at a time.");
    this.#reading = true;
    try {
      const path = readPath(this.id, this.#out, this.#err, wait);
      const data = await call(this.#request, "GET", path, undefined, wait === 0);
      if ((data.command_id !== undefined && data.command_id !== this.id) ||
          !["running", "finished"].includes(data.state)) throw unexpected();
      await checkUser(data, this.#root, this);
      this.#user = data.user ?? this.#user ?? "root";
      const stdout = decode(data.stdout), stderr = decode(data.stderr);
      const { next_stdout: out, next_stderr: err, skipped = 0, end_reason, exit_code, state } = data;
      // A server may have reasons that this version doesn't know. None of them counts as a normal end.
      const cut = state === "finished" && (!reasons.includes(end_reason) || !Number.isInteger(exit_code));
      // The engine may reset both positions when the VM goes away.
      const gone = cut || state === "finished" && ["vm_deleted", "vm_paused_no_credit"].includes(end_reason);
      const gapOut = out - this.#out - stdout.length, gapErr = err - this.#err - stderr.length;
      if (![out, err, skipped].every(Number.isSafeInteger) || skipped < 0 ||
          (!gone && (gapOut < 0 || gapErr < 0 || gapOut + gapErr !== skipped))) throw unexpected();
      if (state === "finished") {
        this.#input.finish();
        this.#cut = cut;
        if (!cut) this.#result = Object.freeze({
          command_id: this.id, user: this.user, exit_code, end_reason,
          timed_out: end_reason === "time_limit", skipped: this.#skipped + skipped,
        });
      } else if (!stdout.length && !stderr.length) {
        // Nothing more comes until somebody starts it again.
        if (data.sandbox_state === "stopped") {
          throw named(data.stop_reason === "end" ? new GaaraError("sandbox_ended", ended) : new GaaraError("sandbox_stopped", rests), this.id);
        }
        if (wait) await timers.setTimeout(100);
      }
      this.#out = out;
      this.#err = err;
      this.#skipped += skipped;
      return { stdout, stderr, skipped, state };
    } finally {
      this.#reading = false;
    }
  }

  async *[Symbol.asyncIterator]() {
    while (!this.#result) yield await this.read();
  }

  async wait() {
    while (!this.#result) await this.read();
    return this.#result;
  }

  async stop() {
    if (!this.#result && !this.#cut) await call(this.#request, "POST", stopPath(this.id));
    this.#input.finish();
  }
}

export class Commands {
  #request;
  constructor(request) { this.#request = request; }

  async run(command, options = {}) {
    const body = payload(command, typeof options === "number" ? { timeout: options } : options, 30);
    if (body.env) requireFeature(await this.#request("GET", "", { config: "create" }), "command_env");
    const data = await call(this.#request, "POST", "/exec", body);
    await checkUser(data, body.root);
    if (!Number.isInteger(data.exit_code) || typeof data.stdout !== "string" || typeof data.stderr !== "string") {
      throw unexpected();
    }
    return data;
  }

  attach(id) {
    if (!validID(id)) throw invalid("Use a valid command ID.");
    return new CommandHandle(this.#request, { command_id: id });
  }

  async list() {
    const { commands } = await this.#request("GET", collection, { command: true });
    if (!Array.isArray(commands)) throw unexpected();
    return commands.map(row => {
      if (!validID(row?.command_id) || !["running", "finished"].includes(row.state) ||
          typeof row.started_at !== "string") throw unexpected();
      return { command_id: row.command_id, state: row.state, started_at: row.started_at, user: account(row.user) };
    });
  }

  async start(command, options = {}) {
    const body = payload(command, options, longLimit);
    const interactive = wrap(body, options);
    // A temporary outage during discovery still allows an idempotent start.
    let config;
    try {
      config = await this.#request("GET", "", { config: body.env ? "create" : true, deadline: performance.now() + 900 });
    } catch (error) {
      if (interactive || body.env || !retryable(error, "GET")) throw error;
    }
    if (body.env) requireFeature(config, "command_env");
    if (config && (!Array.isArray(config.features) || !config.features.includes("commands"))) {
      throw new GaaraError("not_supported", "This server doesn't support long commands.");
    }
    const data = await call(this.#request, "POST", collection, body);
    if (data.command_id !== body.command_id || !["running", "finished"].includes(data.state)) throw unexpected();
    const handle = new CommandHandle(this.#request, body, data);
    await checkUser(data, body.root, handle);
    return handle;
  }
}
