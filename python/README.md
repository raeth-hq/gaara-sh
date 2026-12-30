# Gaara for Python

Run commands and work with files in a [Gaara](https://gaara.sh) sandbox.
Requires Python 3.9 or newer.

```sh
pip install gaara-sh
```

Create an API key in the [Gaara dashboard](https://app.gaara.sh) and set
`GAARA_API_KEY` in your environment. Keep the key out of your code.

## Run a command

If a busy server asks you to retry within 20 seconds, the SDK retries sandbox creation and copies for up to one minute or until your request deadline, whichever comes first.

A running sandbox costs credit. Run each example separately. Pausing preserves
files. Deleting a sandbox removes its files.

```python
from gaara_sh import Gaara, GaaraError
box = Gaara().create()
try:
    box.files.write("note.txt", "hello from Gaara")
    print(box.files.read("note.txt"))
    print(box.run(["wc", "-c", "note.txt"])["stdout"], end="")
    box.pause()
except GaaraError as error:
    print(error.code, error.message)
    raise
finally:
    box.delete()
```

For SDK errors, check `error.code`. If creation fails and `error.sandbox_id`
is set, use that ID to check the sandbox. If the reply was lost, check the
dashboard before retrying. A command that exits with a nonzero status returns
its exit code in the result.

## Stream a longer command

If start raises not_supported, use run for commands of up to 30 seconds.

```python
import sys
from gaara_sh import Gaara
box = Gaara().create()
try:
    job = box.commands.start("echo first && sleep 1 && echo second")
    for chunk in job:
        sys.stdout.buffer.write(chunk["stdout"])
        sys.stderr.buffer.write(chunk["stderr"])
        sys.stdout.buffer.flush()
    print("Exit code", job.wait()["exit_code"])
finally:
    box.delete()
```

## Input and terminal

Use a terminal for interactive programs. For a pipe, start the command with
`stdin=True` and call `job.close_input()` after the last write.

```python
from gaara_sh import Gaara

box = Gaara().create()
try:
    job = box.commands.start('read -r name && echo "Hello, $name"', pty=(80, 24))
    job.resize(100, 30)
    job.write("Ada\n")
    for chunk in job:
        print(chunk["stdout"].decode(), end="")
finally:
    box.delete()
```

## Files and folders

```python
from gaara_sh import Gaara

box = Gaara().create()
try:
    box.files.mkdir("notes")
    box.files.write("notes/first.txt", "hello")
    box.files.move("notes/first.txt", "notes/intro.txt")
    for entry in box.files.list("notes"):
        print(entry.name, entry.size)
finally:
    box.delete()
```

## Environment variables

Set a variable for the sandbox, then override it for one command.

```python
from gaara_sh import Gaara

box = Gaara().create(env={"COLOR": "blue"})
try:
    print(box.run("printenv COLOR", env={"COLOR": "red"})["stdout"], end="")
    print(box.run("printenv COLOR")["stdout"], end="")
    box.set_env(unset=["COLOR"])
finally:
    box.delete()
```

## Labels

Setting labels replaces the entire set. Keep secrets out of labels.

```python
from gaara_sh import Gaara

client = Gaara()
box = client.create(labels={"task": "build"})
try:
    box.set_labels({"task": "test"})
    for match in client.list(labels={"task": "test"}):
        print(match.id)
finally:
    box.delete()
```

## Time limits

Limits are in seconds. The sandbox is deleted when the first limit expires.

```python
from gaara_sh import Gaara

box = Gaara().create(timeout=600, idle_timeout=120)
try:
    box.set_lifetime(timeout=900)
    print(box.expires_at)
finally:
    box.delete()
```

## Snapshots and copies

A copy contains all files, including saved conversations from Codex and Claude Code, and starts signed out.
Environment variables are copied too. Check for passwords and keys before copying.

```python
from contextlib import ExitStack
from gaara_sh import Gaara

client = Gaara()
with ExitStack() as cleanup:
    box = client.create()
    cleanup.callback(box.delete)
    saved = box.snapshot()
    cleanup.callback(saved.delete)
    copy = client.create(from_snapshot=saved.id)
    cleanup.callback(copy.delete)
    print(saved.internet, copy.id)
```

To copy a sandbox directly, use `fork()`. Omit `internet` to inherit the source setting.

```python
from gaara_sh import Gaara

box = Gaara().create()
try:
    copy = box.fork(internet=False)
    try:
        print(copy.id)
    finally:
        copy.delete()
finally:
    box.delete()
```

## The gaara command inside a sandbox

The `gaara` command inside a new sandbox can be signed in for that sandbox. Programs in there can then
open more sandboxes, and those cost money too. Turn this off for code you don't trust:

```python
from gaara_sh import Gaara

box = Gaara().create(gaara_sign_in=False)
try:
    print(box.run("id")["stdout"], end="")
finally:
    box.delete()
```

`fork()` takes the same option. If it stays unclear whether the command is signed in, the new sandbox
is deleted and you get an error.

## When a command has no result

`output_lost` means that a command ran, but its output couldn't be delivered. `outcome_unknown` means
that it may have run and nobody knows how it ended. Check the sandbox before you run it again.
`error.command_id` is the ID of that command.

## CPU sandboxes

```python
from gaara_sh.cpu import Client

box = Client().create()
try:
    result = box.process.exec("echo hello")
    print(result.result)
finally:
    box.delete()
```

`target` and `auto_archive_interval` have no effect and give a warning. Gaara chooses the location.

By default, a positive `auto_stop_interval` pauses the sandbox after that many idle minutes. Calling `stop()` on an ephemeral sandbox you created with this client deletes it.

For a private Git repository, use an HTTPS URL and pass a username and a password or token. Gaara passes the token to that git command as an environment variable. Use a token with access to only this repository and a short expiry date.

The CPU client does not support custom images, volumes, resizing, preview links, SSH tokens or snapshots with memory. Calls that request a memory snapshot raise `GaaraSandboxError` with the code `not_supported`. A custom image name fails validation.

## Workspaces and environments

An API key belongs to one workspace. If your workspace has several
environments, choose one by its name:

```python
from gaara_sh import Gaara

client = Gaara(environment="dev")
for box in client.list():
    print(box.id)
```

Without the option, the client uses `GAARA_ENVIRONMENT`. Without both, its
lists show the whole workspace, and new sandboxes go to the default
environment. A sandbox ID works in every environment you can see.

The error `environment_not_found` means that the workspace has no environment
with this name. If you choose one but environments aren't available for your
account yet, every call ends with `not_supported`.

## Changes in 0.2.4

- `standby` without idle minutes now waits 5 quiet minutes before it pauses. Before, it was 10.
- `create(idle_minutes=20)` works without a mode and means `standby`.
- `gaara_sign_in=False` for `create()` and `fork()`. See
  [The gaara command inside a sandbox](#the-gaara-command-inside-a-sandbox).
- New error codes `output_lost` and `outcome_unknown`, and `error.command_id`. See
  [When a command has no result](#when-a-command-has-no-result). Before, it could look as if the
  command had never started.
- If the server of a sandbox doesn't answer, `delete()` can return `"deletion": "waiting"`. The sandbox
  is off your list, and its files are deleted when the server is back.
- `gaara_sh.__version__` is the version you have installed.

## Changes in 0.2.3

- Choose an environment of your workspace. See
  [Workspaces and environments](#workspaces-and-environments).
- If an API key isn't allowed to do something, the error has the code
  `key_no_right` and says so.

### Harbor

- Tasks with a separate verifier now run: the tests get a VM of their own when the agent's work is done.
- A task with a separate verifier uses two VMs, one after the other. Both cost money while they run.
- While a command runs, new logs, artifacts and test output come to your computer about once a minute, into the same folders of the trial.
- If a VM is lost, the error says why, as far as Gaara knows it, and until when logs are saved and where. Such a trial has no score.

New option:

| Option | What it does |
|---|---|
| `--ek ignore_disk=true` | Starts a task that asks for more disk than any VM has. If it really needs more, it fails with a full disk. |

## Changes in 0.2.2

Harbor tasks run on Gaara VMs. Each trial gets a VM of its own, and the VM is deleted when the trial ends.

This part needs Python 3.12 or newer and Harbor 0.32. The rest of the package still works from Python 3.9.

```sh
uv venv --python 3.12
uv pip install "harbor==0.32.0" gaara-sh
```

Set `GAARA_API_KEY` and run a task. Put the folder of your task in place of `PATH/TO/TASK`. The agent `oracle` runs the solution that comes with the task, without an AI model.

```sh
.venv/bin/harbor run -p PATH/TO/TASK -a oracle -e gaara_sh.harbor:Gaara -n 1
```

Harbor runs on your computer. Keep your computer on and online until the run ends.

## Changes in 0.2.1

- A single file can now be larger than 500 MB, as long as the VM has room.
- Ctrl-C during a copy no longer leaves a temporary folder in the VM or a partial file on your computer.
- In Python, a file that changes while it is being uploaded now ends the upload with an error.
- In JavaScript, a copy that you stop with Ctrl-C now ends with the new error code `interrupted`.
- Nothing in your code has to change.

[Documentation](https://docs.gaara.sh)
