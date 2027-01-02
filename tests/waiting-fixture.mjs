// Every case of test_waiting.py in one process, on a clock that runs SPEED times as fast.
import { syncBuiltinESMExports } from "node:module";
import timers from "node:timers/promises";
import { Gaara } from "../typescript/index.js";
import { Client } from "../typescript/cpu.js";

if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(process.env.GAARA_URL) || process.env.GAARA_API_KEY !== "fake-waiting-key") {
  throw new Error("Run this fixture through test_waiting.py.");
}
const speed = Number(process.env.SPEED);
const now = performance.now.bind(performance), timer = globalThis.setTimeout;
const began = now();
Object.defineProperty(performance, "now", { value: () => (now() - began) * speed });
// Only the limits of requests, also of a last try with less than 20 seconds. Shorter timers belong to the connection itself.
globalThis.setTimeout = (act, ms, ...rest) => timer(act, ms >= 5000 ? ms / speed : ms, ...rest);
const pause = timers.setTimeout;
timers.setTimeout = (ms, ...rest) => pause(ms / speed, ...rest);
syncBuiltinESMExports();

const client = new Gaara();
const box = await client.get("sbx_1");
const file = new TextEncoder().encode("data");
const acts = {
  get: () => client.get("sbx_get"), list: () => client.list(), create: () => client.create("create"),
  wake: () => box.wake(), start: () => box.start(), run: () => box.run("true"),
  background: () => box.commands.start("true"), stop: () => box.commands.attach("job.1").stop(),
  read: () => box.files.read("read"), write: () => box.files.write("write", "data"), slow: () => box.files.read("slow"),
  extend: () => box.extend(600), snapshot: () => box.snapshot("kept"), fork: () => box.fork({ name: "copy" }),
  restore: () => client.create("copy", { fromSnapshot: "base" }),
  desktop: () => box.desktop.windows(), settings: () => client.supports("env"),
  cpu: () => new Client().create({}, { timeout: 30 }),
};
console.log(JSON.stringify(Object.fromEntries(await Promise.all(process.argv.slice(2).map(async name => {
  const start = performance.now();
  let error = null;
  try { await acts[name](); } catch (cause) { error = [cause.code ?? cause.name, cause.message]; }
  return [name, [error, (performance.now() - start) / 1000]];
})))));
