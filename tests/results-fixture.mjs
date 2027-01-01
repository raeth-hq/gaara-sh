// Runs the cases of test_results.py and prints one result for each.
import { Gaara } from "../typescript/index.js";
import { Client } from "../typescript/cpu.js";
import { tmpdir } from "node:os";
import { join } from "node:path";

if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(process.env.GAARA_URL) || process.env.GAARA_API_KEY !== "fake-results-key") {
  throw new Error("Run this fixture through test_results.py.");
}
const client = new Gaara(), cpu = new Client();
const env = { COLOR: "blue" };
const box = name => client.get("sbx_" + name);
const text = bytes => Buffer.from(bytes).toString();
async function read(job) {
  const first = await job.read();
  await job.stop(); // The command is over, so this sends nothing.
  await job.read().catch(e => { if (e.code !== "outcome_unknown") throw e; });
  try { return await job.wait(); } catch (e) { e.output = text(first.stdout); throw e; }
}
const calls = {
  run: async name => (await box(name)).run("id"),
  run_env: async name => (await box(name)).run("id", { env }),
  run_root: async name => (await box(name)).run("id", { root: true }),
  start: async name => (await box(name)).commands.start("id"),
  start_env: async name => (await box(name)).commands.start("id", { env }),
  start_input: async name => (await box(name)).commands.start("id", { stdin: true, env }),
  read: async name => read(await (await box(name)).commands.start("id")),
  attach: async name => read((await box(name)).commands.attach("job.1")),
  write: async name => (await (await box(name)).commands.start("id", { stdin: true })).write("x"),
  list: async name => (await box(name)).files.list(),
  mkdir: async name => (await box(name)).files.mkdir("a"),
  remove: async name => (await box(name)).files.remove("a"),
  upload: async name => (await box(name)).files.upload(Buffer.from("abc"), "a"),
  download: async name => (await box(name)).files.download("a", join(tmpdir(), "gaara-results-none", "a")),
  read_bytes: async name => (await box(name)).files.readBytes("a"),
  delete: async name => (await box(name)).delete(),
  cpu: async name => (await cpu.get("sbx_" + name)).process.executeCommand("id"),
  cpu_env: async name => (await cpu.get("sbx_" + name)).process.executeCommand("id", undefined, env),
  create: async (name, value) => await box("source") && client.create(name, { gaaraSignIn: value }),
  restore: async (name, value) => await box("source") && client.create(name, { gaaraSignIn: value, fromSnapshot: "base" }),
  fork: async (name, value) => (await box("source")).fork({ name, gaaraSignIn: value }),
};
const results = [];
for (const [call, ...args] of JSON.parse(process.argv[2])) {
  try {
    const value = await calls[call](...args.map(x => x === "nothing" ? undefined : x));
    results.push(value?.info ? { value: value.id, sign_in: value.info.gaara_sign_in ?? null } : { value: value ?? null });
  } catch (error) {
    results.push({ type: error.name, code: error.code, message: error.message, command_id: error.command_id,
      sandbox_id: error.sandbox_id, output: error.output ?? null });
  }
}
process.stdout.write(JSON.stringify(results), () => process.exit());
