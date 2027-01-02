import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import timers from "node:timers/promises";
import { GaaraError } from "./index.js";
import { scripts } from "./create-options.js";

const helper = readFileSync(new URL("./input-guest.py", import.meta.url), "utf8");
const sender = helper.split("# Runner")[0];
scripts.add(helper).add(sender);
const idPattern = /^in-([pt])([gr])-[a-f0-9]{32}$/;
const retryable = new Set(["server_error", "server_unreachable", "timeout", "server_busy", "not_ready",
  "sandbox_busy", "too_many_requests", "rate_limited"]);
const canRetry = error => error.retryable !== false && retryable.has(error.code);
const chunkSize = 18000;
const invalid = message => new GaaraError("invalid_request", message);
const closed = () => new GaaraError("input_closed", "The command input is closed.");
const unexpected = () => new GaaraError("server_error", "Unexpected command input acknowledgment.");

function dimensions(cols, rows) {
  if (![cols, rows].every(n => Number.isInteger(n) && n >= 1 && n <= 65535)) {
    throw invalid("Use whole numbers from 1 to 65535 for terminal columns and rows.");
  }
  return [String(cols), String(rows)];
}

export function wrap(body, { stdin = false, pty }) {
  if (typeof stdin !== "boolean" || (stdin && pty !== undefined)) {
    throw invalid("Choose either stdin or pty.");
  }
  if (!stdin && pty === undefined) return false;
  if (pty !== undefined && (!pty || typeof pty !== "object" || Array.isArray(pty) ||
      Object.keys(pty).some(key => !["cols", "rows"].includes(key)))) {
    throw invalid("Supply pty with cols and rows.");
  }
  const size = pty ? dimensions(pty.cols, pty.rows) : ["0", "0"];
  const kind = (pty ? "t" : "p") + (body.root ? "r" : "g");
  const id = "in-" + kind + "-" + randomUUID().replaceAll("-", "");
  const argv = body.command[0] === "--" ? body.command.slice(1) : body.command;
  const command = ["python3", "-ISB", "-c", helper, "run", id, ...size, ...argv];
  if (!argv[0] || Buffer.byteLength(JSON.stringify(command)) > 30000) {
    throw invalid("Supply a command that fits in 30 KB with the input helper.");
  }
  body.command_id = id;
  body.command = command;
  return true;
}

function heartbeat(ref) {
  const timer = setInterval(() => {
    const channel = ref.deref();
    if (!channel) clearInterval(timer);
    else channel.beat().catch(() => {});
  }, 45000);
  timer.unref();
  return timer;
}

export class Input {
  #request;
  #id;
  #terminal;
  #root;
  #timer;
  #fresh;
  #position;
  #queue = Promise.resolve();
  #busy = false;
  #beating = false;
  constructor(request, id, fresh) {
    this.#request = request;
    this.#id = id;
    this.#fresh = fresh;
    const match = idPattern.exec(id);
    this.#terminal = match?.[1] === "t";
    this.#root = match?.[2] === "r";
    if (match) this.#timer = heartbeat(new WeakRef(this));
  }

