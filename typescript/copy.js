// Copy one file in checked pieces, several at a time, with flat memory use.
import fs from "node:fs";
import { createHash, randomUUID } from "node:crypto";
import { GaaraError } from "./index.js";
import { Commands } from "./commands.js";

// Keep these equal to copy-guest.py and the Python SDK.
const PIECE = 8 * 1024 ** 2;
const WINDOW = 8 * PIECE;
const BLOCK = 512 * 1024;
const WIDE = 2 * 720 * 1024; // One command reply, half on stdout and half on stderr.
const PIECES = 4; // Raw requests at a time, on a server that takes several for one sandbox.
const TOGETHER = 500000000; // Up to here, all pieces wait next to the finished file if there is room.
const BLOCKS = 6; // Commands at a time, for a private file of root and for a sandbox without room.
const QUICK = 2000; // Milliseconds. A reply has 60 seconds, also on a slow line.
const lost = error => error.command_id != null || ["server_unreachable", "timeout", "server_error"].includes(error.code);
const changing = ["put", "push", "move", "remove", "mkdir", "chmod"];

// The command's own sentence is for commands that people write themselves, not for one of these.
export function unheard(error, op) {
  if (error.command_id == null) return error;
  return Object.assign(problem(error.code, changing.includes(op)
    ? "The sandbox may have changed. Check the destination before retrying."
    : "The answer from the sandbox didn't arrive. Try again in a moment."), { command_id: error.command_id });
}

let source;
const script = () => source ??= fs.readFileSync(new URL("./copy-guest.py", import.meta.url), "utf8");
const problem = (code, message) => new GaaraError(code, message);
const changed = () => problem("invalid_request", "The file changed or did not pass verification.");
const noSpace = () => problem("invalid_request", "There is not enough space in the sandbox.");
const unexpected = () => problem("server_error", "Gaara returned an unexpected response.");
const refusals = {
  exists: ["already_exists", "The destination already exists."],
  missing: ["not_found", "A file or folder is missing."],
  directory: ["is_directory", "Choose a regular file."],
  parent: ["not_directory", "A parent is missing, a link or not a folder."],
  permission: ["permission_denied", "The sandbox refused this file operation."],
  too_large: ["too_large", "The file exceeds the size limit."],
  no_space: ["invalid_request", "There is not enough space in the sandbox."],
};
const sha256 = data => createHash("sha256").update(data).digest("hex");
const range = (start, stop) => Array.from({ length: Math.ceil((stop - start) / PIECE) }, (_, i) => start + i * PIECE);

// Without another listener, Ctrl-C would end the program before it can tidy up.
const active = new Set();
let interrupted = false;
function onInterrupt() {
  if (interrupted) return leave();
  if (process.listenerCount("SIGINT") > 1) return; // The program decides.
  interrupted = true;
  for (const flight of active) flight.fail(problem("interrupted", "The copy was interrupted."));
}
function leave() {
  interrupted = false;
  process.removeListener("SIGINT", onInterrupt);
  process.kill(process.pid, "SIGINT");
}

// The requests of all copies with one sandbox object, in the order they come.
// The server refuses a file request next to another one and next to a command
// that starts. Commands can run together.
export class Turns {
  #queue = []; // Waiting and running.

  async turn(work, file = false, flight = undefined) {
    const place = { file };
    const ready = new Promise(resolve => { place.go = resolve; });
    this.#queue.push(place);
    this.#next();
    try {
      await (flight ? flight.during(ready) : ready);
      return await work();
    } finally {
      this.#queue.splice(this.#queue.indexOf(place), 1);
      this.#next();
    }
  }

  #next() {
    for (const [index, { file, go }] of this.#queue.entries()) {
      if (!file || !index) go();
      if (file) return;
    }
  }
}

// The requests of one copy. The first failure ends all of them.
class Flight {
  #controller = new AbortController();
  #running = new Set();
  #waiting = new Set();
  #landed = new Set();
  #width = Math.max(PIECES, BLOCKS);
  #reduced = 0;
  #error;
  #turns;
  #parallel = false;
  limit = 1;
  share = 1;

