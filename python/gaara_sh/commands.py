"""Short calls and resumable byte streams for sandbox commands."""

from __future__ import annotations

import base64
import binascii
import time
import uuid
from functools import partial
from typing import Any, Iterator, Optional, Union

from .client import _FALLBACK, _WAKING, GaaraError, _encode, _invalid, _unexpected, _valid_id
from . import _create_options, _input

_COLLECTION = "/commands"
_REASONS = ("exited", "time_limit", "stopped", "vm_deleted", "vm_paused_no_credit")
_CUT = "The command was cut off, and its result is unknown. Check the sandbox before you run it again."
_RESTS = "The sandbox stopped while the command ran. The command goes on when the sandbox starts again."
_Command = Union[str, list[str], tuple[str, ...]]


def _read_path(identifier, out, err, wait):
    return f"{_COLLECTION}/{identifier}?stdout={out}&stderr={err}&wait={wait}"


def _stop_path(identifier):
    return f"{_COLLECTION}/{identifier}/stop"


def _payload(command, timeout, root, maximum):
    if type(root) is not bool:
        raise _invalid("Use True or False for root.")
    if timeout is not None and (type(timeout) is not int or not 1 <= timeout <= maximum):
        raise _invalid(f"Timeout must be a whole number from 1 to {maximum} seconds.")
    argv = ["sh", "-c", command] if isinstance(command, str) else command
    if (not isinstance(argv, (list, tuple)) or not argv or not argv[0] or
            not all(isinstance(arg, str) and "\0" not in arg for arg in argv) or len(_encode(argv)) > 30000):
        raise _invalid("Invalid command or arguments over 30 KB.")
    body = {"command": list(argv), "command_id": str(uuid.uuid4())}
    if timeout is not None:
        body["timeout"] = timeout
    if root:
        body["root"] = True
    return body


def _retryable(error, method):
    if getattr(error, "retryable", None) is False:
        return False
    return (getattr(error, "network", False) or getattr(error, "retryable", False)
            or error.code in ("timeout", "server_unreachable")
            or (method == "GET" and error.code == "server_error"))


def _named(error, identifier):
    if error.command_id is None:
        error.command_id = identifier
    return error


def _call(invoke, method, path, body=None, *, poll=False):
    # Retry uncertain starts with the original ID and a snapshot of argv.
    stopping = path.endswith("/stop")
    until = time.monotonic() + 120 if stopping else None
    identifier = body["command_id"] if body else path.split("/")[2].split("?")[0]
    attempt = 0
    while True:
        try:
            deadline = min(until, time.monotonic() + _WAKING) if stopping else None
            return invoke(method, path, body, command=True, deadline=deadline, replay=not poll)
        except GaaraError as error:
            if error.code in ("output_lost", "outcome_unknown"):
                raise _named(error, identifier)
            if body and body.get("root") and error.code in ("invalid_request", "not_supported"):
                raise GaaraError(error.code, "The server refused this command with root access.") from None
            if path == "/exec" or not _retryable(error, method):
                raise
            if poll:
                # Retry one lost response at the same offsets, without sleeping.
                if not attempt and getattr(error, "network", False):
                    attempt += 1
                    continue
                raise
            if until is None:
                until = time.monotonic() + 120
            left = until - time.monotonic()
            if left > 0:
                delay = min(5, 0.25 * 2 ** attempt)
                time.sleep(min(left, delay) if stopping else delay)
                attempt += 1
                if not stopping or time.monotonic() < until:
                    continue
            raise _named(GaaraError(error.code, f"Lost connection. Command {identifier} may still be running "
                                                "and incurring charges."), identifier) from None


def _account(data):
    user = data.get("user", "root")
    if user not in ("gaara", "root"):
        raise _unexpected()
    return user


def _check_user(data, root, handle=None):
    if _account(data) != "root" and root:
        if handle and data.get("state") != "finished":
            handle.stop()
        raise GaaraError("not_supported", "The command did not run as root. Check for changes before retrying.")


def _decode(value):
    if not isinstance(value, str):
        raise _unexpected()
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise _unexpected() from None


