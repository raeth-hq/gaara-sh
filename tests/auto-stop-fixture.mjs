// Runs the cases of test_auto_stop.py and prints one result for each.
import { Gaara } from "../typescript/index.js";
import { Client } from "../typescript/cpu.js";

if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(process.env.GAARA_URL) || process.env.GAARA_API_KEY !== "fake-auto-stop-key") {
  throw new Error("Run this fixture through test_auto_stop.py.");
}
const client = new Gaara(), cpu = new Client();
const box = name => client.get("sbx_" + name);
const option = value => value === "absent" ? {} : { autoStop: value };
const failed = async promise => {
  try { await promise; } catch (e) { return [e.code, e.message]; }
  throw new Error("This must fail.");
};
const create = async (value, more) => ({ auto_stop: (await client.create("demo", { ...option(value), ...more })).autoStop ?? null });
const cpuCreate = async more => ({ id: (await cpu.create({ name: "demo", ...more })).id });
const about = ["extended_by", "cut_to_end", "started", "repeated", "message"];
const calls = {
  create, timed: value => create(value, { timeout: 600 }), restore: value => create(value, { fromSnapshot: "base" }),
  variables: value => create(value, { env: { WORD: "hunter22" } }),
  fork: async value => ({ auto_stop: (await (await box("source")).fork({ name: "copy", ...option(value) })).autoStop ?? null }),
  extend: async (name, seconds) => {
    const one = await box(name), result = await one.extend(seconds);
    return { result: Object.fromEntries(about.map(key => [key, result[key]])), left: about.filter(key => key in one.info), stops_in: one.stopsIn };
  },
  start: async name => { const one = await box(name); return { state: (await one.start()).state, now: one.state }; },
  times: async name => {
    const one = await box(name);
    return { run_until: one.runUntil ?? null, pause_reason: one.pauseReason ?? null,
      auto_stop: one.autoStop ?? null, stops_at: one.stopsAt ?? null, stops_in: one.stopsIn ?? null,
      stopped_at: one.stoppedAt ?? null, ends_at: one.endsAt ?? null, ends_in: one.endsIn ?? null };
  },
  job: async (name, wait) => {
    const one = await box(name), command = await one.commands.start("id");
    const first = Buffer.from((await command.read({ wait })).stdout).toString();
    const errors = [await failed(command.read({ wait })), await failed(command.wait())];
    await one.start();
    return { first, errors, after: (await command.wait()).exit_code };
  },
  run: async name => (await box(name)).run("id"),
  cpu_create: () => cpuCreate(), cpu_limit: () => cpuCreate({ ttlMinutes: 10 }), cpu_pause: () => cpuCreate({ autoStopInterval: 7 }),
  cpu_restore: () => cpuCreate({ snapshot: "base" }), cpu_variables: () => cpuCreate({ envVars: { WORD: "hunter22" } }),
  cpu_fork: async () => ({ id: (await (await cpu.get("sbx_source")).fork({ name: "copy" })).id }),
  cpu_start: async name => {
    const one = await cpu.get("sbx_" + name), before = one.state;
    await one.start();
    return { before, after: one.state };
  },
  cpu_error: async name => {
    try { await (await cpu.get("sbx_" + name)).start(); } catch (e) { return { type: e.name, code: e.code }; }
  },
};
const results = [];
for (const [call, ...args] of JSON.parse(process.argv[2])) {
  try { results.push(await calls[call](...args)); } catch (error) {
    results.push({ code: error.code ?? error.stack, message: error.message });
  }
}
process.stdout.write(JSON.stringify(results), () => process.exit());
