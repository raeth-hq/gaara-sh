# Gaara for JavaScript and TypeScript

Run commands and work with files in a [Gaara](https://gaara.sh) sandbox.
Requires Node.js 20 or newer. TypeScript declarations are included.

```sh
npm install gaara-sh
```

The package is an ES module. In a CommonJS file, load it with
`const { Gaara } = await import("gaara-sh")` inside an async function.

Create an API key in the [Gaara dashboard](https://app.gaara.sh) and set
`GAARA_API_KEY` in your environment. Keep the key out of your code.

## Run a command

If a busy server asks you to retry within 20 seconds, the SDK retries sandbox creation and copies for up to 95 seconds or until your request deadline, whichever comes first.

Save any one example as `example.mjs` and run `node example.mjs`. A running
sandbox costs credit. Pausing preserves files. Deleting a sandbox removes its files.

```js
import { Gaara, GaaraError } from "gaara-sh";

const box = await new Gaara().create();
try {
  await box.files.write("note.txt", "hello from Gaara");
  console.log(await box.files.read("note.txt"));
  process.stdout.write((await box.run(["wc", "-c", "note.txt"])).stdout);
  await box.pause();
} catch (error) {
  if (error instanceof GaaraError) console.error(error.code, error.message);
  throw error;
} finally { await box.delete(); }
```

For SDK errors, check `error.code`. If creation fails and `error.sandbox_id`
is set, use that ID to check the sandbox. If the reply was lost, check the
dashboard before retrying. A command that exits with a nonzero status returns
its exit code in the result.

## Stream a longer command

If start raises not_supported, use run for commands of up to 30 seconds.

```js
import { Gaara } from "gaara-sh";
const box = await new Gaara().create();
try {
  const job = await box.commands.start("echo first && sleep 1 && echo second");
  for await (const chunk of job) {
    process.stdout.write(chunk.stdout);
    process.stderr.write(chunk.stderr);
  }
  console.log("Exit code", (await job.wait()).exit_code);
} finally {
  await box.delete();
}
```

## Input and terminal

Use a terminal for interactive programs. For a pipe, start the command with
`{ stdin: true }` and call `await job.closeInput()` after the last write.

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create();
try {
  const command = 'read -r name && echo "Hello, $name"';
  const job = await box.commands.start(command, { pty: { cols: 80, rows: 24 } });
  await job.resize(100, 30);
  await job.write("Ada\n");
  for await (const chunk of job) process.stdout.write(chunk.stdout);
} finally {
  await box.delete();
}
```

## Files and folders

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create();
try {
  await box.files.mkdir("notes");
  await box.files.write("notes/first.txt", "hello");
  await box.files.move("notes/first.txt", "notes/intro.txt");
  for (const entry of await box.files.list("notes")) console.log(entry.name, entry.size);
} finally {
  await box.delete();
}
```

## Environment variables

Set a variable for the sandbox, then override it for one command.

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create({ env: { COLOR: "blue" } });
try {
  process.stdout.write((await box.run("printenv COLOR", { env: { COLOR: "red" } })).stdout);
  process.stdout.write((await box.run("printenv COLOR")).stdout);
  await box.setEnv({ unset: ["COLOR"] });
} finally {
  await box.delete();
}
```

## Labels

Setting labels replaces the entire set. Keep secrets out of labels.

```js
import { Gaara } from "gaara-sh";

const client = new Gaara();
const box = await client.create({ labels: { task: "build" } });
try {
  await box.setLabels({ task: "test" });
  const matches = await client.list({ labels: { task: "test" } });
  for (const match of matches) console.log(match.id);
} finally {
  await box.delete();
}
```

## Time limits

Limits are in seconds. The sandbox is deleted when the first limit expires.

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create({ timeout: 600, idleTimeout: 120 });
try {
  await box.setLifetime({ timeout: 900 });
  console.log(box.expiresAt);
} finally {
  await box.delete();
}
```

## Auto-stop

A sandbox you create with this package can stop by itself. It keeps its files, and you can start it again. `autoStop` is the time
until then in seconds, from 60. `null` turns it off. If you leave it out, Gaara chooses.

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create({ autoStop: 7200 });
try {
  const { extended_by } = await box.extend(600);
  console.log(extended_by, box.stopsIn);
} finally {
  await box.delete();
}
```

`extend()` adds time. While the sandbox is stopped, other calls fail with `sandbox_stopped`. `start()`
starts it again with its own `autoStop`, and `extend()` starts it with the time you give. A running
sandbox costs money.

At `endsAt` the sandbox stops for good. It is then deleted with its files. No call moves this time.

## Snapshots and copies

A copy contains all files, including saved conversations from Codex and Claude Code, and starts signed out.
Environment variables are copied too. Check for passwords and keys before copying.

```js
import { Gaara } from "gaara-sh";

const client = new Gaara();
const box = await client.create();
try {
  const saved = await box.snapshot();
  try {
    const copy = await client.create({ fromSnapshot: saved.id });
    try { console.log(saved.internet, copy.id); }
    finally { await copy.delete(); }
  } finally { await saved.delete(); }
} finally { await box.delete(); }
```

To copy a sandbox directly, use `fork()`. Omit `internet` to inherit the source setting.

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create();
try {
  const copy = await box.fork({ internet: false });
  try { console.log(copy.id); }
  finally { await copy.delete(); }
} finally {
  await box.delete();
}
```

## The gaara command inside a sandbox

The `gaara` command inside a new sandbox can be signed in for that sandbox. Programs in there can then
open more sandboxes, and those cost money too. Turn this off for code you don't trust:

```js
import { Gaara } from "gaara-sh";

const box = await new Gaara().create({ gaaraSignIn: false });
try {
  process.stdout.write((await box.run("id")).stdout);
} finally {
  await box.delete();
}
```

`fork()` takes the same option. If it stays unclear whether the command is signed in, the new sandbox
is deleted and you get an error.

## When a command has no result

`output_lost` means that a command ran, but its output couldn't be delivered. `outcome_unknown` means
that it may have run and nobody knows how it ended. Check the sandbox before you run it again.
`error.command_id` is the ID of that command.

## CPU sandboxes

```js
import { Client } from "gaara-sh/cpu";

const box = await new Client().create();
try {
  const result = await box.process.executeCommand("echo hello");
  console.log(result.result);
} finally {
  await box.delete();
}
```

`target` and `autoArchiveInterval` have no effect and give a warning. Gaara chooses the location.

By default, a positive `autoStopInterval` pauses the sandbox after that many idle minutes. It is not the `autoStop` above, which is off here unless your account has a limit. Calling `stop()` on an ephemeral sandbox you created with this client deletes it.

For a private Git repository, use an HTTPS URL and pass a username and a password or token. Gaara passes the token to that git command as an environment variable. Use a token with access to only this repository and a short expiry date.

The CPU client does not support custom images, volumes, resizing, preview links, SSH tokens or snapshots with memory. Calls that request a memory snapshot throw `GaaraSandboxError` with the code `not_supported`. A custom image name fails validation.

## Workspaces and environments

An API key belongs to one workspace. If your workspace has several
environments, choose one by its name:

```js
import { Gaara } from "gaara-sh";

const client = new Gaara({ environment: "dev" });
for (const box of await client.list()) console.log(box.id);
```

Without the option, the client uses `GAARA_ENVIRONMENT`. Without both, its
lists show the whole workspace, and new sandboxes go to the default
environment. A sandbox ID works in every environment you can see.

The error `environment_not_found` means that the workspace has no environment
with this name. If you choose one but environments aren't available for your
account yet, every call ends with `not_supported`.

## Changes in 0.2.8

- A paused sandbox can take longer to wake. Requests now wait up to 95 seconds for an answer instead of 60.
  File transfers wait up to 95 seconds instead of 45, plus the time for the data. A limit that you set stays
  as it is.
- If starting, extending, a snapshot or a copy gets no answer, the SDK asks again with the same key until this
  time is over, so the work is done only once. Before, it stopped after three tries.
- If your account has no credit left, the error now shows what the service says. If the service gives no
  reason, it says that the sandbox ran out of credit or that you don't have enough credit to start it. The
  error codes stay the same.

## Changes in 0.2.7

- Check `runUntil` and `pauseReason` to see when a sandbox must pause and why it paused.
- The SDK waits for start limits within the request timeout. The CPU client raises `GaaraPlanRequiredError` if the server returns `plan_required`.

## Changes in 0.2.6

- `mode` takes `standby` or `always-on`. Code that still says `instant` keeps working: the sandbox uses Standby and pauses after 5 quiet minutes, and you get a warning.
- `autoStop` for `create()` and `fork()`: the sandbox stops after this time and keeps its files. New:
  `extend()`, `start()`, `stopsIn` and `endsAt`. See [Auto-stop](#auto-stop).
- If a sandbox stops while you wait for a command, you get `sandbox_stopped`. The command goes on after
  `start()`.
- Auto-stop is off for sandboxes from the CPU client, unless your account has a limit. `autoStopInterval`
  is still the pause.
- A sandbox from the CPU client without `resources` and without a snapshot now gets the usual size of
  your account, as with `new Gaara().create()`. Before, it always got the smallest size. A larger size costs
  more, so set `resources` if you want a certain one.
- If a new sandbox or a copy is still starting when the wait ends, you get `timeout` with
  `error.sandbox_id`. Get it later with this ID, don't create a second one.

## Changes in 0.2.4

- `standby` without idle minutes now waits 5 quiet minutes before it pauses. Before, it was 10.
- `create({ idleMinutes: 20 })` works without a mode and means `standby`.
- `gaaraSignIn: false` for `create()` and `fork()`. See
  [The gaara command inside a sandbox](#the-gaara-command-inside-a-sandbox).
- New error codes `output_lost` and `outcome_unknown`, and `error.command_id`. See
  [When a command has no result](#when-a-command-has-no-result). Before, it could look as if the
  command had never started.
- If the server of a sandbox doesn't answer, `delete()` can return `deletion: "waiting"`. The sandbox
  is off your list, and its files are deleted when the server is back.

## Changes in 0.2.3

- Choose an environment of your workspace. See
  [Workspaces and environments](#workspaces-and-environments).
- If an API key isn't allowed to do something, the error has the code
  `key_no_right` and says so.

## Changes in 0.2.2

No changes for JavaScript.

## Changes in 0.2.1

- A single file can now be larger than 500 MB, as long as the VM has room.
- Ctrl-C during a copy no longer leaves a temporary folder in the VM or a partial file on your computer.
- In Python, a file that changes while it is being uploaded now ends the upload with an error.
- In JavaScript, a copy that you stop with Ctrl-C now ends with the new error code `interrupted`.
- Nothing in your code has to change.

[Documentation](https://docs.gaara.sh)