class CommandHandle:
    def __init__(self, invoke, body, data=None):
        # Retain only the redaction flag. A later read or stop can fail too.
        self._invoke = partial(invoke, sensitive=True) if "env" in body else invoke
        self._id = body["command_id"]
        self._root = body.get("root", False)
        self.user = _account(data) if data is not None else None
        self._out = self._err = self._skipped = 0
        self._result = self._cut = None
        self._input = _input.Input(invoke, self._id, fresh=data is not None)

    @property
    def id(self) -> str:
        return self._id

    def write(self, value: Union[str, bytes, bytearray, memoryview]) -> None:
        self._input.write(value)

    def close_input(self) -> None:
        self._input.close()

    def resize(self, cols: int, rows: int) -> None:
        self._input.resize(cols, rows)

    def read(self, wait: int = 20) -> Optional[dict[str, Any]]:
        """Wait 0 to 20 whole seconds for output. Zero polls immediately, even if both streams are empty.

        Return None after the final response. If the command was cut off and its result is unknown, raise
        outcome_unknown after the last output. If the sandbox stopped meanwhile, raise sandbox_stopped.
        After start() you can read on.
        """
        if type(wait) is not int or not 0 <= wait <= 20:
            raise _invalid("Use a whole number from 0 to 20 for wait.")
        if self._result is not None:
            return None
        if self._cut:
            raise _named(GaaraError("outcome_unknown", _CUT), self.id)
        path = _read_path(self.id, self._out, self._err, wait)
        data = _call(self._invoke, "GET", path, poll=wait == 0)
        state = data.get("state")
        if data.get("command_id", self.id) != self.id or state not in ("running", "finished"):
            raise _unexpected()
        _check_user(data, self._root, self)
        self.user = data.get("user", self.user or "root")
        stdout, stderr = _decode(data.get("stdout")), _decode(data.get("stderr"))
        out, err, skipped = data.get("next_stdout"), data.get("next_stderr"), data.get("skipped", 0)
        if not all(type(n) is int and n >= 0 for n in (out, err, skipped)):
            raise _unexpected()
        reason = data.get("end_reason")
        # A server may have reasons that this version doesn't know. None of them counts as a normal end.
        cut = state == "finished" and (reason not in _REASONS or type(data.get("exit_code")) is not int)
        # The engine may reset both positions when the VM goes away.
        gone = cut or state == "finished" and reason in ("vm_deleted", "vm_paused_no_credit")
        gap_out, gap_err = out - self._out - len(stdout), err - self._err - len(stderr)
        if not gone and (gap_out < 0 or gap_err < 0 or gap_out + gap_err != skipped):
            raise _unexpected()
        if state == "finished":
            self._input.done.set()
        if cut:
            self._cut = True
        elif state == "finished":
            self._result = dict(command_id=self.id, user=self.user, exit_code=data["exit_code"],
                                end_reason=reason, timed_out=reason == "time_limit", skipped=self._skipped + skipped)
        elif not stdout and not stderr:
            if data.get("sandbox_state") == "stopped":
                # Nothing more comes until somebody starts it again.
                raise _named(GaaraError("sandbox_ended", _FALLBACK["sandbox_ended"])
                             if data.get("stop_reason") == "end" else GaaraError("sandbox_stopped", _RESTS), self.id)
            if wait:
                time.sleep(0.1)
        self._out, self._err = out, err
        self._skipped += skipped
        return dict(stdout=stdout, stderr=stderr, skipped=skipped, state=state)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        while (chunk := self.read()) is not None:
            yield chunk

    def wait(self) -> dict[str, Any]:
        """Drain unread bytes and return the final status."""
        while self._result is None:
            self.read()
        return self._result.copy()

    def stop(self) -> None:
        """Request a stop. Read or wait to confirm termination."""
        if self._result is None and not self._cut:
            _call(self._invoke, "POST", _stop_path(self.id))
            self._input.done.set()


class Commands:
    def __init__(self, invoke):
        self._invoke = invoke

    def run(self, command: _Command, timeout: Optional[int] = None, *, root: bool = False,
            env: Optional[dict[str, str]] = None) -> dict[str, Any]:
        body = _payload(command, timeout, root, 30)
        if env is not None:
            body["env"] = _create_options.environment(env)
            _create_options.require(self._invoke("GET", "", config="create"), "command_env")
        data = _call(self._invoke, "POST", "/exec", body)
        _check_user(data, root)
        if type(data.get("exit_code")) is not int or not all(isinstance(data.get(k), str) for k in ("stdout", "stderr")):
            raise _unexpected()
        return data

    def attach(self, id: str) -> CommandHandle:
        """Read a saved command ID from byte zero without starting a new job."""
        if not _valid_id(id):
            raise _invalid("Use a valid command ID.")
        return CommandHandle(self._invoke, {"command_id": id})

    def list(self) -> list[dict[str, Any]]:
        """List command summaries for this sandbox."""
        rows = self._invoke("GET", _COLLECTION, command=True).get("commands")
        if not isinstance(rows, list):
            raise _unexpected()
        commands = []
        for row in rows:
            if (not isinstance(row, dict) or not _valid_id(row.get("command_id"))
                    or row.get("state") not in ("running", "finished") or not isinstance(row.get("started_at"), str)):
                raise _unexpected()
            commands.append(dict(command_id=row["command_id"], state=row["state"],
                                 started_at=row["started_at"], user=_account(row)))
        return commands

    def start(self, command: _Command, timeout: Optional[int] = None, *, root: bool = False,
              keep_background: Optional[bool] = None, stdin: bool = False,
              pty: Optional[tuple[int, int]] = None, env: Optional[dict[str, str]] = None) -> CommandHandle:
        """Start a command. Input opens on the first write, close_input or resize.

        A sandbox without Python 3 may report not_supported on that first input operation.
        """
        body = _payload(command, timeout, root, 86400)
        if keep_background is not None:
            if type(keep_background) is not bool:
                raise _invalid("Use True or False for keep_background.")
            body["keep_background"] = keep_background
        interactive = _input.wrap(body, stdin, pty)
        if env is not None:
            body["env"] = _create_options.environment(env)
        # A temporary outage during discovery still allows an idempotent start.
        try:
            config = self._invoke("GET", "", config="create" if env is not None else True,
                                  deadline=time.monotonic() + 0.9)
        except GaaraError as error:
            if interactive or env is not None or not _retryable(error, "GET"):
                raise
        else:
            if env is not None:
                _create_options.require(config, "command_env")
            features = config.get("features")
            if not isinstance(features, list) or "commands" not in features:
                raise GaaraError("not_supported", "This server doesn't support long commands.")
        data = _call(self._invoke, "POST", _COLLECTION, body)
        if data.get("command_id") != body["command_id"] or data.get("state") not in ("running", "finished"):
            raise _unexpected()
        handle = CommandHandle(self._invoke, body, data)
        _check_user(data, root, handle)
        return handle