  constructor(turns) {
    this.#turns = turns;
    if (!process.listeners("SIGINT").includes(onInterrupt)) process.on("SIGINT", onInterrupt);
    active.add(this);
    if (interrupted) this.fail(problem("interrupted", "The copy was interrupted."));
  }

  options(options) {
    return { ...options, signal: this.#controller.signal, share: this.share, slow: started => this.#slow(started) };
  }

  // The server takes several file requests for one sandbox at a time, also next to commands.
  widen(pieces) {
    this.#parallel = true;
    this.limit = PIECES;
    this.share = Math.min(PIECES, pieces);
  }

  turn(work, file = false) { return this.#parallel ? work() : this.#turns.turn(work, file, this); }

  // Wait for this, unless the copy fails first.
  async during(promise) {
    let done = false;
    promise.then(() => { done = true; this.#wake(); });
    await this.until(() => done);
  }

  // Several requests refused together count as one refusal.
  #slow(started) {
    if (started < this.#reduced) return;
    this.#width = Math.max(1, Math.floor(Math.min(this.#width, this.limit) / 2));
    this.#reduced = performance.now();
  }

  quick() { this.limit = Math.min(BLOCKS, this.limit + 1); }

  fail(error) {
    if (this.#error) return;
    this.#error = error;
    this.#controller.abort();
    this.#wake();
  }

  check() { if (this.#error) throw this.#error; }

  #wake() { for (const wake of [...this.#waiting]) wake(); }

  start(work) {
    const task = { done: false, value: undefined };
    const run = Promise.resolve().then(work).then(value => { task.value = value; }, error => this.fail(error))
      .then(() => {
        task.done = true;
        this.#running.delete(run);
        this.#wake();
      });
    this.#running.add(run);
    return task;
  }

  until(ready) {
    return new Promise((resolve, reject) => {
      const wake = () => {
        if (!this.#error && !ready()) return;
        this.#waiting.delete(wake);
        if (this.#error) reject(this.#error);
        else resolve();
      };
      this.#waiting.add(wake);
      wake();
    });
  }

  async result(task) {
    await this.until(() => task.done);
    return task.value;
  }

  land(offset) {
    this.#landed.add(offset);
    this.#wake();
  }

  async arrived(offsets) {
    await this.until(() => offsets.every(offset => this.#landed.has(offset)));
    for (const offset of offsets) this.#landed.delete(offset);
  }

  // Run jobs together and yield their results in order. Prepare the next job
  // while the others run, and start it before a result is used. So at most one
  // more than those running is in memory.
  async *ordered(jobs) {
    const waiting = [];
    for await (const job of jobs) {
      const ready = [];
      while (waiting.length >= Math.min(this.limit, this.#width)) ready.push(await this.result(waiting.shift()));
      waiting.push(this.start(job));
      while (ready.length) yield ready.shift();
    }
    while (waiting.length) yield await this.result(waiting.shift());
  }

  async stop() {
    this.fail(problem("interrupted", "The copy ended."));
    let timer;
    const limit = new Promise(resolve => { timer = setTimeout(resolve, 2000); });
    await Promise.race([Promise.all(this.#running), limit]);
    clearTimeout(timer);
  }

  close() {
    active.delete(this);
    if (active.size) return;
    // Let the callers remove their temporary files, then end as Ctrl-C would have.
    if (interrupted) setTimeout(() => { if (interrupted && !active.size) leave(); }, 100);
    else process.removeListener("SIGINT", onInterrupt);
  }
}

class Copy {
  #request;
  #plain;
  #commands;
  constructor({ request, commands, turns }, path, root) {
    this.flight = new Flight(turns);
    this.turns = turns;
    this.stage = ".gaara-" + randomUUID();
    this.args = { path };
    this.root = root;
    this.left = {};
    this.#plain = { request, commands };
    this.#request = (method, path, options) => request(method, path, this.flight.options(options));
    this.#commands = new Commands(this.#request);
  }

  #argv(op, args) {
    const command = ["python3", "-ISB", "-c", script(), op, JSON.stringify({ ...this.args, ...args, sdk: true, root: this.root })];
    if (Buffer.byteLength(JSON.stringify(command)) > 30000) throw problem("invalid_request", "Use a shorter file path.");
    return command;
  }

  async guest(op, args, commands = this.#commands) {
    const run = () => commands.run(this.#argv(op, args), { timeout: 30, root: this.root });
    let data, reply;
    try {
      reply = await (commands === this.#commands ? this.flight : this.turns).turn(run);
      if (reply.exit_code === 127) {
        throw problem("not_supported", "This sandbox has no Python 3, so file commands can't run in it.");
      }
      if (reply.exit_code !== 0 || reply.truncated || reply.timed_out) throw unexpected();
      try { data = JSON.parse(reply.stdout); } catch { throw unexpected(); }
      if (!data || typeof data !== "object" || !("result" in data || "error" in data)) throw unexpected();
    } catch (error) {
      if (error.command_id != null) throw unheard(error, op);
      if (op === "put" && lost(error)) {
        throw problem("server_unreachable", "The sandbox may have changed. Check the destination before retrying.");
      }
      throw error;
    }
    if ("error" in data) throw Object.hasOwn(refusals, data.error) ? problem(...refusals[data.error]) : changed();
    if (data.result?.root_refused) {
      throw problem("not_supported", "The command did not run as root. Check for changes before retrying.");
    }
    // The second half of a wide reply.
    if (typeof data.result?.rest !== "undefined") data.result.rest = reply.stderr;
    return data.result;
  }

  raw(method, offset, body) {
    const name = encodeURIComponent(this.stage + "/" + offset / PIECE);
    return this.flight.turn(() => this.#request(method, "/files/raw?path=" + name, { binary: true, body }), true);
  }

  // Hash the whole file in the sandbox, for as long as the copy takes.
  async check(size, args) {
    const timeout = Math.min(86400, 7200 + Math.floor(size / 50000));
    const handle = await this.flight.turn(() =>
      this.#commands.start(this.#argv("check", { ...args, size }), { timeout, root: this.root }));
    this.job = handle.id;
    let output = "";
    while (!output.includes("\n")) {
      const part = await handle.read();
      if (!part) throw unexpected();
      output += part.stdout.toString("latin1");
    }
    let data;
    try { data = JSON.parse(output); } catch { throw unexpected(); }
    if (!/^[a-f0-9]{64}$/.test(data?.result)) throw changed();
    return data.result;
  }

  async finish(failed, clean) {
    try {
      if (failed) await this.flight.stop();
      if (clean) {
        // A running check ends by itself once the stage is gone.
        await this.guest("clean", { stage: this.stage, late: failed, ...(failed ? this.left : {}) }, this.#plain.commands);
      } else if (failed && this.job) {
        await this.#plain.request("POST", "/commands/" + this.job + "/stop", { command: true, deadline: performance.now() + 5000 });
      }
    } catch (error) {
      if (!(error instanceof GaaraError)) throw error;
    } finally { this.flight.close(); }
  }
}

// Where a download gets its data: cut a window, fetch piece n, clean up.
// Fetching side by side, the checksum and the local file belong to receive().
// Another way to read pieces from the server only has to replace this class.
class Pieces {
  #copy;
  #cut = 0;
  #first;
  #took = 0;
  #wide = false;
  constructor(copy) {
    this.#copy = copy;
    this.staged = true;
  }

  // Return the size, and the checksum when the file is short.
  async open(limit) {
    const copy = this.#copy, { flight } = copy, started = performance.now();
    let first;
    try {
      // The helper decides whether the pieces may wait in the stage folder.
      first = await flight.result(flight.start(() =>
        copy.guest("read", { offset: 0, limit, window: WINDOW, stage: copy.stage })));
    } catch (error) {
      this.staged = lost(error) || error.code === "interrupted";
      throw error;
    }
    this.#took = performance.now() - started;
    const { size, version, digest } = first ?? {};
    if (!Number.isSafeInteger(size) || size < 0 || size > limit || typeof version !== "string" || !version ||
        (digest === undefined ? size <= WINDOW : !/^[a-f0-9]{64}$/.test(digest))) throw changed();
    Object.assign(this, { size, version });
    if (first.cut) this.#cut = this.#length(first.cut, 0);
    else this.#first = first;
    this.staged = this.#cut > 0;
    Object.assign(copy.args, { limit, version });
    return { size, digest };
  }

  // Yield one call for each piece, in the order of the file.
  async *jobs() {
    const { flight } = this.#copy, { size } = this;
    let offset = 0, end = this.#cut, before = [];
    while (offset < end) {
      const window = range(offset, end), next = end, drop = before;
      const task = end < size ? flight.start(() => this.#next(next, drop)) : undefined;
      for (const start of window) yield () => this.#fetch(start);
      offset = end;
      if (!task) continue;
      end += await flight.result(task);
      before = window;
      if (end === offset) {
        end += await this.#next(offset, window);
        before = [];
      }
    }
    // Without room for a piece, and for a private file of root, the data comes
    // in the replies. Start as slowly as one short reply at a time.
    flight.limit = 1;
    if (this.#first) {
      const first = this.#data(this.#first);
      this.#first = undefined;
      offset = first.length;
      if (offset !== Math.min(BLOCK, size)) throw changed();
      this.#time(this.#took);
      yield () => first;
    }
    while (offset < size) {
      const start = offset, length = Math.min(this.#wide ? WIDE : BLOCK, size - offset);
      yield () => this.#block(start, length);
      offset += length;
    }
  }

  close(failed) { return this.#copy.finish(failed, this.staged); }

  #length(length, offset) {
    const left = this.size - offset;
    if (!Number.isSafeInteger(length) || length < 0 || length > Math.min(WINDOW, left) ||
        (length % PIECE && length !== left)) throw changed();
    return length;
  }

  async #next(offset, drop) {
    // The window before the current one makes room for the next.
    await this.#copy.flight.arrived(drop);
    const part = await this.#copy.guest("read", { offset, stage: this.#copy.stage, window: WINDOW,
      drop: drop.length ? [drop[0] / PIECE, drop.at(-1) / PIECE + 1] : [0, 0] });
    return this.#length(this.#same(part).cut, offset);
  }

  async #fetch(offset) {
    const bytes = await this.#copy.raw("GET", offset);
    if (bytes.length !== Math.min(PIECE, this.size - offset)) throw changed();
    this.#copy.flight.land(offset);
    return bytes;
  }

  async #block(offset, length) {
    const parts = [];
    for (let left = length; left > 0;) {
      const started = performance.now();
      const part = await this.#copy.guest("read", { offset: offset + length - left, wide: left > BLOCK });
      const bytes = this.#data(part).subarray(0, left);
      if (!bytes.length) throw changed();
      this.#time(performance.now() - started);
      parts.push(bytes);
      left -= bytes.length;
    }
    return parts.length === 1 ? parts[0] : Buffer.concat(parts);
  }

  #time(took) {
    if (took >= QUICK) return;
    this.#wide = true;
    this.#copy.flight.quick();
  }

  #data(part) {
    this.#same(part);
    return Buffer.concat(["data", "rest"].filter(key => key in part).map(key => {
      const text = part[key], bytes = Buffer.from(typeof text === "string" ? text : "", "base64");
      if (bytes.toString("base64") !== text) throw changed();
      return bytes;
    }));
  }

  #same(part) {
    if (part?.version !== this.version || part.size !== this.size) throw changed();
    return part;
  }
}

export async function receive(server, path, root, limit, write) {
  const copy = new Copy(server, path, root);
  const { flight } = copy, source = new Pieces(copy);
  let failed = true;
  try {
    let { size, digest } = await source.open(limit);
    if (source.staged && size > PIECE && await server.parallel()) flight.widen(Math.ceil(size / PIECE));
    const whole = async () => {
      try {
        return await copy.check(size, source.staged ? { stage: copy.stage } : {});
      } catch (error) {
        flight.check();
        if (!(error instanceof GaaraError)) throw error;
        return copy.guest("check", { size }); // A server without long commands.
      }
    };
    const check = digest === undefined ? flight.start(whole) : undefined;
    const hash = createHash("sha256");
    let offset = 0;
    for await (const bytes of flight.ordered(source.jobs())) {
      hash.update(bytes);
      write(bytes, offset, size);
      offset += bytes.length;
    }
    if (check) digest = await flight.result(check);
    if (offset !== size || hash.digest("hex") !== digest) throw changed();
    failed = false;
    return { bytes: size, sha256: digest };
  } finally { await source.close(failed); }
}

// Choose a window size, or nothing when all pieces fit next to the finished file.
function plan(space, size) {
  if (space === true) return size <= TOGETHER ? undefined : { window: WINDOW, together: 1 };
  const { room, free, same } = space ?? {};
  if (!Number.isSafeInteger(room) || !Number.isSafeInteger(free)) throw unexpected();
  if (room < size) throw noSpace();
  const spare = same ? Math.min(free, room - size) : free;
  if (size <= PIECE || (size <= spare && size <= TOGETHER)) return;
  const window = Math.min(WINDOW, Math.floor(spare / 2 / PIECE) * PIECE);
  if (window) return { window, together: 1 };
  if (spare < PIECE) throw noSpace();
  return { window: PIECE, together: 0 }; // One piece at a time still fits.
}

export async function send(server, fd, path, { overwrite: force = false, mode = null, root }) {
  const info = fs.fstatSync(fd);
  if (!info.isFile()) throw problem(info.isDirectory() ? "is_directory" : "invalid_request", "Choose a regular file.");
  const { size } = info;
  const copy = new Copy(server, path, root);
  copy.args.stage = copy.stage;
  const { flight } = copy;
  let failed = true, staged = true;
  try {
    const several = size > PIECE && flight.start(server.parallel);
    let chosen;
    try {
      chosen = plan(await flight.result(flight.start(() => copy.guest("prepare", { force }))), size);
    } catch (error) {
      staged = lost(error) || error.code === "interrupted" || error.message === noSpace().message;
      throw error;
    }
    const { window, together } = chosen ?? { window: Math.max(size, 1), together: 1 };
    const hidden = chosen && ".gaara-" + randomUUID();
    if (hidden) copy.left = { hidden };
    const appended = [], hash = createHash("sha256");
    let sums = [];

    const piece = async (offset, bytes) => {
      const reply = await copy.raw("PUT", offset, bytes);
      if (reply?.written !== true || reply.bytes !== bytes.length) throw changed();
      flight.land(offset);
    };
    const whole = async () => {
      try {
        return await copy.check(size, { hidden });
      } catch (error) {
        flight.check();
        if (!(error instanceof GaaraError)) throw error;
        return null; // The last step hashes the file instead.
      }
    };
    const append = async (offsets, sums, before) => {
      const version = before && await flight.result(before);
      await flight.arrived(offsets);
      const part = await copy.guest("append", { offset: offsets[0], sums, hidden, version });
      if (typeof part?.version !== "string") throw unexpected();
      if (!before) copy.left.made = part.made;
      return part.version;
    };
    async function* jobs() {
      for (let begin = 0; begin < size; begin += window) {
        // At most two windows wait in the stage folder.
        if (appended.length > together) await flight.result(appended.at(-1 - together));
        const offsets = range(begin, Math.min(size, begin + window)), parts = [];
        for (const offset of offsets) yield upload(offset, parts);
        sums = parts;
        const before = appended.at(-1);
        if (hidden) appended.push(flight.start(() => append(offsets, parts, before)));
      }
    }
    function upload(offset, parts) {
      const bytes = Buffer.allocUnsafeSlow(Math.min(PIECE, size - offset));
      if (fs.readSync(fd, bytes, 0, bytes.length, offset) !== bytes.length) throw changed();
      hash.update(bytes);
      parts.push([bytes.length, sha256(bytes)]);
      return () => piece(offset, bytes);
    }

    if (several && await flight.result(several)) flight.widen(Math.ceil(size / PIECE));
    // The check follows the hidden file. It also tidies up if this program dies.
    const job = hidden && flight.start(whole);
    for await (const _ of flight.ordered(jobs()));
    const digest = hash.digest("hex");
    let args = { sums };
    if (hidden) {
      const version = await flight.result(appended.at(-1)), found = await flight.result(job);
      if (found !== null && found !== digest) throw changed();
      args = { hidden, version, checked: found !== null };
    }
    const after = fs.fstatSync(fd);
    if (["size", "mtimeMs", "ctimeMs"].some(key => info[key] !== after[key])) throw changed();
    if (await flight.result(flight.start(() => copy.guest("put", { digest, mode, force, ...args }))) !== true) throw unexpected();
    failed = false;
    return { bytes: size, sha256: digest };
  } finally { await copy.finish(failed, staged); }
}
