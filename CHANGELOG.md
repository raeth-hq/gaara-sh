# Changelog

Both packages have the same version number.

## 0.2.8

- A paused sandbox can take longer to wake. Requests now wait up to 95 seconds for an answer instead of 60, and file transfers up to 95 seconds instead of 45, plus the time for the data. A limit that you set stays as it is.
- If starting, extending, a snapshot or a copy gets no answer, the package asks again with the same key until this time is over, so the work is done only once. Before, it stopped after three tries.
- If your account has no credit left, the error shows what the service says. The error codes stay the same.

## 0.2.7

- A sandbox can stop by itself and keep its files: `auto_stop` in Python, `autoStop` in TypeScript, for `create()` and `fork()`. `extend()` adds time, and `start()` starts a stopped sandbox again.
- If a sandbox stops while you wait for a command, the error has the code `sandbox_stopped`. The command goes on after `start()`.
- See when a sandbox must pause and why it paused: `run_until` and `pause_reason` in Python, `runUntil` and `pauseReason` in TypeScript.
- `mode` takes `standby` or `always-on`. Code that still says `instant` gets a warning and uses `standby`.
- If you can't start another sandbox yet, creating and copying one waits within the time limit of the call.
- If a new sandbox is still starting when the wait ends, the error `timeout` has its ID in `sandbox_id`.
- CPU sandboxes: without `resources` you get the usual size of your account. Before, it was the smallest. A larger size costs more, so set `resources` if you want a certain one.
- CPU sandboxes: if your account needs a plan to start one, you get `GaaraPlanRequiredError`.
- Harbor: tasks with several services in a Docker Compose file run, as long as the services can share one network.
- Harbor: with the option `cache`, later trials of a task start from a snapshot with its images.
- Harbor: Docker asks `mirror.gcr.io` first for public images. `--ek docker_hub_mirror=false` turns it off.
- Harbor: a VM you keep with `--no-delete` pauses and stays for 24 hours.
- Python: `pip install "gaara-sh[harbor]"` also installs the version of Harbor that the package works with.

There were no versions 0.2.5 and 0.2.6. The notes in the packages name 0.2.6 for some of these changes.

## 0.2.4

- `standby` without idle minutes waits 5 quiet minutes before it pauses. Before, it was 10.
- Idle minutes without a mode mean `standby`.
- If a command has no result, the error says why with the new codes `output_lost` and `outcome_unknown`, and it has the ID of the command.
- If the server of a sandbox doesn't answer, deleting the sandbox can return `waiting`. The sandbox is off your list, and its files are deleted when the server is back.
- Create or copy a sandbox in which the `gaara` command isn't signed in: `gaara_sign_in=False` in Python, `gaaraSignIn: false` in TypeScript.
- Python: `gaara_sh.__version__` is the version you have installed.

## 0.2.3

- Choose an environment of your workspace.
- If an API key isn't allowed to do something, the error has the code `key_no_right` and says so.
- Harbor: tasks with a separate verifier run. The tests get a VM of their own when the agent's work is done.
- Harbor: while a command runs, new logs, artifacts and test output come to your computer about once a minute.
- Harbor: if a VM is lost, the error says why, as far as Gaara knows it.
- Harbor: `--ek ignore_disk=true` starts a task that asks for more disk than any VM has.

## 0.2.2

- Python: run Harbor tasks on Gaara VMs with `gaara_sh.harbor:Gaara`.
- A single file can be larger than 500 MB, as long as the VM has room.
- Ctrl-C during a copy leaves no temporary folder in the VM and no partial file on your computer.
- Python: a file that changes while it is being uploaded ends the upload with an error.
- TypeScript: a copy that you stop with Ctrl-C ends with the error code `interrupted`.

There was no version 0.2.1. The notes in the packages name it for the changes to file copies.

## 0.2.0

- Type into a running command and use a terminal.
- Make, list, move and delete files and folders, and copy them in both directions.
- Environment variables, labels and time limits for a sandbox.
- Snapshots, and copies of a sandbox.
- CPU sandboxes with `gaara_sh.cpu` and `gaara-sh/cpu`.
- If a busy server asks to wait a moment, creating and copying a sandbox try again by themselves.

## 0.1.0

- First version: create, list, pause and delete sandboxes, run commands, read their output while they run, and read and write files.