  finish() {
    clearInterval(this.#timer);
    this.#timer = undefined;
  }

  #exec(args, deadline, id = "aux-" + randomUUID()) {
    const body = {
      command: ["python3", "-ISB", "-c", sender, "send", this.#id, ...args],
      command_id: id, timeout: 10, ...(this.#root && { root: true }),
    };
    return this.#request("POST", "/exec", { body, command: true, replay: false, deadline });
  }

  async #running(deadline) {
    const poll = "/commands/" + this.#id + "?stdout=0&stderr=0&wait=0";
    const job = await this.#request("GET", poll, { command: true, replay: false, deadline });
    return job.command_id === this.#id && job.state === "running";
  }

  async #retryOpen(until) {
    if (!this.#fresh) return false;
    try {
      return await this.#running(Math.min(until, performance.now() + 10000));
    } catch (error) {
      if (canRetry(error)) return true;
      throw new GaaraError(error.code, "Could not send command input.");
    }
  }

  async beat() {
    if (!this.#timer || this.#busy || this.#beating) return;
    this.#beating = true;
    try {
      if (!await this.#running(performance.now() + 10000)) return this.finish();
      const box = await this.#request("GET", "", { replay: false, deadline: performance.now() + 10000 });
      if (!this.#timer || box.state !== "running") return;
      const data = await this.#exec(["beat"], performance.now() + 10000);
      // A manual pause can race the last GET on servers without a wake guard.
      if (data.wake_from || data.woke?.from || data.wake_ms > 0) {
        this.finish();
        await this.#request("POST", "/freeze", { body: {}, replay: false, deadline: performance.now() + 10000 });
      } else if (data.exit_code === 127 || data.stdout?.trim() === '"closed"') this.finish();
    } finally {
      this.#beating = false;
    }
  }

  async #send(...args) {
    // The job may exit before a lost final write can be retried. Preserve
    // the short exec ID so the server can return its original receipt.
    let requestId = "aux-" + randomUUID();
    const until = performance.now() + 30000;
    while (this.#timer) {
      const now = performance.now();
      if (now >= until) throw new GaaraError("timeout", "No progress writing command input for 30 seconds.");
      let result;
      try {
        result = await this.#exec(args, Math.min(until, now + 10000), requestId);
      } catch (error) {
        if (!canRetry(error)) throw new GaaraError(error.code,
          error.command_id ? "Could not confirm the command input. It may have arrived." : "Could not send command input.");
        await timers.setTimeout(100);
        continue;
      }
      if (result.exit_code === 127) {
        this.finish();
        throw new GaaraError("not_supported", "Command input requires python3 in the sandbox.");
      }
      if (this.#root && (result.user ?? "root") !== "root") {
        throw new GaaraError("not_supported", "Command input requires the original user.");
      }
      let ack;
      try { ack = JSON.parse(result.stdout); } catch { throw unexpected(); }
      // Only a missing folder can mean startup. A runner that answered "closed" is final.
      if (ack === "absent" && args[0] === "open") ack = await this.#retryOpen(until) ? "retry" : "closed";
      if (ack === "retry" || ack === "busy") {
        requestId = "aux-" + randomUUID();
        await timers.setTimeout(Math.min(100, until - performance.now()));
        continue;
      }
      if (ack === "closed") {
        this.finish();
        break;
      }
      if (ack === "occupied") throw new GaaraError("already_exists", "The command input folder is already in use.");
      if (ack === "conflict") throw new GaaraError("input_conflict", "Another writer changed this input. Attach again to resume.");
      if (result.exit_code !== 0 || !Number.isSafeInteger(ack) || ack < 0) throw unexpected();
      return ack;
    }
    if (!["open", "close"].includes(args[0])) throw closed();
  }

  #serial(action) {
    const operation = this.#queue.then(async () => {
      this.#busy = true;
      try {
        if (this.#position === undefined) {
          const current = await this.#send("open");
          // Only attach resumes another writer's position. A new handle must detect conflicts.
          this.#position = this.#fresh ? 0 : current;
        }
        return await action();
      } finally {
        this.#busy = false;
      }
    });
    this.#queue = operation.catch(() => {});
    return operation;
  }

  async write(value) {
    if (!(value instanceof Uint8Array) && !(typeof value === "string" && value.isWellFormed())) {
      throw invalid("Supply UTF-8 text or bytes.");
    }
    const bytes = Buffer.from(value);
    return this.#serial(async () => {
      const token = randomUUID();
      for (let at = 0; at < Math.max(1, bytes.length); at += chunkSize) {
        const chunk = bytes.subarray(at, at + chunkSize);
        const final = at + chunk.length === bytes.length;
        const ack = await this.#send("write", token, String(this.#position), final ? "1" : "0", chunk.toString("base64"));
        if (ack !== this.#position + chunk.length) throw unexpected();
        this.#position = ack;
      }
    });
  }

  async resize(cols, rows) {
    const size = dimensions(cols, rows);
    if (!this.#terminal) throw invalid("Only a terminal can be resized.");
    return this.#serial(async () => { await this.#send("resize", ...size); });
  }

  close() {
    return this.#serial(async () => {
      await this.#send("close", String(this.#position));
      this.finish();
    });
  }
}
