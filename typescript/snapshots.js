import { randomUUID } from "node:crypto";
import { setTimeout as sleep } from "node:timers/promises";
import { GaaraError } from "./index.js";
import * as creation from "./create-options.js";
import * as pause from "./mode.js";

const invalid = message => new GaaraError("invalid_request", message);
const unexpected = () => new GaaraError("server_error", "Gaara returned an unexpected snapshot response.");
const text = value => typeof value === "string" && value.trim() && value.isWellFormed();
const identifier = value => text(value) && ![".", ".."].includes(value) && !/[\/\\\p{C}]/u.test(value);
const count = value => Number.isSafeInteger(value) && value >= 0;

function route(value) {
  if (!identifier(value)) throw invalid("Supply a snapshot name or ID.");
  return "/" + encodeURIComponent(value);
}

function nameOf(value) {
  if (!identifier(value) || !/^[\w .-]{1,40}$/.test(value) || !identifier(value.trim())) {
    throw invalid("Use 1 to 40 letters, numbers, spaces, dots, hyphens or underscores for the name.");
  }
  return value.trim();
}

function generatedName(name) {
  const now = new Date();
  const two = n => String(n).padStart(2, "0");
  return Array.from(name || "sandbox").slice(0, 28).join("") + "-" +
    two(now.getMonth() + 1) + two(now.getDate()) + "-" +
    two(now.getHours()) + two(now.getMinutes()) + two(now.getSeconds());
}

async function available(transport, word, settings = {}) {
  let config;
  try {
    config = await transport.request("GET", "/api/config", { config: "create", deadline: performance.now() + 5000 });
  } catch { /* Fail closed on older servers and unreadable settings. */ }
  if (!Array.isArray(config?.features) || !config.features.includes(word)) {
    throw new GaaraError("not_supported", word === "fork" ?
      "Sandbox copies aren't available for this account." : "Snapshots aren't available for this account.");
  }
  for (const field of ["env", "labels"]) {
    if (settings[field] !== undefined) creation.requireFeature(config, field);
  }
  if (creation.timed(settings) && !config.features.includes("lifetime")) {
    throw new GaaraError("not_supported", "This server doesn't support sandbox time limits. No sandbox was created.");
  }
  creation.checkAutoStop(config, settings);
  return config;
}

function lost(snapshot, code = "server_error") {
  return new GaaraError(code, snapshot
    ? "The snapshot may exist. Check client.snapshots.list() before trying again."
    : "The new sandbox may exist and cost money. Check client.list() before trying again.");
}

async function retryPending(request, end = Infinity, signal) {
  const started = performance.now();
  let deadline = Math.min(end, started + creation.waking);
  for (;;) {
    try {
      return await request(deadline);
    } catch (error) {
      if (error.code !== "snapshot_not_ready") throw error;
      deadline = Math.min(deadline, started + 10000);
      const delay = Math.max(100, error.retry_after_ms ?? (error.retry_after ?? 0.5) * 1000);
      if (performance.now() + delay >= deadline) throw error;
      await sleep(delay, undefined, { signal });
    }
  }
}

// A retry always reuses both the key and the resolved source, even for a named snapshot.
export function post(transport, path, body, end, signal, unsure) {
  const createKey = randomUUID();
  let cuts = 0;
  return retryPending(async deadline => {
    for (;;) {
      try {
        const result = await transport.request("POST", path, { body, createKey, deadline, signal });
        if (!identifier(result?.id)) throw unexpected();
        return result;
      } catch (error) {
        if (signal?.aborted || error.retryable === false || !["server_error", "server_unreachable", "timeout"].includes(error.code)) throw error;
        // A silent try may still be working. The same key gets its result, until the time is over.
        const delay = 200 * (error.code === "timeout" ? 1 : ++cuts);
        if (cuts > 2 || performance.now() + delay >= deadline) {
          throw unsure ? new GaaraError(error.code, unsure) : lost(path.endsWith("/snapshots"), error.code);
        }
        await sleep(delay, undefined, { signal });
      }
    }
  }, end, signal);
}

