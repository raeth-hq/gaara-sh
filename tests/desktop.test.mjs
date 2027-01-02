// Both packages use this loopback server and must send the same requests, in order.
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

const png = "iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAAD0lEQVR4nGNg+M+AQDg5AOk9C/VHBrBmAAAAAElFTkSuQmCC";
const small = "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAD0lEQVR4nGNg+M8AQhAKABvyA/1tVLjHAAAAAElFTkSuQmCC";
const picture = { width: 4, height: 3, screen_width: 8, screen_height: 6, format: "png", data: png };
const privateText = "test-only-private";
const options = { format: "png", max_width: 1280, max_height: 720 };
const coords = { x: 3, y: 2, width: 4, height: 3 };

async function exercise() {
  const url = process.env.GAARA_URL;
  assert.equal(new URL(url).hostname, "127.0.0.1");
  const client = new Gaara({ apiKey: "fake", url });
  const desktop = (await client.get("sbx_1")).desktop;
  const error = (request, code, lost) => assert.rejects(request, e => e instanceof GaaraError &&
    e.code === code && !e.message.includes(privateText) && (!lost || /may have happened/.test(e.message)));
  const first = await desktop.screenshot();
  assert.equal(first.data.toString("base64"), png);
  const second = await desktop.screenshot({ max_width: 2, max_height: 2 });
  assert.equal(second.width, 2);
  assert.equal(first.screen_width, 8);
  await desktop.click(first, 3, 2);
  await desktop.double_click(second, 1, 0, "right");
  await desktop.move(first, 3, 2);
  await desktop.drag(first, [0, 1], [3, 2]);
  await desktop.scroll(first, 3, 2, -1, 2);
  await desktop.type("雪".repeat(10000));
  const result = await desktop.key("ctrl+l", {});
  await desktop.click(result.picture, 3, 2, "middle");
  assert.deepEqual(await desktop.windows(), { windows: ["Editor", "雪"] });
  await desktop.open_url(url);
  for (const bad of [desktop.click(undefined, 1, 1), desktop.click({ ...first }, 1, 1),
    desktop.click(second, 2, 1), desktop.move(first, -1, 0), desktop.drag(first, [0, 1], [4, 2]),
    desktop.scroll(first, 0, 0, 1.1, 0), desktop.type("x".repeat(10001)), desktop.open_url("file:///a"),
    desktop.screenshot({ max_width: 0 }), desktop.screenshot({ format: "gif" }),
    desktop.type("x", { quality: 5 }), desktop.key("ctrl+k", null), desktop.click(first, 3, 2, "left", []),
    desktop.screenshot(null)]) await error(bad, "invalid_request");
  for (const code of ["invalid_request", "desktop_busy", "server_error", "server_unreachable", "server_error", "timeout"]) {
    await error(desktop.type(privateText), code, code === "server_error" || code === "server_unreachable");
  }
  await error(desktop.screenshot(), "server_error");
  await assert.rejects(desktop.windows(), { code: "sandbox_busy", message: /This sandbox is busy/ });
  assert.deepEqual(await desktop.windows(), { windows: [] });
  await error(desktop.windows(), "server_error");
  await error(desktop.windows(), "server_error");
  await error(desktop.windows(), "not_supported");
}

