// Line-oriented adapter for the same file cases as the Python package.
import { createHash } from "node:crypto";
import { createReadStream, readFileSync } from "node:fs";
import { createInterface } from "node:readline";
import { Gaara } from "../typescript/index.js";

const box = await new Gaara().get("sbx_1");
for await (const line of createInterface({ input: process.stdin })) {
  const { method, args, opts, input } = JSON.parse(line);
  try {
    if (input === "stream") args[0] = createReadStream(args[0]);
    if (input === "bytes") args[0] = new Uint8Array(readFileSync(args[0]));
    if (input === "buffer") args[0] = readFileSync(args[0]);
    let result = await box.files[method](...args, opts);
    if (method === "readBytes") result = { bytes: result.length, sha256: createHash("sha256").update(result).digest("hex") };
    console.log(JSON.stringify({ result: result ?? null }));
  } catch (e) {
    console.log(JSON.stringify({ error: e.code, message: e.message }));
  }
}