export class Snapshot {
  #collection;
  constructor(collection, data) {
    if (!identifier(data?.id) || !text(data.name) || !identifier(data.source_id) || !text(data.source_name) ||
        !text(data.created_at) || !Number.isFinite(Date.parse(data.created_at)) || !text(data.size) ||
        !count(data.disk_gb) || !count(data.bytes_used)) throw unexpected();
    this.#collection = collection;
    this.id = data.id;
    this.name = data.name;
    this.sourceId = data.source_id;
    this.sourceName = data.source_name;
    this.createdAt = data.created_at;
    this.size = data.size;
    this.diskGb = data.disk_gb;
    this.bytesUsed = data.bytes_used;
    this.internet = typeof data.internet === "boolean" ? data.internet : undefined;
    Object.freeze(this);
  }
  delete() { return this.#collection.delete(this.id); }
}

export class Snapshots {
  #transport;
  constructor(transport) { this.#transport = transport; }

  async #all() {
    await available(this.#transport, "snapshot");
    const data = await this.#transport.request("GET", "", { snapshots: true });
    if (!Array.isArray(data?.snapshots)) throw unexpected();
    return data;
  }

  async list() {
    const { snapshots } = await this.#all();
    return snapshots.map(data => new Snapshot(this, data));
  }

  async get(idOrName) {
    const path = route(idOrName);
    await available(this.#transport, "snapshot");
    return lookup(this.#transport, this, path, idOrName);
  }

  async delete(idOrName) {
    const path = route(idOrName);
    await available(this.#transport, "snapshot");
    const result = await retryPending(deadline => this.#transport.request("DELETE", path, { snapshots: true, deadline }));
    if (result?.ok !== true) throw unexpected();
  }

  async usage() {
    const { snapshots, max_snapshots, used_bytes, max_bytes } = await this.#all();
    if (![max_snapshots, used_bytes, max_bytes].every(count)) throw unexpected();
    return { count: snapshots.length, maxSnapshots: max_snapshots, usedBytes: used_bytes, maxBytes: max_bytes };
  }
}

async function lookup(transport, collection, path, reference, end, signal) {
  const data = await retryPending(deadline =>
    transport.request("GET", path, { snapshots: true, deadline, signal }), end, signal);
  const snapshot = new Snapshot(collection, data);
  if (reference !== snapshot.id && reference !== snapshot.name) throw unexpected();
  return snapshot;
}

export async function take(transport, source, name = generatedName(source.name)) {
  name = nameOf(name);
  await available(transport, "snapshot");
  const data = await post(transport, route(source.id) + "/snapshots", { name });
  try {
    const snapshot = new Snapshot(new Snapshots(transport), data);
    if (snapshot.sourceId !== source.id || snapshot.name !== name) throw unexpected();
    return snapshot;
  } catch { throw lost(true); }
}

async function finish(transport, data, originalId, reported, expected, settings, asked) {
  // Never delete the original, even if a malformed success response sends it back.
  if (data.id === originalId) throw lost(false);
  try {
    if (!identifier(reported)) {
      throw new GaaraError("server_error", "Couldn't confirm the copy in sandbox " + data.id +
        ". It was kept and may cost money. Check client.list() before trying again.");
    }
    if (reported !== expected) {
      let deleted = false;
      try {
        const receipt = await transport.request("DELETE", route(data.id));
        deleted = receipt.ok === true || receipt.deleted === true;
      } catch { /* Preserve the source error and explain how to find the copy. */ }
      throw new GaaraError("server_error", "The server reported a different copy source. " + (deleted
        ? "The new sandbox was deleted."
        : "Deletion could not be confirmed. The sandbox may cost money. Check client.list() and call sandbox.delete()."));
    }
    await creation.confirm(transport, data, settings);
    if (data.mode !== undefined) pause.verify(data, asked, data.name);
    const info = await transport.ready(data, performance.now() + 60000, false, settings);
    pause.verify(info, asked, data.name);
    return info;
  } catch (error) {
    throw creation.unusable(error, data);
  }
}

export async function restore(transport, reference, options, asked, settings, deadline, signal) {
  const path = route(reference);
  const config = await available(transport, "snapshot", settings);
  if (asked) await pause.available(transport, asked, config);
  const source = await lookup(transport, new Snapshots(transport), path, reference, deadline, signal);
  const body = { ...options, ...asked, ...settings, from_snapshot: source.id };
  const data = await post(transport, "", body, deadline, signal);
  return finish(transport, data, source.sourceId, data.from_snapshot_id, source.id, body, asked);
}

export async function fork(transport, id, options = {}) {
  if (!options || typeof options !== "object" || Array.isArray(options) ||
      Object.keys(options).some(k => !["name", "timeout", "idleTimeout", "internet", "gaaraSignIn", "autoStop", "signal"].includes(k))) {
    throw invalid("Check the sandbox fork options.");
  }
  const { signal } = options;
  signal?.throwIfAborted();
  const deadline = Math.min(performance.now() + creation.waking, options[creation.operationDeadline] ?? Infinity);
  const name = options.name === undefined ? undefined : nameOf(options.name);
  const settings = { ...creation.settings(options), ...creation.autoStop(options.autoStop) };
  await available(transport, "fork", settings);
  const data = await post(transport, route(id) + "/fork", { name, ...settings }, deadline, signal);
  // Check the POST and every readiness response against the original pair of IDs.
  const verify = info => creation.confirm(transport, info, settings, { id: data.id, source: id });
  try {
    await verify(data);
    return await transport.ready(data, performance.now() + 60000, false, undefined, verify);
  } catch (error) {
    throw creation.unusable(error, data);
  }
}
