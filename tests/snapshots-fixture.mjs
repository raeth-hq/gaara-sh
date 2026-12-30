import { createInterface } from "node:readline";
import { Gaara, Sandbox, Snapshot } from "../typescript/index.js";

const client = new Gaara();
const box = await client.get("sbx_source");
let saved;
async function call(op, args) {
  try {
    let value;
    if (op === "snapshot") value = saved = await box.snapshot(args.name);
    else if (op === "remove") value = await saved.delete();
    else if (op === "create") value = await client.create(args);
    else if (op === "fork") value = await box.fork(args);
    else value = await client.snapshots[op](args.reference);
    if (value instanceof Sandbox) value = value.info;
    if (op === "snapshot" && !(value instanceof Snapshot)) throw Error("Missing Snapshot");
    return { result: value ?? null };
  } catch (e) {
    return { error: e.code, message: e.message, limit: e.limit, max: e.max, sandboxId: e.sandbox_id };
  }
}
for await (const line of createInterface({ input: process.stdin })) {
  const { op, args, twice } = JSON.parse(line);
  console.log(JSON.stringify(twice ? await Promise.all([call(op, args), call(op, args)]) : await call(op, args)));
}
