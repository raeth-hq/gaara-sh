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
const timeout = scenario === "short" ? 1 : 60;

// Advance elapsed time without actually spending a minute on the budget test.
Math.random = () => 0.01;
if (scenario === "budget") {
  const now = performance.now.bind(performance);
  let elapsed = 0;
  Object.defineProperty(performance, "now", { value: () => now() + elapsed });
  timers.setTimeout = async ms => { elapsed += ms; };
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
  console.log(JSON.stringify({ error: error.name === "AbortError" ? "aborted" : error.code,
    delay: error.retry_after ?? null }));
}
