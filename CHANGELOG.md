# Changelog

Both packages have the same version number.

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
