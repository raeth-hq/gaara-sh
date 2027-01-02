import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { once } from "node:events";
import { text } from "node:stream/consumers";
import { Gaara, GaaraError, formatPrice } from "../typescript/index.js";
import { told } from "../typescript/create-options.js";

// Shared HTTP steps: route, reply (fixture or object), status, Retry-After, repetitions.
const cases = JSON.parse(readFileSync(new URL("create-cases.json", import.meta.url)));
for (const [rate, expected] of cases.prices) assert.equal(formatPrice(rate), expected);
for (const rate of cases.invalidPrices) assert.throws(() => formatPrice(rate), RangeError);

const fixture = value => typeof value === "string" ? cases.fixtures[value] : value;
const camel = name => name.replace(/_(.)/g, (_, letter) => letter.toUpperCase());
const key = "fake-sdk-key";
const root = "/v1/sandboxes";
let scenario, requests, keys;
const server = createServer(async (req, res) => {
  const input = await text(req);
  const config = req.url === "/api/config";
  const route = config ? (req.headers.authorization ? "config" : "public config") :
    (req.method + " " + req.url.slice(root.length)).trim();
  const [, answer, status = 200, delay] = scenario.steps[requests.length] ?? [];
  requests.push(route);
  assert.equal(req.headers.authorization, route === "public config" ? undefined : "Bearer " + key);
  if (config) assert.equal(req.method, "GET");
  else assert.ok(req.url.startsWith(root));
  if (route === "POST") {
    const id = req.headers["idempotency-key"];
    assert.ok(id);
    keys.add(id);
  }
  if (route === "POST") assert.deepEqual(JSON.parse(input), { ...scenario.body, auto_stop: "default" });
  else if (route.endsWith("/exec")) {
    const { command_id, ...body } = JSON.parse(input);
    assert.deepEqual(body, scenario.body);
  } else assert.equal(input, "");
  if (answer === "cut") return res.destroy();
  if (status === 307) res.setHeader("Location", "/redirected");
  if (delay != null) res.setHeader("Retry-After", delay);
  res.writeHead(status).end(JSON.stringify(fixture(answer) ?? {}));
});

function check(box, expected) {
  assert.deepEqual(box.info, expected);
  for (const field of ["charged_since", "queue_position", "stop_reason", "can_restart",
    "expires_at", "idle_timeout", "idle_expires_at", "end_reason", "internet"]) {
    assert.equal(box[camel(field)], expected[field]);
    assert.throws(() => { box[camel(field)] = 1; }, TypeError);
  }
}

async function run(client, test) {
  if (test.op === "list") return (await client.list())[0];
  if (test.op === "get") return client.get("sbx_1");
  if (test.op === "run") return (await client.get("sbx_1")).run(test.command, test.options);
  return client.create(Object.fromEntries(Object.entries(test.options).map(([k, v]) => [camel(k), v])));
}

server.listen(0, "127.0.0.1");
await once(server, "listening");
try {
  const url = "http://127.0.0.1:" + server.address().port;
  const client = new Gaara({ apiKey: key, url });
  for (const test of cases.settings) {
    scenario = { ...test, steps: test.steps.flatMap(step => Array(step[4] ?? 1).fill(step)) };
    requests = [];
    keys = new Set();
    const promise = run(client, scenario);
    if (!scenario.code) check(await promise, fixture(scenario.result));
    else await assert.rejects(promise, error => {
      assert.ok(error instanceof GaaraError, scenario.case);
      assert.ok(!error.message.includes(key), scenario.case);
      assert.equal(error.code, scenario.code, scenario.case);
      for (const [k, v] of Object.entries(scenario.fields ?? {})) assert.equal(error[k], v);
      if (scenario.message) assert.equal(error.message, scenario.message, scenario.case);
      if (scenario.told !== undefined) assert.equal(!!error[told], scenario.told, scenario.case);
      for (const part of scenario.contains ?? []) assert.ok(error.message.includes(part), error.message);
      return true;
    });
    assert.deepEqual(requests, scenario.steps.map(step => step[0]), scenario.case);
    assert.ok(keys.size <= 1, scenario.case);
  }
} finally {
  server.close();
}
