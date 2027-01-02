import { test } from "node:test";
import { spawnSync } from "node:child_process";
import { createServer } from "node:http";
import timers from "node:timers/promises";
import { syncBuiltinESMExports } from "node:module";
import assert from "node:assert/strict";
import { inspect } from "node:util";
import { readFile, writeFile, mkdtemp, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { GaaraError } from "../typescript/index.js";
import { accountConfig, operationDeadline, told } from "../typescript/create-options.js";
import { Client as Example, Config as Settings, GaaraSandboxError as Failure, GaaraForbiddenError as Forbidden, GaaraBadRequestError as BadRequest,
  GaaraNotFoundError as Missing, GaaraFileNotFoundError, GaaraTimeoutError, GaaraProcessExecutionTimeoutError,
  Resources, Image, CreateSandboxFromSnapshotParams, CreateSandboxFromImageParams } from "../typescript/cpu.js";

const key = "fake-test-key";
const list = async entries => { const rows = []; for await (const x of entries) rows.push(x); return rows; };
const sizes = [{ size: "default", vcpu: 4, memory_mb: 8192 }, { size: "small", vcpu: 2, memory_mb: 4096 }];
function fixture(features = ["commands", "modes"]) {
  const client = new Example(new Settings({ apiKey: key }));
  const boxes = new Map(), creates = [], starts = [], handles = new Map(), files = new Map();
  const state = { client, boxes, creates, starts, handles, files, features, sizes, updates: [], lists: 0 };
  const commands = {
    async start(argv, options) {
      const id = "cmd-" + starts.length;
      starts.push({ argv, options });
      const { out = "Hello\n", err = "", code = 0, reason = "exited", skipped = 0 } = state.output ?? {};
      let finish;
      const active = options.pty || options.stdin;
      const finished = new Promise(resolve => { finish = resolve; });
      const handle = {
        id, active, writes: [],
        async write(data) {
          this.writes.push(data);
          if (String(data).includes("exit")) this.finish();
        },
        async resize(cols, rows) { this.size = { cols, rows }; },
        finish() { this.active = false; finish(); },
        async stop() { this.finish(); },
        async *[Symbol.asyncIterator]() {
          const b = Buffer.from(out);
          yield { stdout: b.subarray(0, 1), stderr: Buffer.from(err) };
          if (this.active) await finished;
          yield { stdout: b.subarray(1), stderr: Buffer.alloc(0) };
        },
        async read() {
          return { stdout: Buffer.from(out), stderr: Buffer.from(err), skipped, state: this.active ? "running" : "finished" };
        },
        async wait() {
          if (this.active) await finished;
          return { exit_code: code, end_reason: reason, skipped };
        },
      };
      handles.set(id, handle);
      return handle;
    },
    attach(id) { return handles.get(id); },
    async list() { return [...handles.values()].filter(h => h.active).map(h => ({ command_id: h.id, state: "running" })); },
    async run(argv, options) { state.direct = { argv, options }; return { exit_code: 0 }; },
  };
  const storage = {
    async upload(source, path, options) {
      assert.equal(options.overwrite, true);
      if (typeof source === "string") source = await readFile(source);
      const chunks = [];
      if (source instanceof Uint8Array) chunks.push(source);
      else for await (const chunk of source) chunks.push(Buffer.from(chunk));
      files.set(path, Buffer.concat(chunks));
    },
    async readBytes(path) {
      if (!files.has(path)) throw new GaaraError("not_found", "A file or folder is missing.");
      return files.get(path);
    },
    async download(path, dest, options) {
      state.dest = dest;
      await writeFile(dest, await this.readBytes(path), { flag: options.overwrite ? "w" : "wx" });
    },
  };
  const api = client._api = {
    async supports(name) { return features.includes(name); },
    async config() { return { features, sizes: state.sizes, size: "small" }; },
    // The answer for this key. state.size is what the account gets without a size.
    async [accountConfig]() { state.asked = (state.asked ?? 0) + 1; return { features, sizes: state.own ?? state.sizes, size: state.size ?? "small" }; },
    async create(settings) {
      if ((settings.timeout || settings.idleTimeout) && !features.includes("lifetime"))
        throw new GaaraError("not_supported", "No lifetime support.");
      const id = "sbx_" + creates.length;
      const { env, signal, [operationDeadline]: end, ...rest } = settings;
      if (end !== undefined) assert.equal(typeof end, "number");
      creates.push(rest);
      const info = { size: state.size ?? "small", ...rest, id, name: settings.name ?? id, state: "running", env_names: Object.keys(env ?? {}) };
      const raw = {
        info, commands, files: storage, desktop: {},
        get id() { return info.id; }, get name() { return info.name; }, get state() { return info.state; },
        get size() { return info.size; }, get internet() { return info.internet; },
        get mode() { return info.mode; }, get idleMinutes() { return info.idleMinutes; },
        get idleTimeout() { return info.idleTimeout; },
        async wake() { info.state = "running"; }, async pause() { info.state = "frozen"; },
        async delete() { boxes.delete(id); return { ok: true }; },
        async setMode(mode, idleMinutes) { state.updates.push("mode"); Object.assign(info, { mode, idleMinutes }); },
        async setLifetime(opts) { state.updates.push("lifetime"); Object.assign(info, opts); },
        async setLabels(labels) { info.labels = labels; },
      };
      boxes.set(id, raw);
      state.onCreate?.(raw);
      return raw;
    },
    async get(ref) {
      const raw = boxes.get(ref) ?? [...boxes.values()].find(b => b.name === ref);
      if (!raw) throw new GaaraError("not_found", "Missing sandbox.");
      return raw;
    },
    async list({ labels = {} } = {}) {
      state.lists++;
      return [...boxes.values()].filter(b => Object.entries(labels).every(([k, v]) => b.info.labels?.[k] === v));
    },
  };
  state.other = () => {
    const other = new Example({ apiKey: key });
    other._api = api;
    return other;
  };
  return state;
}

test("key from Gaara only", () => {
  const old = process.env.GAARA_API_KEY;
  const other = process.env.OTHER_API_KEY;
  try {
    delete process.env.GAARA_API_KEY;
    process.env.OTHER_API_KEY = key;
    assert.throws(() => new Example(), /GAARA_API_KEY/);
  } finally {
    if (old == null) delete process.env.GAARA_API_KEY; else process.env.GAARA_API_KEY = old;
    if (other == null) delete process.env.OTHER_API_KEY; else process.env.OTHER_API_KEY = other;
  }
});
test("config does not reveal secrets", () => {
  const config = new Settings({ apiKey: key });
  assert.ok(![inspect(config), JSON.stringify(config), inspect(new Example(config))].join().includes(key));
  assert.throws(() => new Example({ apiUrl: "https://example.org" }), Failure);
  assert.throws(() => new Example({ otelEnabled: true }), Failure);
});
test("target warns once per use", async t => {
  const warn = t.mock.method(process, "emitWarning", () => {});
  new Example(new Settings({ apiKey: key, target: "us" }));
  new Example({ apiKey: key, target: null });
  const { client, creates } = fixture();
  await client.create({ target: "us" });
  await client.create({ target: null });
  assert.deepEqual(warn.mock.calls.map(c => c.arguments[0]),
    Array(2).fill("target has no effect. Sandboxes run in Gaara's own location."));
  assert.ok(creates.every(body => !("target" in body)));
});
test("alias example", async () => {
  const { client, boxes } = fixture();
  const box = await client.create();
  try {
    const response = await box.process.executeCommand("echo Hello");
    assert.equal(response.result, "Hello\n");
    assert.equal(response.artifacts.stdout, response.result);
    assert.equal(response.exitCode, 0);
  } finally { await box.delete(); }
  assert.equal(boxes.size, 0);
});
test("v0 create and lifecycle", async () => {
  const { client, creates } = fixture();
  const box = await client.v0.create(new CreateSandboxFromSnapshotParams({ name: "work" }));
  assert.deepEqual(creates[0], { mode: "standby", idleMinutes: 15, name: "work", autoStop: null });
  assert.equal((await client.get("work")).id, box.id);
  await client.stop(box);
  assert.equal(box.state, "stopped");
  await client.start(box, 0);
  assert.equal(box.state, "started");
  await client.delete(box, 2, true);
  await assert.rejects(client.get(box.id), Missing);
});
for (const [request, expected] of [[{ cpu: 1 }, "small"], [{ disk: 41 }, "default"], [{ memory: 8 }, "default"],
  [{ cpu: 5 }, null], [{ cpu: 0 }, null], [{ disk: 51 }, null]]) {
  test("resources " + JSON.stringify(request), async () => {
    const { client, creates } = fixture();
    const params = new CreateSandboxFromImageParams({ image: Image.debianSlim("3.12"), resources: new Resources(request) });
    if (expected) {
      const box = await client.create(params);
      assert.equal(creates[0].size, expected);
      assert.ok(box.memory >= (request.memory ?? 1));
    } else {
      await assert.rejects(client.create(params), Failure);
      assert.equal(creates.length, 0);
    }
  });
}
async function made(f, resources, answer) {
  f.onCreate = box => { Object.assign(box.info, answer); };
  const box = await f.client.create({ resources }).catch(error => error);
  return [f.creates.at(-1), box];
}
test("plan sizes respect a blocked size and the Small disk fallback", async () => {
  const f = fixture();
  assert.equal((await made(f, { disk: 26 }))[0].size, "default");
  f.sizes = sizes.map(row => row.size === "small" ? { ...row, disk_gb: 40 } : row);
  assert.equal((await made(f, { disk: 26 }))[0].size, "small");
  f.sizes[1].fits = false;
  assert.equal((await made(f, { cpu: 1 }))[0].size, "default");
});

test("a bigger disk is kept and a smaller one is not", async () => {
  const f = fixture();
  for (const stated of [undefined, 100]) {
    f.sizes = sizes.map(size => ({ ...size, disk_gb: stated }));
    for (const [have, fine] of [[500, true], [100, true], [40, !stated], [10, !stated], ["100", !stated], [100.5, !stated], [undefined, true]]) {
      for (const resources of [undefined, { cpu: 4 }]) {
        const count = f.boxes.size, [, box] = await made(f, resources, { disk_gb: have });
        assert.equal(box instanceof Failure, !fine, stated + " " + have);
        assert.equal(f.boxes.size, count + fine);
      }
    }
  }
  // Whoever asks for a disk gets at least that, also where the service states none.
  f.sizes = sizes;
  for (const [have, fine] of [[45, true], [100, true], [44, false]]) {
    const [order, box] = await made(f, { disk: 45 }, { disk_gb: have });
    assert.deepEqual([order.size, box instanceof Failure], ["default", !fine]);
  }
});
test("without resources the account gets its own size", async () => {
  const f = fixture();
  // Only the answer for this key has the sizes of the account.
  f.own = [["small", 2, 100], ["default", 4, 100], ["large", 8, 200], ["larger", 16, 400]].map(([size, vcpu, disk_gb]) => ({ size, vcpu, memory_mb: 2048 * vcpu, disk_gb }));
  f.size = "default";
  for (const resources of [undefined, {}, new Resources({})]) {
    const [order, box] = await made(f, resources);
    assert.ok(!("size" in order));
    assert.deepEqual([box.cpu, box.memory, box.disk], [4, 8, 100]);
  }
  assert.equal(f.asked, 3);
  for (const wrong of [{ vcpu: 2 }, { memory_mb: 4096 }, { disk_gb: 99 }, { size: "huge" }, { size: undefined }]) {
    assert.ok((await made(f, undefined, wrong))[1] instanceof Failure, JSON.stringify(wrong));
  }
  for (const [resources, size] of [[{ cpu: 1 }, "small"], [{ memory: 9 }, "large"], [{ disk: 101 }, "large"], [{ cpu: 9 }, "larger"], [{ disk: 300 }, "larger"]]) {
    assert.equal((await made(f, resources))[0].size, size);
  }
  assert.ok((await made(f, { cpu: 1 }, { size: "default" }))[1] instanceof Failure);
});
test("the sizes come from the answer for this key", async t => {
  const asked = [];
  t.mock.method(globalThis, "fetch", async (url, req) => {
    if (new URL(url).pathname === "/api/config") {
      asked.push(new Headers(req.headers).get("authorization"));
      return Response.json({ features: ["modes"], sizes });
    }
    return Response.json({ size: "small", ...JSON.parse(req.body), id: "sbx_1", state: "running" });
  });
  await new Example({ apiKey: key }).create();
  assert.equal(asked[0], "Bearer " + key);
});
test("size confirmation and cleanup", async () => {
  const f = fixture();
  f.onCreate = b => { delete b.info.size; };
  await assert.rejects(f.client.create(), /Deleted sandbox/);
  assert.equal(f.boxes.size, 0);
  f.onCreate = b => { b.info.vcpu = 1; b.delete = async () => { throw Error(); }; };
  await assert.rejects(f.client.create(), /sbx_1/);
});
test("create timeout carries the ID", async () => {
  const { client } = fixture();
  client._api.create = async () => { throw Object.assign(new GaaraError("timeout", "timeout"), { sandbox_id: "sbx_f" }); };
  await assert.rejects(client.create(), e => e instanceof GaaraTimeoutError && e.message.includes("sbx_f"));
});
test("list filters", async () => {
  const { client } = fixture();
  await client.create({ name: "App" });
  await client.create({ resources: { memory: 8 } });
  assert.equal((await list(client.list({ name: "app" }))).length, 1);
  assert.equal((await list(client.list({ minCpu: 4 }))).length, 1);
  assert.equal((await list(client.list({ limit: 1 }))).length, 2);
  await assert.rejects(list(client.list({ page: 1 })), Failure);
});
for (const labels of [false, true]) {
  test("ownership with labels " + labels, async () => {
    const f = fixture(labels ? ["labels", "lifetime"] : ["lifetime"]);
    const own = await f.client.create(), foreign = await f.client._api.create({ mode: "standby", idleMinutes: 5, idleTimeout: 300 });
    const other = f.other();
    const all = await list(other.list());
    assert.equal(all.length, 2);
    await all[1].stop();
    assert.equal(foreign.state, "frozen");
    await assert.rejects(other.delete(all[1]), Forbidden);
    for await (const box of f.client.list()) {
      try { await box.delete(); } catch (e) { assert.ok(e instanceof Forbidden); }
    }
    assert.ok(!f.boxes.has(own.id));
    assert.ok(f.boxes.has(foreign.id));
    await (await other.get(foreign.id)).delete();
    assert.equal(f.boxes.size, 0);
  });
}
test("language and reserved labels persist across clients", async () => {
  const f = fixture(["labels"]);
  const b = await f.client.create({ language: "javascript", labels: { team: "ci" } });
  assert.deepEqual(b.labels, { team: "ci" });
  await b.setLabels({ group: "build" });
  const [copy] = await list(f.other().list({ labels: { group: "build" } }));
  assert.deepEqual(copy.labels, { group: "build" });
  assert.equal(copy.language, "javascript");
  await copy.delete();
  await assert.rejects(f.client.create({ labels: { "gaara.sh/module": "cpu" } }), Failure);
  await assert.rejects(f.client.create({ labels: Object.fromEntries(Array.from({ length: 19 }, (_, n) => [n, "x"])) }), Failure);
});
test("env support independent of labels", async () => {
  const f = fixture(["labels"]);
  await f.client.create({ labels: { x: "a" } });
  await assert.rejects(f.client.create({ envVars: { A: "private" } }), /envVars/);
  f.features.push("env");
  const envVars = { A: "multiple\nlines" };
  const b = await f.client.create({ envVars });
  assert.throws(() => b.env, /inside the VM/);
  assert.throws(() => b.envVars, /inside the VM/);
  for (const name of ["HOME", "USER", "SHELL", "LOGNAME", "GAARA_X", "1bad"]) {
    await assert.rejects(f.client.create({ envVars: { [name]: "private" } }), e => !e.message.includes("private"));
  }
  assert.equal(f.creates.length, 2);
});
test("missing label support never lists everything", async () => {
  const f = fixture();
  await assert.rejects(list(f.client.list({ labels: { team: "ci" } })), Failure);
  assert.equal(f.lists, 0);
  await assert.rejects(f.client.create({ labels: { team: "ci" } }), Failure);
  assert.equal(f.creates.length, 0);
});
for (const [params, expected] of [[{ ephemeral: true }, 900], [{ autoDeleteInterval: 0 }, 900],
  [{ autoStopInterval: 5, autoDeleteInterval: 15 }, 1200], [{ ttlMinutes: 2 }, undefined]]) {
  test("lifetime " + JSON.stringify(params), async () => {
    const f = fixture();
    await assert.rejects(f.client.create(params), /lifetime/);
    assert.equal(f.creates.length, 0);
    f.features.push("lifetime");
    const b = await f.client.create(params);
    assert.equal(f.creates[0].idleTimeout, expected);
    if (params.ttlMinutes) assert.equal(f.creates[0].timeout, 120);
    await b.stop();
    if (expected === 900) assert.equal(f.boxes.size, 0);
    else {
      await b.start();
      if (expected) assert.deepEqual(f.starts.at(-1).argv, ["true"]);
    }
  });
}
test("lifetime changes and rollback", async () => {
  const f = fixture(["lifetime"]);
  const b = await f.client.create({ autoDeleteInterval: 5 });
  await b.setAutostopInterval(20);
  assert.deepEqual(f.updates, ["lifetime", "mode"]);
  assert.equal(b.autoDeleteInterval, 5);
  b._box.setLifetime = async () => { throw new GaaraError("invalid_request", "no"); };
  await assert.rejects(b.setAutostopInterval(10), Failure);
  assert.equal(b.autoStopInterval, 20);
});
for (const busy of [false, true]) {
  test("short TTL after " + (busy ? "busy retry" : "slow create"), async t => {
    let now = 0;
    const posts = [], deletes = [], pending = new Map();
    t.mock.method(performance, "now", () => now);
    t.mock.method(Math, "random", () => 0);
    const sleep = t.mock.method(timers, "setTimeout", async ms => { now += ms; });
    syncBuiltinESMExports();
    t.after(() => { sleep.mock.restore(); syncBuiltinESMExports(); });
    t.mock.method(globalThis, "setTimeout", (callback, ms) => {
      const timer = { unref() { return this; } };
      pending.set(timer, { at: now + ms, callback });
      return timer;
    });
    t.mock.method(globalThis, "clearTimeout", timer => pending.delete(timer));
    async function advance(ms) {
      now += ms;
      for (const [timer, job] of pending) {
        if (job.at > now) continue;
        pending.delete(timer);
        job.callback();
      }
      await new Promise(resolve => setImmediate(resolve));
    }
    t.mock.method(globalThis, "fetch", async (url, req) => {
      const path = new URL(url).pathname;
      if (path === "/api/config") return Response.json({ sizes, features: ["modes", "lifetime"] });
      if (req.method === "DELETE") {
        deletes.push([path, now]);
        return Response.json({ ok: true });
      }
      posts.push(JSON.parse(req.body));
      if (busy && posts.length === 1) {
        return Response.json({ code: "server_busy" }, { status: 429, headers: { "Retry-After": "10" } });
      }
      if (!busy) now += 10000;
      return Response.json({ size: "small", ...posts.at(-1), id: "sbx_short", state: "running", expires_at: "2030-04-05T10:05:10Z" });
    });
    const client = new Example({ apiKey: key });
    const box = await client.create({ ttlMinutes: 0.1 });
    assert.equal(now, 10000);
    assert.deepEqual(posts.map(p => p.timeout), busy ? [30, 30] : [30]);
    await advance(5999);
    assert.equal(box.state, "started");
    assert.deepEqual(deletes, []);
    await advance(1);
    assert.equal(box.state, "deleted");
    await advance(30000);
    assert.deepEqual(deletes, [["/v1/sandboxes/sbx_short", 16000]]);
    assert.equal(client._timers.size, 0);
  });
}

test("short TTL server fallback", async () => {
  const f = fixture(["lifetime"]);
  const box = await f.client.create({ ttlMinutes: 0.2 });
  assert.equal(f.creates[0].timeout, 30);
  await box.setTtl(0);
  assert.equal(f.client._timers.size, 0);
});
test("always on", async () => {
  const f = fixture();
  await f.client.create({ autoStopInterval: 0, autoDeleteInterval: -1 });
  assert.deepEqual(f.creates[0], { mode: "always-on", autoStop: null });
});
for (const params of [{ ephemeral: true, autoStopInterval: 0 }, { autoDeleteInterval: 1440 }, { ttlMinutes: 1441 },
  { networkAllowList: "example.org" }, { image: "custom" }, { volumes: [{}] }, { networkBlockAll: 1 }, { timeout: -1 }]) {
  test("refuse before create " + JSON.stringify(params), async () => {
    const f = fixture(["lifetime"]);
    await assert.rejects(f.client.create(params), Failure);
    assert.equal(f.creates.length, 0);
  });
}

test("command cwd, arguments and private env", async () => {
  const f = fixture(["command_env"]);
  f.output = { out: "π", err: "failed", code: 1 };
  const box = await f.client.create();
  const r = await box.process.executeCommand("exit 1", "a; b", { X: "a b" }, 4);
  assert.deepEqual([r.result, r.stderr, r.exitCode], ["π", "failed", 1]);
  assert.throws(() => r.artifacts.charts, Failure);
  assert.ok(f.starts[0].argv.includes("./a; b"));
  assert.ok(!f.starts[0].argv.includes("X=a b"));
  assert.deepEqual(f.starts[0].options.env, { X: "a b" });
  assert.equal(f.starts[0].options.timeout, 4);
});
test("command env field and safe error", async () => {
  const f = fixture(["command_env"]);
  const b = await f.client.create();
  await b.process.executeCommand("true", undefined, { X: "value" });
  assert.deepEqual(f.starts[0].options.env, { X: "value" });
  assert.ok(!f.starts[0].argv.includes("X=value"));
  b._box.commands.start = async () => { throw new GaaraError("no_credit", "private"); };
  await assert.rejects(b.process.executeCommand("true", undefined, { X: "private" }),
    e => e instanceof Forbidden && /credit/.test(e.message) && !e.message.includes("private"));
  // The package has checked this sentence of the service.
  b._box.commands.start = async () => { throw Object.assign(new GaaraError("no_credit", "Choose a plan before running another command."), { [told]: true }); };
  await assert.rejects(b.process.executeCommand("true", undefined, { X: "private" }),
    e => e instanceof Forbidden && e.message === "Choose a plan before running another command.");
});
test("a missing environment is no finished deletion, and a limited key is named", async () => {
  const f = fixture(["command_env"]);
  const b = await f.client.create();
  f.client._api.get = async () => { throw new GaaraError("environment_not_found", "This environment doesn't exist."); };
  await assert.rejects(b._wait("deleted", performance.now() + 1000), e => e instanceof BadRequest && e.code === "environment_not_found");
  f.client._api.get = async () => { throw new GaaraError("not_found", "Sandbox not found."); };
  await b._wait("deleted", performance.now() + 1000);
  b._box.commands.start = async () => { throw new GaaraError("key_no_right", "private"); };
  await assert.rejects(b.process.executeCommand("true", undefined, { X: "private" }),
    e => e instanceof Forbidden && /more permissions/.test(e.message) && !e.message.includes("private"));
});
for (const [language, flag] of [["python", "python3"], ["typescript", "--input-type=commonjs-typescript"], ["javascript", "node"]]) {
  test("program " + language, async () => {
    const f = fixture();
    const b = await f.client.create({ language });
    await b.process.codeRun("1", { argv: ["--arg"] });
    assert.ok(f.starts[0].argv.includes(flag));
    assert.equal(f.starts[0].argv.at(-1), "--arg");
    await assert.rejects(b.process.codeRun("a".repeat(131072)), /30,000/);
    await assert.rejects((await f.other().get(b.id)).process.codeRun("1"), /unknown language/);
  });
}
for (const output of [{ reason: "time_limit" }, { reason: "stopped" }, { reason: "vm_deleted" },
  { reason: "vm_paused_no_credit" }, { skipped: 5 }]) {
  test("early termination " + JSON.stringify(output), async () => {
    const f = fixture();
    f.output = output;
    const { process: proc } = await f.client.create();
    const expected = output.reason === "time_limit" ? GaaraProcessExecutionTimeoutError : Failure;
    await assert.rejects(proc.executeCommand("false"), expected);
    await proc.createSession("s");
    await assert.rejects(proc.executeSessionCommand("s", { command: "true" }), expected);
  });
}
test("session examples", async () => {
  const f = fixture();
  const box = await f.client.create();
  const p = box.process;
  await p.createSession("s");
  await assert.rejects(p.createSession("s"), Failure);
  const cmd = await p.executeSessionCommand("s", { command: "echo Hello" });
  assert.equal(cmd.stdout, "Hello\n");
  assert.equal((await p.getSessionCommand("s", cmd.cmdId)).exitCode, 0);
  assert.equal((await p.getSessionCommandLogs("s", cmd.cmdId)).output, "Hello\n");
  assert.equal((await p.listSessions())[0].sessionId, "s");
  await assert.rejects(p.sendSessionCommandInput("s", cmd.cmdId, "late"), Failure);
  await p.executeSessionCommand("s", { command: "pwd" });
  assert.equal(f.starts[0].argv.at(-3), f.starts[1].argv.at(-3));
  assert.equal(f.starts[1].argv.at(-2), "next");
  await (await f.client.get(box.id)).process.deleteSession("s");
  assert.deepEqual(await p.listSessions(), []);
});
test("session input and live logs", async () => {
  const f = fixture();
  f.output = { out: "π", err: "warn" };
  const p = (await f.client.create()).process;
  await p.createSession("s");
  const job = await p.executeSessionCommand("s", { command: "read x", runAsync: true, suppressInputEcho: true });
  await assert.rejects(p.executeSessionCommand("s", { command: "true" }), Failure);
  let stdout = "", stderr = "";
  const logs = p.getSessionCommandLogs("s", job.cmdId, data => { stdout += data; }, data => { stderr += data; });
  await p.sendSessionCommandInput("s", job.cmdId, "exit");
  await logs;
  assert.deepEqual(f.handles.get(job.cmdId).writes, ["exit\n"]);
  assert.deepEqual([stdout, stderr], ["π", "warn"]);
});
test("terminal example and reconnection", async () => {
  const f = fixture(["command_env"]);
  const p = (await f.client.create()).process, data = [];
  const term = await p.createPty({ id: "term", cwd: "/workspace", envs: { TERM: "xterm" },
    cols: 120, rows: 30, onData: d => data.push(d) });
  await term.waitForConnection();
  assert.deepEqual(f.starts[0].options.pty, { cols: 120, rows: 30 });
  assert.equal((await p.listPtySessions()).length, 1);
  await term.disconnect();
  await assert.rejects(term.sendInput("a"), Failure);
  const handle = await p.connectPty("term", { onData: d => data.push(d) });
  await p.resizePtySession("term", 150, 40);
  assert.deepEqual(f.handles.get("cmd-0").size, { cols: 150, rows: 40 });
  for (const c of "exit\n") await handle.sendInput(c);
  assert.equal((await handle.wait()).exitCode, 0);
  assert.equal(Buffer.concat(data).toString(), "Hello\n");
  assert.equal((await p.getPtySessionInfo("term")).active, false);
});
test("terminal kill", async () => {
  const f = fixture();
  const p = (await f.client.create()).process;
  await p.createPty({ id: "one" });
  await p.killPtySession("one");
  assert.equal(f.handles.get("cmd-0").active, false);
});
test("file upload and download examples", async () => {
  const f = fixture();
  const { fs } = await f.client.create();
  await fs.uploadFile(Buffer.from("old"), "sub/a");
  await fs.uploadFiles([{ source: Buffer.from("new"), destination: "sub/a" }]);
  assert.equal((await fs.downloadFile("sub/a", 0)).toString(), "new");
  const results = await fs.downloadFiles([{ source: "sub/a" }, { source: "missing" }]);
  assert.equal(results[0].result.toString(), "new");
  assert.equal(results[1].errorDetails.code, "file_not_found");
  await assert.rejects(fs.downloadFile("missing"), GaaraFileNotFoundError);
  const tmp = await mkdtemp(join(tmpdir(), "gaara-test-"));
  try {
    const path = join(tmp, "local");
    await writeFile(path, "file");
    await fs.uploadFile(path, "remote");
    await fs.downloadFile("sub/a", path);
    assert.equal(await readFile(path, "utf8"), "new");
  } finally { await rm(tmp, { recursive: true, force: true }); }
});
test("file streams", async () => {
  const { fs } = await fixture().client.create();
  let sent, received;
  const source = Buffer.alloc(100000, 1);
  await fs.uploadFileStream(source, "data", { onProgress: p => { sent = p.bytesSent; } });
  const stream = await fs.downloadFileStream("data", { onProgress: p => { received = p; } });
  assert.deepEqual(Buffer.concat(await list(stream)), source);
  assert.equal(sent, source.length);
  assert.deepEqual(received, { bytesReceived: sent, totalBytes: sent });
  const signal = AbortSignal.abort();
  await assert.rejects(fs.uploadFileStream(source, "data", { signal }), Failure);
  await assert.rejects(fs.downloadFileStream("data", { signal }), Failure);
});
test("file operations and root ownership", async () => {
  const f = fixture();
  const box = await f.client.create(), calls = [];
  for (const op of ["mkdir", "chmod", "move", "remove"]) box._box.files[op] = async (...args) => calls.push([op, ...args]);
  await box.fs.createFolder("a", "0755");
  await box.fs.moveFiles("a", "b");
  await box.fs.setFilePermissions("b", { owner: "user", group: "test", mode: "600" });
  await box.fs.deleteFile("b", true);
  assert.deepEqual(calls, [["mkdir", "a", { parents: true }], ["chmod", "a", 493], ["move", "a", "b", { overwrite: true }],
    ["chmod", "b", 384, { root: true }], ["remove", "b", { recursive: true }]]);
  assert.deepEqual(f.direct, { argv: ["chown", "-h", "--", "user:test", "b"], options: { root: true } });
});
test("file metadata and depth", async () => {
  const box = await fixture().client.create();
  const row = { name: "test", type: "file", size: 1, mode: 420, modified: "now" };
  box._box.files.stat = async () => row;
  box._box.files.list = async path => [path === "/workspace" ? { ...row, type: "dir" } : row];
  assert.equal((await box.fs.getFileDetails("test")).permissions, "644");
  assert.equal((await box.fs.listFiles(".", { depth: 2 }))[1].path, "/workspace/test/test");
  await assert.rejects(box.fs.listFiles(".", { depth: 0 }), Failure);
});
test("file queries use separate arguments", async () => {
  const f = fixture(), { fs } = await f.client.create();
  f.output = { out: "[]" };
  await fs.findFiles("dir", "x; y");
  assert.equal(f.starts[0].options.timeout, 300);
  await fs.searchFiles("dir", "*.py", 1.1);
  assert.equal(f.starts[1].options.timeout, 2);
  await fs.replaceInFiles(["a b"], "$(pwd)", "foo");
  assert.match(f.starts[2].argv[3], /os\.replace\(tmp, p\)/);
  assert.deepEqual(f.starts[2].argv.slice(-4), ["replace", "$(pwd)", "foo", "a b"]);
});
for (const blocked of [true, false, undefined]) {
  test("internet setting " + blocked, async () => {
    const f = fixture();
    const { git } = await f.client.create({ networkBlockAll: blocked });
    const clone = () => git.clone("https://example.org/repo", "src", "main", undefined, undefined, undefined, false, 2);
    if (blocked !== false) {
      await assert.rejects(clone(), /no internet access/);
      await assert.rejects(git.pull("src"), Failure);
      await assert.rejects(git.push("src"), Failure);
      assert.equal(f.starts.length, 0);
    } else {
      await clone();
      assert.equal(f.starts[0].options.timeout, 1800);
      assert.deepEqual(f.starts[0].argv.slice(-7), ["--branch", "main", "--depth", "2", "--", "https://example.org/repo", "src"]);
      await git.pull("src");
      await git.push("src", undefined, undefined, "main", "origin", true);
      assert.deepEqual(f.starts[2].argv.slice(-4), ["push", "--set-upstream", "origin", "main"]);
    }
  });
}
test("git refuses secrets before launch", async () => {
  const f = fixture(), { git } = await f.client.create({ networkBlockAll: false });
  await assert.rejects(git.clone("https://test-token@example.org/repo", "src"), Failure);
  await assert.rejects(git.pull("src", "me", "test-token"), Failure);
  await assert.rejects(git.setConfig("credential.helper", "test-token"), Failure);
  assert.equal(f.starts.length, 0);
});
test("git credentials appear only in the single command environment", async t => {
  const client = new Example({ apiKey: key }), calls = [];
  const token = "test+safe/only!", remote = "https://example.org:8443/repo";
  t.mock.method(globalThis, "fetch", async (url, req) => {
    const path = new URL(url).pathname, body = req.body && JSON.parse(req.body);
    calls.push({ url, headers: Object.fromEntries(new Headers(req.headers)), body });
    if (path === "/api/config") return Response.json({ features: ["command_env", "commands", "modes"], sizes });
    if (path === "/v1/sandboxes/sbx_source")
      return Response.json({ id: "sbx_source", name: "sbx_source", state: "running", size: "small", mode: "standby", idle_minutes: 15, internet: true });
    if (path.endsWith("/commands")) return Response.json({ state: "running", user: "gaara", command_id: body.command_id });
    const out = Buffer.from(remote + "\n");
    return Response.json({ state: "finished", user: "gaara", exit_code: 0, end_reason: "exited",
      stdout: out.toString("base64"), stderr: "", next_stdout: out.length, next_stderr: 0 });
  });
  const box = await client.get("sbx_source");
  await box.git.clone(remote, "src", undefined, undefined, undefined, token);
  await box.git.push("src", "writer", token, "main", "other");
  await box.git.pull("src", "reader", token);
  const bodies = calls.map(c => c.body).filter(b => b?.command);
  assert.equal(bodies.length, 5);
  assert.deepEqual(bodies[1].command.slice(-5), ["remote", "get-url", "--push", "--all", "other"]);
  assert.deepEqual(bodies[3].command.slice(-3), ["remote", "get-url", "origin"]);
  for (const [index, user] of [[0, "git"], [2, "writer"], [4, "reader"]]) {
    const env = bodies[index].env;
    assert.equal(env.CPU_GIT_HOST, "example.org:8443");
    assert.equal(env.CPU_GIT_USER, user);
    assert.equal(env.GIT_TRACE_REDACT, "1");
    assert.ok(env.CPU_GIT_PASSWORD === token);
    delete env.CPU_GIT_PASSWORD;
  }
  assert.ok(!(JSON.stringify(calls) + inspect(box) + inspect(box.git)).includes(token));
});
test("git validates credentials and HTTPS before sending a token", async () => {
  const f = fixture([]), { git } = await f.client.create({ networkBlockAll: false });
  await assert.rejects(git.push("src", undefined, "test-token"), /command_env/);
  f.features.push("command_env");
  for (const invalid of ["", "a\0", "a\r", "a\n"]) {
    await assert.rejects(git.pull("src", invalid, "p"), /password/);
    await assert.rejects(git.pull("src", "u", invalid), /password/);
  }
  await assert.rejects(git.pull("src", "u"), /password/);
  await assert.rejects(git.clone("https://user:pass@example.org/r", "src"), /Pass username and password/);
  await assert.rejects(git.dangerouslyAuthenticate("u", "test-token"), Failure);
  assert.equal(f.starts.length, 0);
  for (const out of ["http://example.org", "ssh://example.org", "https://example.org:bad/r",
    "https://a%40b/r", "https://a/r\nhttps://b/r", "https://a/r?key=1"]) {
    f.output = { out };
    await assert.rejects(git.push("src", "u", "test-token"), Failure);
  }
  assert.ok(!JSON.stringify(f.starts).includes("test-token"));
});
test("git keeps transport errors private", async () => {
  const f = fixture(["command_env"]), box = await f.client.create({ networkBlockAll: false });
  box._box.commands.start = async () => { throw new GaaraError("invalid_request", "test-token"); };
  await assert.rejects(box.git.clone("https://example.org/repo", "src", undefined, undefined, "u", "test-token"),
    error => error instanceof Failure && !inspect(error).includes("test-token"));
});
test("git helper answers only the matching host and never stores credentials", async t => {
  const f = fixture(["command_env"]), { git } = await f.client.create({ networkBlockAll: false });
  const token = "test/%+ $()", host = "example.org:8443";
  await git.clone("https://" + host + "/repo", "src", undefined, undefined, undefined, token);
  const { argv, options } = f.starts[0];
  assert.deepEqual(argv.slice(0, 6), ["env", "GIT_TERMINAL_PROMPT=0", "git", "-c", "credential.helper=", "-c"]);
  const cwd = await mkdtemp(join(tmpdir(), "cpu-git-"));
  t.after(() => rm(cwd, { recursive: true, force: true }));
  const env = { HOME: cwd, PATH: process.env.PATH, GIT_CONFIG_NOSYSTEM: "1", GIT_CONFIG_GLOBAL: "/dev/null", ...options.env };
  const credential = (action, input) => spawnSync(argv[0], [...argv.slice(1, 3), "-c", "credential.helper=store",
    ...argv.slice(3, 7), "credential", action], { cwd, env, input, encoding: "utf8", timeout: 5000 });
  const result = credential("fill", "protocol=https\nhost=" + host + "\n\n");
  assert.equal(result.status, 0);
  assert.ok(result.stdout.includes("username=git\npassword=" + token + "\n"));
  for (const [protocol, other] of [["http", host], ["https", "redirect.example.org:8443"],
    ["https", "example.org:443"], ["https", "example.org"]]) {
    const bad = credential("fill", "protocol=" + protocol + "\nhost=" + other + "\n\n");
    assert.ok(bad.status > 0);
    assert.ok(!(bad.stdout + bad.stderr).includes(token));
  }
  const approved = credential("approve", result.stdout);
  assert.equal(approved.status, 0);
  assert.ok(!approved.stdout && !approved.stderr);
  assert.deepEqual(await readdir(cwd), []);
});
test("git redacts diagnostic text, error inspection and stack", async () => {
  const f = fixture(["command_env"]), { git } = await f.client.create({ networkBlockAll: false });
  const token = "t+/ok!en";
  const forms = [token, "t%2b%2fok%21en", encodeURIComponent(token), encodeURIComponent(token).replace("!", "%21"),
    Buffer.from("u:" + token).toString("base64")];
  f.output = { code: 128, err: "denied " + forms.join(" ") };
  await assert.rejects(git.clone("https://example.org/r", "src", undefined, undefined, "u", token), error => {
    assert.ok(error instanceof Failure && error.message.includes("denied"));
    const text = String(error) + inspect(error) + error.stack + inspect(git);
    assert.ok(forms.every(value => !text.includes(value)));
    return true;
  });
});
test("git diagnostics and limits", async () => {
  const f = fixture(), { git } = await f.client.create();
  f.output = { code: 1, err: "x".repeat(1200) + " https://a:test-token@example.org/r?token=test-token branch not found" };
  await assert.rejects(git.status("src", 4.2), e => /branch not found/.test(e.message) &&
    !e.message.includes("test-token") && e.message.length < 1070);
  assert.equal(f.starts[0].options.timeout, 5);
});
test("git repository examples", async () => {
  const f = fixture(), { git } = await f.client.create();
  await git.init("src", false, "main");
  await git.add("src", ["file"]);
  await git.commit("src", "msg", "a", "a@example.org");
  await git.createBranch("src", "work");
  await git.checkoutBranch("src", "work");
  await git.checkoutBranch("src", "main");
  await git.deleteBranch("src", "work");
  await git.configureUser("a", "a@example.org", "local", "src");
  await git.reset("src", "mixed", "HEAD", ["file"]);
  await git.restore("src", ["file"]);
  f.output = { out: "main\nwork\n" };
  assert.deepEqual((await git.branches("src")).branches, ["main", "work"]);
  f.output = { out: "## main...origin/main [ahead 2, behind 1]\0R  new\0old\0" };
  const status = await git.status("src");
  assert.deepEqual([status.ahead, status.behind, status.fileStatus[0].extra], [2, 1, "old"]);
});
test("desktop examples", async t => {
  const box = await fixture().client.create(), ui = box.computerUse, events = [];
  const image = { data: Buffer.from("frame"), format: "png", width: 16, height: 16, screen_width: 16, screen_height: 16 };
  box._box.desktop = { async screenshot() { return image; }, async windows() { return { windows: ["editor"] }; } };
  for (const action of ["click", "move", "drag", "scroll", "type", "key", "double_click"])
    box._box.desktop[action] = async (...args) => events.push([action, ...args]);
  await assert.rejects(ui.getStatus(), Failure);
  assert.ok((await ui.start()).message);
  assert.equal((await ui.screenshot.takeFullScreen()).width, 16);
  assert.equal((await ui.display.getInfo()).primaryDisplay.height, 16);
  assert.equal((await ui.display.getWindows()).windows[0].title, "editor");
  await ui.mouse.click(3, 2, "left", true);
  await ui.mouse.move(1, 3);
  await ui.mouse.drag(1, 2, 3, 4);
  await ui.mouse.scroll(3, 2, "up", 2);
  await ui.keyboard.type("hello");
  await ui.keyboard.press("l", ["ctrl"]);
  await ui.keyboard.hotkey("ctrl+s");
  assert.deepEqual(events[0], ["double_click", image, 3, 2, "left"]);
  assert.deepEqual(events[3], ["scroll", image, 3, 2, 0, -2]);
  assert.deepEqual(events[5], ["key", "ctrl+l"]);
  const warn = t.mock.method(process, "emitWarning", () => {});
  await ui.stop();
  assert.match(warn.mock.calls[0].arguments[0], /no extra charge/);
  assert.equal((await ui.getStatus()).status, "active");
  await assert.rejects(ui.screenshot.takeFullScreen(true), Failure);
  await assert.rejects(ui.mouse.down(), Failure);
  box._box.desktop.screenshot = async () => { throw new Error("offline"); };
  await assert.rejects(ui.getStatus(), Failure);
});
test("typing with a delay sends each line ending once", async () => {
  const box = await fixture().client.create(), sent = [];
  box._box.desktop = { async type(text) { sent.push(text); } };
  for (const [text, steps] of [["a\r\nb", ["a", "\r\n", "b"]], ["\n\r\u{1f600}\r\n\n", ["\n", "\r", "\u{1f600}", "\r\n", "\n"]], ["", []]]) {
    sent.length = 0;
    await box.computerUse.keyboard.type(text, 20);
    assert.deepEqual(sent, steps);
  }
});
test("unsupported services", async () => {
  const box = await fixture().client.create();
  for (const name of ["getPreviewLink", "createSshAccess", "resize"]) await assert.rejects(box[name](), Failure);
});

test("no command_env means no command and no fallback", async () => {
  const f = fixture(["env"]), box = await f.client.create();
  const env = { A: "private" };
  for (const operation of [() => box.process.executeCommand("true", undefined, env),
    () => box.process.codeRun("1", { env }), () => box.process.createPty({ envs: env })]) {
    await assert.rejects(operation(), e => e.code === "not_supported" && /command_env/.test(e.message));
  }
  assert.equal(f.starts.length, 0);
  await box.git.init("src");
  assert.deepEqual(f.starts[0].argv.slice(0, 3), ["env", "GIT_TERMINAL_PROMPT=0", "git"]);
});

test("update VM variables", async () => {
  const f = fixture(), box = await f.client.create();
  await assert.rejects(box.updateEnv({ VAR: "value" }), /updateEnv/);
  f.features.push("env");
  box._box.setEnv = async (...args) => {
    assert.equal(args.length, 1);
    const [{ set: env, unset }] = args;
    assert.deepEqual(Object.keys(env), ["VAR"]);
    assert.deepEqual(unset, ["OLD"]);
    return ["VAR"];
  };
  await box.updateEnv({ VAR: "value" }, { unset: ["VAR", "OLD"] });
  await assert.rejects(box.updateEnv({}, { unset: ["HOME"] }), Failure);
  box._box.setEnv = async () => { throw new GaaraError("invalid_request", "private"); };
  await assert.rejects(box.updateEnv({ VAR: "private" }), e => !e.message.includes("private"));
});

test("serialize client and unavailable services without secrets", () => {
  const c = new Example({ apiKey: key });
  assert.equal(JSON.stringify(c), "{}");
  assert.equal(JSON.stringify(c.volume), "{}");
});
test("running log snapshot returns without waiting for command completion", { timeout: 1500 }, async () => {
  const f = fixture(), p = (await f.client.create()).process;
  await p.createSession("s");
  const job = await p.executeSessionCommand("s", { command: "read input", runAsync: true });
  const handle = f.handles.get(job.cmdId);
  handle.wait = async () => assert.fail("wait called on running command");
  const chunks = ["Hel", "lo", "\n", ""];
  handle.read = async options => {
    assert.deepEqual(options, { wait: 0 });
    return { stdout: Buffer.from(chunks.shift()), stderr: Buffer.alloc(0), state: "running" };
  };
  const logs = await p.getSessionCommandLogs("s", job.cmdId);
  assert.equal(logs.output, "Hello\n");
  assert.equal(logs.exitCode, undefined);
  assert.equal(chunks.length, 0);
  handle.finish();
});
test("session logs retain output after stop or timeout", async () => {
  for (const reason of ["stopped", "time_limit", "vm_paused_no_credit", "vm_deleted"]) {
    const f = fixture(), p = (await f.client.create()).process;
    await p.createSession("s");
    f.output = { out: "π", err: "warn", code: 1, reason };
    await assert.rejects(p.executeSessionCommand("s", { command: "true" }), Failure);
    const job = await p.executeSessionCommand("s", { command: "true", runAsync: true });
    const handle = f.handles.get(job.cmdId);
    handle.finish();
    assert.equal((await p.getSessionCommandLogs("s", job.cmdId)).output, "πwarn");
    let out = "", err = "";
    await p.getSessionCommandLogs("s", job.cmdId, s => { out += s; }, s => { err += s; });
    assert.deepEqual([out, err], ["π", "warn"]);
  }
});

test("label filter requires a string value", async () => {
  const f = fixture(["labels"]);
  await assert.rejects(list(f.client.list({ labels: { team: null } })), Failure);
  assert.equal(f.lists, 0);
});

test("session readers warn and deliver retained logs after overflow", async t => {
  const warn = t.mock.method(process, "emitWarning", () => {});
  const f = fixture(), p = (await f.client.create()).process;
  await p.createSession("s");
  f.output = { skipped: 3, out: "tail" };
  await assert.rejects(p.executeSessionCommand("s", { command: "true" }), /truncated/);
  const job = await p.executeSessionCommand("s", { command: "true", runAsync: true });
  f.handles.get(job.cmdId).finish();
  assert.equal((await p.getSessionCommandLogs("s", job.cmdId)).output, "tail");
  let out = "";
  await p.getSessionCommandLogs("s", job.cmdId, chunk => { out += chunk; }, () => {});
  assert.equal(out, "tail");
  assert.equal(warn.mock.calls.length, 2);
  assert.match(warn.mock.calls[0].arguments[0], /Older command output/);
});

function copyTransport(t) {
  const snapshot = { id: "snap_1", source_id: "source", source_name: "source", name: "base",
    size: "default", disk_gb: 50, bytes_used: 45, created_at: "2026-12-28T12:00:00Z" };
  const source = { id: "source", name: "source", state: "running", internet: true, size: "default",
    mode: "standby", idle_minutes: 15, labels: { "gaara.sh/code-language": "javascript", other: "local" } };
  const f = { calls: [], source, internet: false, features: ["modes", "snapshot", "labels", "fork", "lifetime"] };
  t.mock.method(globalThis, "fetch", async (url, req) => {
    const path = new URL(url).pathname, method = req.method;
    const body = req.body ? JSON.parse(req.body) : {};
    f.calls.push({ method, path, body });
    if (path === "/api/config") return Response.json({ features: f.features, sizes }, { status: f.unreadable ? 500 : 200 });
    if (path === "/v1/sandboxes" && method === "GET") return Response.json({ sandboxes: [source, ...(f.child ? [f.child] : [])] });
    if (path === "/v1/snapshots") return Response.json({ snapshots: [snapshot] });
    if (path.startsWith("/v1/snapshots/")) return Response.json(method === "DELETE" ? { ok: true } : snapshot);
    if (path === "/v1/sandboxes/source/snapshots") return Response.json(snapshot);
    if (path === "/v1/sandboxes/source") return Response.json(source);
    if (method === "DELETE" && f.keep) return Response.json({ ok: false });
    if (method === "DELETE") { f.child = undefined; return Response.json({ ok: true }); }
    if (method === "POST") {
      f.child = { ...body, name: "copy", size: "default", mode: "standby", idle_minutes: 15, id: "child",
        internet: f.internet, state: "running", labels: body.labels ?? {}, expires_at: source.expires_at,
        ...(body.from_snapshot ? { from_snapshot_id: body.from_snapshot } : { forked_from: source.id }) };
    }
    if (method === "POST") f.change?.(f.child);
    if (path.endsWith("/labels")) f.child.labels = body.labels;
    return Response.json(f.child);
  });
  f.client = new Example({ apiKey: key });
  f.posts = () => f.calls.filter(c => c.method === "POST");
  return f;
}
test("snapshot management and refusal of memory and image builds", async t => {
  const f = copyTransport(t), client = f.client, source = await client.get("source");
  await source.createSnapshot("base");
  const snap = await client.snapshot.get("base");
  assert.equal(snap.name, "base");
  assert.equal((await client.snapshot.list({ sourceSandboxId: "source" })).total, 1);
  assert.equal((await client.snapshot.list(2, 1)).items.length, 0);
  await client.snapshot.delete(snap);
  await assert.rejects(source.createSnapshot("ram", 60, true), /memory/);
  await assert.rejects(client.snapshot.activate(snap), /activation/);
  await assert.rejects(client.snapshot.create({}), /image/);
  await assert.rejects(client.create({ snapshot: "base", resources: { cpu: 8 } }), /resources/);
  assert.equal(f.posts().length, 1);
});
test("snapshot restore omits internet in the HTTP body even after opening an online VM", async t => {
  const f = copyTransport(t), client = f.client;
  assert.equal((await client.get("source")).networkBlockAll, false);
  for (const online of [true, false]) {
    f.internet = online;
    const box = await client.create({ snapshot: "base", resources: { cpu: 1 } });
    const { body } = f.posts().at(-1);
    assert.equal(Object.hasOwn(body, "internet"), false);
    assert.equal(body.from_snapshot, "snap_1");
    assert.equal(body.size, "default");
    assert.equal(box.networkBlockAll, !online);
    assert.equal(box.id, f.child.id);
    await box.delete();
  }
});
test("offline snapshot requires explicit confirmation and deletes only once", async t => {
  const f = copyTransport(t);
  f.change = child => { delete child.internet; };
  const restore = () => f.client.create({ snapshot: "base", networkBlockAll: true });
  await assert.rejects(restore(), e => e.sandbox_id === "child" && /internet.*child/.test(e.message));
  assert.equal(f.child, undefined);
  f.change = undefined;
  assert.equal((await restore()).networkBlockAll, true);
  assert.equal(f.child.internet, false);
  assert.equal(f.calls.filter(c => c.method === "DELETE").length, 1);
  const ordinary = fixture();
  ordinary.onCreate = raw => { delete raw.info.internet; };
  assert.equal((await ordinary.client.create({ networkBlockAll: true })).networkBlockAll, undefined);
});
test("snapshot restore rejects mismatched internet and deletes exactly once", async t => {
  const f = copyTransport(t);
  for (const online of [true, false]) {
    f.internet = online;
    await assert.rejects(f.client.create({ snapshot: "base", networkBlockAll: online }), e =>
      e.sandbox_id === "child" && /internet.*child/.test(e.message) && !/may still exist/.test(e.message));
    assert.equal(f.child, undefined);
  }
  assert.equal(f.calls.filter(c => c.method === "DELETE").length, 2);
});
test("fork reads fresh source, checks internet, restores language and preserves limits", async t => {
  const f = copyTransport(t), source = await f.client.get("source");
  f.source.expires_at = new Date(Date.now() + 300000).toISOString();
  f.source.idle_timeout = 1200;
  for (const value of [false, undefined]) {
    f.source.internet = value;
    f.internet = true;
    await assert.rejects(source.fork(), e => /internet/.test(e.message) && !/may still exist/.test(e.message));
    assert.equal(Object.hasOwn(f.posts().at(-1).body, "internet"), false);
    assert.equal(f.child, undefined);
    f.internet = false;
    const child = await source.fork({ name: "copy" });
    assert.equal(child.networkBlockAll, true);
    const { body } = f.posts().at(-1);
    assert.ok(body.timeout > 290 && body.timeout <= 300);
    assert.equal(body.idle_timeout, 1200);
    assert.deepEqual(f.child.labels, { "gaara.sh/module": "cpu", "gaara.sh/code-language": "javascript" });
    assert.equal(child.language, "javascript");
    await child.delete();
  }
  f.source.internet = true;
  await assert.rejects(source.fork(), /internet/);
  f.internet = true;
  const copy = await source.fork();
  assert.equal(Object.hasOwn(f.posts().at(-1).body, "internet"), false);
  assert.equal(copy.networkBlockAll, false);
});
test("fork inherits exact network rules without sending any override", async t => {
  const f = copyTransport(t), source = await f.client.get("source");
  const allow = ["*.example.org", "203.0.113.0/24"];
  f.source.network = { mode: "allow", allow };
  f.internet = true;
  const mismatches = [undefined, { mode: "open", allow: [] }, { mode: "allow", allow: allow.slice(1) },
    { mode: "allow", allow: [...allow, "extra.example.org"] }, { mode: "allow" }];
  for (const policy of mismatches) {
    f.change = child => { if (policy) child.network = policy; };
    await assert.rejects(source.fork(), e => e.sandbox_id === "child" && /network rules.*child/.test(e.message));
    assert.equal(f.child, undefined);
  }
  assert.equal(f.calls.filter(c => c.method === "DELETE").length, mismatches.length);
  f.change = child => { child.network = { mode: "allow", allow: [...allow].reverse() }; };
  const copy = await source.fork();
  assert.equal(copy.id, f.child.id);
  for (const { body } of f.posts()) {
    assert.equal(Object.hasOwn(body, "internet"), false);
    assert.equal(Object.hasOwn(body, "network"), false);
  }
});
test("snapshot and fork features absent prevent requests", async t => {
  const f = copyTransport(t), box = await f.client.get("source");
  f.unreadable = true;
  await assert.rejects(box.fork(), e => e.code === "server_error");
  f.unreadable = false;
  f.features = [];
  await assert.rejects(box.fork(), /fork/);
  await assert.rejects(f.client.create({ snapshot: "base" }), /snapshot/);
  await assert.rejects(box.createSnapshot("base"), /Snapshot/);
  assert.equal(f.posts().length, 0);
});

test("silent and continuous logs never long-poll or follow forever", async () => {
  const f = fixture(), p = (await f.client.create()).process;
  await p.createSession("s");
  const job = await p.executeSessionCommand("s", { command: "read input", runAsync: true });
  const h = f.handles.get(job.cmdId);
  let calls = 0;
  const data = Buffer.alloc(1 << 20, 65);
  h.read = async ({ wait }) => {
    assert.equal(wait, 0);
    assert.ok(++calls <= 9);
    const chunk = calls === 1 ? Buffer.alloc(0) : data;
    return { stdout: chunk, stderr: chunk, state: "running" };
  };
  assert.equal((await p.getSessionCommandLogs("s", job.cmdId)).output, "");
  assert.equal((await p.getSessionCommandLogs("s", job.cmdId)).output.length, 16 << 20);
  assert.equal(calls, 9);
  h.finish();
});
test("unknown network and language remain unknown on a fork from an untagged VM", async t => {
  const f = copyTransport(t);
  delete f.source.labels;
  delete f.source.internet;
  const box = await f.client.get("source");
  assert.equal(box.networkBlockAll, undefined);
  await assert.rejects(box.git.clone("https://example.invalid/repo", "repo"), /no internet/);
  const child = await box.fork();
  assert.deepEqual(f.child.labels, { "gaara.sh/module": "cpu" });
  assert.equal(child.language, undefined);
  await assert.rejects(child.process.codeRun("1"), /language/);
  assert.equal((await f.client.get(child.id)).language, undefined);
});
test("snapshot accepts a larger disk but requires exact CPU and memory", async t => {
  const f = copyTransport(t);
  f.change = child => { child.disk_gb = 55; };
  const box = await f.client.create({ snapshot: "base" });
  assert.equal(box.disk, 55);
  for (const values of [{ disk_gb: 49 }, { vcpu: 6 }, { memory_mb: 16384 }]) {
    f.change = child => Object.assign(child, values);
    await assert.rejects(f.client.create({ snapshot: "base" }), /CPU size/);
    assert.equal(f.child, undefined);
  }
  f.keep = true;
  await assert.rejects(f.client.create({ snapshot: "base" }), e =>
    e.sandbox_id === "child" && /Sandbox child may still exist/.test(e.message));
});
test("copy errors identify the VM on unconfirmed source and failed deletion", async t => {
  const f = copyTransport(t), source = await f.client.get("source");
  f.change = child => { delete child.forked_from; };
  const identified = e => e.sandbox_id === "child" && e.message.includes("child");
  await assert.rejects(source.fork(), identified);
  assert.equal(f.calls.filter(c => c.method === "DELETE").length, 0);
  f.keep = true;
  await assert.rejects(f.client.create({ snapshot: "base", networkBlockAll: false }), identified);
  assert.equal(f.calls.filter(c => c.method === "DELETE").length, 1);
});
test("copy errors identify the VM on startup timeout", async () => {
  const f = fixture(["fork", "snapshot"]), source = await f.client.create();
  const timeout = async () => { throw Object.assign(new GaaraError("timeout", "Timed out"), { sandbox_id: "sbx_copy" }); };
  source._box.fork = timeout;
  f.client._api.snapshots = { get: async () => ({ size: "small", id: "snap_0", diskGb: 40 }) };
  f.client._api.create = timeout;
  const identified = e => e.sandbox_id === "sbx_copy" && e.message.includes("Sandbox sbx_copy may still exist");
  await assert.rejects(source.fork(), identified);
  await assert.rejects(f.client.create({ snapshot: "base" }), identified);
});

// A Small with 25 GB, asked over HTTP. The app says 25 only to this key and a package that knows two modes.
// Last in this file: real connections leave timers behind, and cases above replace the clock and the timers.
async function smallDisk(t, stated, resources) {
  const orders = [], deleted = [];
  const server = createServer(async (req, res) => {
    const known = req.headers.authorization === "Bearer " + key && (req.headers["gaara-knows"] ?? "").includes("two-modes");
    const rows = [{ ...sizes[1], disk_gb: known ? 25 : 40 }, { ...sizes[0], disk_gb: 50 }];
    let text = "", answer = { ok: true };
    for await (const chunk of req) text += chunk;
    if (req.url === "/api/config") {
      answer = { features: ["commands", "modes"], size: "small", sizes: rows.map(({ disk_gb, ...row }) => stated ? { ...row, disk_gb } : row) };
    } else if (req.method === "POST") {
      const order = JSON.parse(text);
      orders.push(order.size ?? null);
      answer = { ...order, ...rows.find(row => row.size === (order.size ?? "small")), id: "sbx_1", name: "notes", state: "running" };
    } else if (req.method === "DELETE") deleted.push(req.url);
    else res.statusCode = 404;
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify(answer));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const before = process.env.GAARA_URL;
  process.env.GAARA_URL = "http://127.0.0.1:" + server.address().port;
  t.after(() => {
    if (before === undefined) delete process.env.GAARA_URL; else process.env.GAARA_URL = before;
    server.closeAllConnections();
    server.close();
  });
  const box = await new Example(new Settings({ apiKey: key })).create({ resources }).catch(error => error);
  return [box instanceof Error ? box.message : box.disk, orders, deleted];
}
test("small disk: a Small with 25 GB is kept", async t => {
  assert.deepEqual(await smallDisk(t, true), [25, [null], []]);
});
test("small disk: a Small with 25 GB is kept when the config names no disk", async t => {
  assert.deepEqual(await smallDisk(t, false), [25, [null], []]);
});
test("small disk: 30 GB is a Medium", async t => {
  assert.deepEqual(await smallDisk(t, true, { disk: 30 }), [50, ["default"], []]);
});
test("small disk: 30 GB is a Medium when the config names no disk", async t => {
  assert.deepEqual(await smallDisk(t, false, { disk: 30 }), [50, ["default"], []]);
});
