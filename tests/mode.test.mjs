// Both packages must send the same pause settings and reconcile lost answers.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { text } from "node:stream/consumers";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { Gaara, GaaraError } from "../typescript/index.js";

const gone = "Instant is no longer available. Your sandbox uses Standby and pauses after 5 quiet minutes.";

async function exercise() {
  assert.equal(new URL(process.env.GAARA_URL).hostname, "127.0.0.1");
  const warnings = [];
  process.on("warning", w => { if (w.name === "Warning") warnings.push(w.message); });
  const client = new Gaara();
  const fails = (promise, code, check = () => true) => assert.rejects(promise, error =>
    error instanceof GaaraError && error.code === code && check(error));
  const plain = await client.create("plain");
  assert.equal(plain.mode, undefined);
  for (const options of [{ mode: "unknown" }, { idleMinutes: 0 }, { idleMinutes: 1441 }, { mode: "always", idleMinutes: 5 },
    { mode: "instant", idleMinutes: 5 }, { mode: "standby", idle_minutes: 10 }]) {
    await fails(client.create("bad", options), "invalid_request");
  }
  await fails(client.create("bad", { mode: "unknown" }), "invalid_request", e => e.message === "Choose a mode: standby or always-on.");
  for (const n of [true, "20", 0, 1441, 1.5, NaN, Infinity]) {
    await fails(plain.setMode("standby", n), "invalid_request");
  }
  await fails(client.create("off", { mode: "standby" }), "not_supported");
  await fails(client.create("off", { idleMinutes: 7 }), "not_supported");
  await fails(plain.setMode(undefined, 7), "invalid_request");
  await fails(plain.setMode("always-on"), "not_supported");
  await fails(client.create("limited", { mode: "standby" }), "not_supported");
  await fails(client.create("conflict", { mode: "always" }), "server_error",
    e => e.sandbox_id === "sbx_1" && /conflict.*instant/.test(e.message));
  const box = await client.create("demo", "small", { mode: "standby", idleMinutes: 20 });
  assert.equal(box.mode, "standby");
  assert.equal(box.idleMinutes, 20);
  const quiet = await client.create("quiet", { idleMinutes: 7 });
  assert.deepEqual([quiet.mode, quiet.idleMinutes], ["standby", 7]);
  assert.equal((await box.setMode("always")).mode, "always-on");
  assert.equal(box.idleMinutes, undefined);
  assert.equal(box.state, "frozen");
  await box.setMode("standby");
  assert.equal(box.mode, "standby");
  assert.equal(box.idleMinutes, 5);
  await fails(box.setMode("always-on"), "server_error", e => /standby.*\(5 min/.test(e.message));
  assert.equal(box.mode, "standby");
  await box.setMode("standby", 1);
  await box.setMode("standby", 1440);
  assert.equal(box.idleMinutes, 1440);
  await fails(client.create("lost", { mode: "standby", idleMinutes: 20 }), "server_unreachable",
    e => /may have been created.*client\.list\(\)/.test(e.message));
  for (const message of ["Pause mode is chosen when a sandbox is created.",
    "This server cannot change when a sandbox pauses.", "This server doesn't support that pause mode."]) {
    await fails(box.setMode("always-on"), "not_supported", e => e.message === message);
  }
  assert.deepEqual(warnings, []);
  // Whoever still asks for instant gets standby with 5 minutes and one warning.
  await box.setMode("instant");
  assert.deepEqual([box.mode, box.idleMinutes], ["standby", 5]);
  const old = await client.create("old", { mode: "instant" });
  assert.deepEqual([old.mode, old.idleMinutes], ["standby", 5]);
  assert.deepEqual(warnings, [gone, gone]);
  // A server can still answer it for a sandbox made before.
  const still = await client.create("still");
  assert.equal(still.mode, "instant");
  assert.equal((await client.get("sbx_1")).mode, "instant");
  await still.setMode("standby");
  assert.deepEqual([still.mode, still.idleMinutes], ["standby", 5]);
  assert.equal(warnings.length, 2);
}

async function fixture(t, python) {
  const home = mkdtempSync(join(tmpdir(), "gaara-sh-mode-"));
  const root = "/v1/sandboxes";
  let config = 0, creates = 0, patches = 0, reads = 0;
  const settings = [{ mode: "always-on" }, { mode: "standby", idle_minutes: 5 }, { mode: "always-on" },
    { mode: "standby", idle_minutes: 1 }, { mode: "standby", idle_minutes: 1440 }, ...Array(3).fill({ mode: "always-on" }),
    ...Array(2).fill({ mode: "standby", idle_minutes: 5 })];
  const box = { id: "sbx_1", state: "frozen", pause_modes: [] };
  let current;
  const server = createServer(async (req, res) => {
    const reply = (body, status = 200) => res.writeHead(status).end(JSON.stringify(body));
    if (req.url === "/api/config") {
      assert.equal(req.method, "GET");
      assert.ok(!req.headers.authorization);
      if (++config <= 3) return reply({});
      if (config === 4) return reply({ features: ["modes"], pause_modes: ["instant"] });
      if (config <= 8) return reply({ features: ["modes"] });
      return reply({ pause_modes: ["instant", "standby", "always-on"] });
    }
    assert.ok(req.headers.authorization === "Bearer local-fixture");
    if (req.url === root) {
      assert.equal(req.method, "POST");
      const body = JSON.parse(await text(req));
      const { auto_stop, ...rest } = body;
      assert.equal(auto_stop, "default");
      assert.deepEqual(rest, [{ name: "plain" }, { name: "conflict", mode: "always-on" },
        { name: "demo", size: "small", mode: "standby", idle_minutes: 20 },
        { name: "quiet", mode: "standby", idle_minutes: 7 }, { name: "lost", mode: "standby", idle_minutes: 20 },
        { name: "old", mode: "standby", idle_minutes: 5 }, { name: "still" }][creates++]);
      if (body.name === "lost") return res.destroy();
      if (body.name === "conflict") return reply({ ...box, name: body.name, mode: "instant" });
      if (body.name === "still") return reply(current = { ...box, name: body.name, mode: "instant" });
      return reply({ ...box, ...body });
    }
    assert.equal(req.url, root + "/sbx_1");
    if (req.method === "GET") {
      reads++;
      return reply(current);
    }
    assert.equal(req.method, "PATCH");
    const body = JSON.parse(await text(req));
    assert.deepEqual(body, settings[patches++]);
    if (patches === 6) return reply({ code: "not_supported", error: "Pause mode is chosen when a sandbox is created." }, 409);
    if (patches === 7) return reply({ code: "not_supported", error: "This server cannot change when a sandbox pauses." }, 422);
    if (patches === 8) return reply({ code: "not_supported", error: "local-fixture" }, 409);
    if (patches !== 3) current = { ...box, name: "demo", ...body };
    if (patches === 2 || patches === 3) return res.destroy();
    reply(current);
  });
  t.after(() => {
    server.close();
    server.closeAllConnections();
    rmSync(home, { recursive: true, force: true });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const url = "http://127.0.0.1:" + server.address().port;
  const file = python ? new URL("mode_fixture.py", import.meta.url) : import.meta.url;
  const child = spawn(python ? "python3" : process.execPath, [fileURLToPath(file), "exercise"], {
    cwd: home, timeout: 8000, env: { PATH: process.env.PATH, PYTHONDONTWRITEBYTECODE: "1", HOME: home,
      GAARA_URL: url, GAARA_API_KEY: "local-fixture" },
  });
  const [[code], stderr] = await Promise.all([once(child, "close"), text(child.stderr)]);
  assert.ok(!stderr.includes("local-fixture"));
  assert.equal(code, 0, stderr);
  assert.deepEqual({ creates, patches, reads, config }, { creates: 7, patches: 10, reads: 3, config: 19 });
}

if (process.argv[2] === "exercise") await exercise();
else {
  test("JavaScript validates modes and reads back lost PATCH replies", t => fixture(t, false));
  test("Python validates modes and reads back lost PATCH replies", t => fixture(t, true));
}
