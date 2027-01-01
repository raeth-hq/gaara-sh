// One isolated invocation per case in test_busy.py.
import { Gaara } from "../typescript/index.js";
import { Client } from "../typescript/cpu.js";
import timers from "node:timers/promises";
import { syncBuiltinESMExports } from "node:module";

if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(process.env.GAARA_URL) || process.env.GAARA_API_KEY !== "fake-busy-key") {
  throw new Error("Run this fixture through test_busy.py.");
}
const [operation, scenario] = process.argv.slice(2);
const cpu = operation.startsWith("cpu");
const client = cpu ? new Client({ requestTimeout: scenario === "config" ? 1 : undefined }) : new Gaara();
const controller = new AbortController();
const { signal } = controller;
const timeout = { short: 1, patient: 300 }[scenario] ?? 60;
const late = ["starting", "patient", "gone"].includes(scenario);

// The longest time that one request may take.
let longest = 0;
if (late) {
  const timer = globalThis.setTimeout;
  globalThis.setTimeout = (act, ms, ...rest) => {
    longest = Math.max(longest, ms);
    return timer(act, ms, ...rest);
  };
}

// Advance elapsed time without actually spending a minute on the budget test.
Math.random = () => 0.01;
if (scenario === "budget" || late) {
  const now = performance.now.bind(performance);
  let elapsed = 0;
  Object.defineProperty(performance, "now", { value: () => now() + elapsed });
  timers.setTimeout = async ms => { elapsed += ms === 1000 ? 10000 : ms; }; // Few looks at a sandbox that starts.
  syncBuiltinESMExports();
} else if (scenario === "abort") {
  const send = globalThis.fetch;
  globalThis.fetch = async (...args) => {
    const result = await send(...args);
    if (result.status === 429) setTimeout(() => controller.abort(), 50);
    return result;
  };
}

try {
  let box;
  if (operation.endsWith("fork")) {
    const source = await client.get("sbx_source");
    box = cpu ? await source.fork({ signal }, timeout) : await source.fork({ signal });
  } else if (operation === "snapshot") {
    box = await (await client.get("sbx_source")).snapshot("before");
  } else if (cpu) {
    box = await client.create(operation === "cpu-restore" ? { snapshot: "base" } : {}, { signal, timeout });
  } else {
    box = await client.create(operation === "restore" ? { fromSnapshot: "base", signal } : { signal });
  }
  console.log(JSON.stringify({ id: box.id }));
} catch (error) {
  if (["plan", "minute", "hour"].includes(scenario)) {
    console.log(JSON.stringify({ error: error.code, message: error.message, kind: error.name,
      reason: error.reason, window: error.window, limit: error.limit, delay: error.retry_after }));
  } else if (late) console.log(JSON.stringify({ error: error.code, id: error.sandbox_id, message: error.message, brief: longest <= 60000 }));
  else console.log(JSON.stringify({ error: error.name === "AbortError" ? "aborted" : error.code,
    delay: error.retry_after ?? null }));
}