async function fixture(t, python) {
  const home = mkdtempSync(join(tmpdir(), "gaara-sh-desktop-"));
  let configs = 0, posts = 0, start;
  const clickAttempts = [];
  const server = createServer(async (req, res) => {
    const send = (body, status = 200) => res.writeHead(status).end(JSON.stringify(body));
    if (req.url === "/api/config") {
      assert.ok(!req.headers.authorization);
      return send({ features: ++configs === 24 ? [] : ["desktop"] });
    }
    assert.ok(req.headers.authorization === "Bearer fake");
    if (req.url === "/v1/sandboxes/sbx_1") return send({ id: "sbx_1", state: "running" });
    assert.equal(req.method, "POST");
    assert.equal(req.url, "/v1/sandboxes/sbx_1/desktop/actions");
    const body = JSON.parse(await text(req));
    if (body.action === "click" && body.button === "left") {
      assert.deepEqual(body, { action: "click", ...coords, button: "left" });
      clickAttempts.push(performance.now());
      if (clickAttempts.length <= 2) {
        const busy = clickAttempts.length === 1;
        res.setHeader("Retry-After", "0.1");
        return send({ code: busy ? "sandbox_busy" : "not_ready", retry_after: 180 }, busy ? 409 : 503);
      }
    }
    const n = ++posts;
    if (n === 1) {
      start = performance.now();
      assert.deepEqual(body, { action: "screenshot", ...options });
      return send({ code: "desktop_starting", retry_after_ms: 120 }, 503);
    }
    if (n === 2) assert.ok(performance.now() - start >= 110);
    if (n >= 14 && n <= 19) {
      assert.ok(body.action === "type" && body.text === privateText);
      if (n === 17) return res.destroy();
      if (n === 18) return res.end("{" + privateText);
      const code = ({ 14: "invalid_request", 15: "desktop_busy", 16: "new_code", 19: "desktop_starting" })[n];
      return send({ code, retry_after_ms: 180000, error: privateText }, 400);
    }
    if (n === 20) return send({ picture: { ...picture, data: png + "!" } });
    if (n === 21) return send({ code: "sandbox_busy", retry_after: 180 }, 409);
    if (n >= 22) {
      assert.deepEqual(body, { action: "windows" });
      return send([{}, { windows: null }, { windows: ["Editor", { id: 1 }] }][n - 22]);
    }
    if (n === 9) assert.ok(body.action === "type" && body.text === "雪".repeat(10000));
    else assert.deepEqual(body, ({
      2: { action: "screenshot", ...options },
      3: { action: "screenshot", format: "png", max_width: 2, max_height: 2 },
      4: { action: "click", ...coords, button: "left" },
      5: { action: "double_click", x: 1, y: 0, width: 2, height: 2, button: "right" },
      6: { action: "move", ...coords },
      7: { action: "drag", from: [0, 1], to: [3, 2], width: 4, height: 3 },
      8: { action: "scroll", ...coords, dx: -1, dy: 2 },
      10: { action: "key", keys: "ctrl+l", picture: options },
      11: { action: "click", ...coords, button: "middle" },
      12: { action: "windows" },
      13: { action: "open_url", url },
    })[n]);
    if (n === 2 || n === 10) return send({ picture });
    if (n === 3) return send({ picture: { ...picture, width: 2, height: 2, data: small } });
    if (n === 12) return send({ windows: ["Editor", "雪"] });
    send({ ok: true });
  });
  t.after(() => {
    server.close();
    server.closeAllConnections();
    rmSync(home, { recursive: true, force: true });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const url = "http://127.0.0.1:" + server.address().port;
  assert.equal(new URL(url).hostname, "127.0.0.1");
  const program = python ? "python3" : process.execPath;
  const file = python ? new URL("desktop_fixture.py", import.meta.url) : import.meta.url;
  const child = spawn(program, [fileURLToPath(file), "exercise"], { cwd: home, timeout: 8000,
    env: { GAARA_URL: url, HOME: home, PATH: process.env.PATH, PYTHONDONTWRITEBYTECODE: "1" } });
  const [[code], stdout, stderr] = await Promise.all([once(child, "close"), text(child.stdout), text(child.stderr)]);
  assert.ok(!(stdout + stderr).includes(privateText));
  assert.equal(code, 0, stderr);
  assert.equal(clickAttempts.length, 3);
  assert.ok(clickAttempts[1] - clickAttempts[0] >= 90 && clickAttempts[2] - clickAttempts[1] >= 90);
  assert.equal(posts, 24);
  assert.equal(configs, 24);
}

if (process.argv[2] === "exercise") await exercise();
else {
  test("JavaScript desktop actions, privacy, bounds and no replay", t => fixture(t, false));
  test("Python desktop actions, privacy, bounds and no replay", t => fixture(t, true));
}
