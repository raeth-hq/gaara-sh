import fs from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { randomUUID } from "node:crypto";
import { GaaraError } from "./index.js";
import { fileTools } from "./file-tools.js";
import { pushFolder } from "./push.js";
import { receive, send, Turns, unheard } from "./copy.js";

const codes = new Map(Object.entries({
  missing: "not_found", exists: "already_exists", directory: "is_directory",
  parent: "not_directory", permission: "permission_denied", invalid: "invalid_request",
  incomplete: "invalid_request", no_space: "invalid_request", unconfirmed: "server_unreachable",
}));
const error = (code, message) => new GaaraError(codes.get(code) ?? code, message);
const invalid = () => error("invalid_request", "Check the file path and options.");
const changed = () => error("invalid_request", "The file changed or did not pass verification.");

function localError(e) {
  if (e instanceof GaaraError) return e;
  const code = { ENOENT: "not_found", EEXIST: "already_exists", EISDIR: "is_directory",
    ENOTDIR: "not_directory", EACCES: "permission_denied", EPERM: "permission_denied", ELOOP: "permission_denied" }[e?.code];
  const message = ["ENOSPC", "EDQUOT"].includes(e?.code) ? "There is not enough space on this computer." : "Check the local path and its permissions.";
  return error(code ?? "invalid_request", message);
}

function options(value = {}, allowed = []) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw invalid();
  for (const [key, v] of Object.entries(value)) {
    if (key !== "root" && !allowed.includes(key)) throw invalid();
    if (v === undefined) continue;
    if (key === "mode") {
      if (v !== null && (!Number.isInteger(v) || v < 0 || v > 0o777)) throw invalid();
    } else if (typeof v !== (key === "path" ? "string" : "boolean")) throw invalid();
  }
  return { root: false, ...value };
}

function entry(e) {
  if (typeof e?.name !== "string" || !["file", "dir", "link", "other"].includes(e.type) ||
      !Number.isSafeInteger(e.size) || e.size < 0 || !Number.isInteger(e.mode) ||
      !Number.isFinite(Date.parse(e.modified)) || typeof e.owner !== "string" || typeof e.group !== "string" ||
      (e.type === "link" && typeof e.target !== "string")) throw changed();
  return e;
}

export class FileOperations {
  #request;
  #commands;
  #server;
  constructor(request, commands, parallel = async () => false) {
    this.#request = request;
    this.#commands = commands;
    this.#server = { request, commands, parallel, turns: new Turns() };
  }

  #tools({ root = false, mode = null }) {
    return fileTools({
      sdk: { root, mode }, error,
      exec: command => this.#commands.run(command, { timeout: 30, root }).catch(e => { throw unheard(e, command[4]); }),
      raw: (method, path, body) => this.#request(method, "/files/raw?path=" + encodeURIComponent(path), { binary: true, body }),
    });
  }

  #receive(path, { root }, limit, write) {
    return receive(this.#server, this.#tools({ root }).path(path), root, limit, write);
  }

  async list(path = ".", opts) {
    const tools = this.#tools(options(opts));
    const rows = await tools.guest("list", { path: tools.path(path) });
    if (!Array.isArray(rows)) throw changed();
    return rows.map(entry);
  }

  async stat(path, opts) {
    const tools = this.#tools(options(opts));
    return entry(await tools.guest("stat", { path: tools.path(path) }));
  }

  async exists(path, opts) {
    const tools = this.#tools(options(opts));
    const value = await tools.guest("exists", { path: tools.path(path) });
    if (typeof value?.exists !== "boolean") throw changed();
    return value.exists;
  }

  async mkdir(path, opts) {
    const config = options(opts, ["parents"]);
    const tools = this.#tools(config);
    await tools.guest("mkdir", { path: tools.path(path), parents: config.parents });
  }

  async remove(path, opts) {
    const config = options(opts, ["recursive"]);
    await this.#tools(config).remove(path, config.recursive);
  }

  async move(src, dest, opts) {
    const config = options(opts, ["overwrite"]);
    const tools = this.#tools(config);
    await tools.guest("move", { path: tools.path(src, true), dest: tools.path(dest, true), overwrite: config.overwrite });
  }

  async chmod(path, mode, opts) {
    const tools = this.#tools(options(opts));
    if (!Number.isInteger(mode) || mode < 0 || mode > 0o777) throw invalid();
    await tools.guest("chmod", { path: tools.path(path), mode });
  }

  async readBytes(path, opts) {
    let result;
    await this.#receive(path, options(opts), 100000000, (bytes, offset, size) => {
      result ??= new Uint8Array(size);
      result.set(bytes, offset);
    });
    return result;
  }

  async upload(local, path, opts) {
    const config = options(opts, ["overwrite", "mode"]);
    const target = this.#tools(config).path(path, true);
    const deliver = async fd => ({ path, ...await send(this.#server, fd, target, config) });
    try {
      if (typeof local === "string") {
        if (!local || local.includes("\0") || !local.isWellFormed()) throw invalid();
        const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK } = fs.constants;
        const fd = fs.openSync(local, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
        try { return await deliver(fd); }
        finally { fs.closeSync(fd); }
      }
      if (local instanceof Uint8Array) local = [local];
      else if (typeof local?.[Symbol.asyncIterator] !== "function") throw invalid();
      // Freeze the stream once, without retaining its contents in a named file.
      const dir = fs.mkdtempSync(join(tmpdir(), "gaara-upload-"));
      const file = join(dir, "input");
      let fd;
      try {
        fd = fs.openSync(file, "wx+", 0o600);
        fs.unlinkSync(file);
        for await (let bytes of local) {
          if (typeof bytes === "string") bytes = Buffer.from(bytes);
          if (!(bytes instanceof Uint8Array)) throw invalid();
          if (fs.writeSync(fd, bytes) !== bytes.length) throw changed();
        }
        return await deliver(fd);
      } finally {
        if (fd !== undefined) fs.closeSync(fd);
        fs.rmSync(dir, { recursive: true, force: true });
      }
    } catch (e) { throw localError(e); }
  }

  async download(path, local, opts) {
    const config = options(opts, ["overwrite"]);
    if (typeof local !== "string" || !local || local.includes("\0") || !local.isWellFormed()) throw invalid();
    const tmp = join(dirname(local), ".gaara-" + randomUUID());
    const check = () => {
      const info = fs.lstatSync(local, { throwIfNoEntry: false });
      if (info?.isDirectory()) throw error("is_directory", "Choose a file as the destination.");
      if (info && !(config.overwrite && info.isFile())) throw error("already_exists", "The destination exists.");
    };
    try {
      check();
      const fd = fs.openSync(tmp, "wx", 0o600);
      try {
        const result = await this.#receive(path, config, Number.MAX_SAFE_INTEGER, bytes => {
          if (fs.writeSync(fd, bytes) !== bytes.length) throw changed();
        });
        fs.fsyncSync(fd);
        check();
        if (config.overwrite) fs.renameSync(tmp, local);
        else fs.linkSync(tmp, local);
        return { path: local, ...result };
      } finally {
        fs.closeSync(fd);
        fs.rmSync(tmp, { force: true });
      }
    } catch (e) { throw localError(e); }
  }

  async push(folder, opts) {
    const config = options(opts, ["path", "dryRun", "includeSecrets", "overwrite"]);
    try {
      const { files, bytes, skipped, secrets } = await pushFolder(this.#tools(config), folder,
        { ...config, force: config.overwrite }, undefined, error);
      return { files, bytes, skipped, secrets };
    } catch (e) { throw localError(e); }
  }
}
