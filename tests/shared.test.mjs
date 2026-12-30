// These Python files hold cases for both packages. Here they run against the TypeScript one.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { text } from "node:stream/consumers";
import test from "node:test";
import { fileURLToPath } from "node:url";

for (const name of ["busy", "files", "snapshots"]) {
  test("shared cases: " + name, async () => {
    const child = spawn("python3", [fileURLToPath(new URL("test_" + name + ".py", import.meta.url))], {
      stdio: ["ignore", "ignore", "pipe"], env: { ...process.env, GAARA_TEST_NODE: process.execPath },
    });
    const [[code], report] = await Promise.all([once(child, "close"), text(child.stderr)]);
    assert.equal(code, 0, report);
  });
}
