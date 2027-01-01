"""Input handles for commands started with an input pipe or a terminal."""

import base64
import json
import re
import threading
import time
import uuid
import weakref
from pathlib import Path

from .client import _SCRIPTS, GaaraError, _encode, _invalid, _unexpected

_BEAT = 45
_STALL = 30
_CHUNK = 18000
_ID = re.compile(r"in-([pt])([gr])-[a-f0-9]{32}")
_HELPER = Path(__file__).with_name("_input_guest.py").read_text(encoding="utf-8")
_SENDER = _HELPER.split("# Runner")[0]
_SCRIPTS += [_HELPER, _SENDER]
_RETRY = {"server_error", "server_unreachable", "timeout", "server_busy", "not_ready", "sandbox_busy",
          "too_many_requests", "rate_limited"}
_CLOSED = "The command input is closed."


def _can_retry(error):
    return error.code in _RETRY and getattr(error, "retryable", None) is not False


def _size(cols, rows):
    if not all(type(n) is int and 1 <= n <= 65535 for n in (cols, rows)):
        raise _invalid("Use whole numbers from 1 to 65535 for terminal columns and rows.")
    return str(cols), str(rows)


def wrap(body, stdin, pty):
    if type(stdin) is not bool or (stdin and pty is not None):
        raise _invalid("Choose either stdin=True or pty=(cols, rows).")
    if not stdin and pty is None:
        return False
    if pty is not None and (not isinstance(pty, tuple) or len(pty) != 2):
        raise _invalid("Supply pty=(cols, rows).")
    cols, rows = _size(*pty) if pty else ("0", "0")
    kind = ("t" if pty else "p") + ("r" if body.get("root") else "g")
    identifier = f"in-{kind}-{uuid.uuid4().hex}"
    argv = body["command"]
    if argv[0] == "--":
        argv = argv[1:]
    args = ["python3", "-ISB", "-c", _HELPER, "run", identifier, cols, rows, *argv]
    if not argv or not argv[0] or len(_encode(args)) > 30000:
        raise _invalid("Supply a command that fits in 30 KB with the input helper.")
    body.update(command_id=identifier, command=args)
    return True


def _heartbeat(ref, done):
    while not done.wait(_BEAT):
        channel = ref()
        if channel is None:
            return
        try:
            channel.beat()
        except GaaraError:
            pass
        finally:
            del channel


class Input:
    def __init__(self, invoke, identifier, *, fresh=False):
        self.invoke = invoke
        self.id = identifier
        self.fresh = fresh
        match = _ID.fullmatch(identifier)
        self.terminal = bool(match and match[1] == "t")
        self.root = bool(match and match[2] == "r")
        self.position = None
        self.done = threading.Event()
        self.lock = threading.Lock()
        if not match:
            self.done.set()
        else:
            weakref.finalize(self, self.done.set)
            threading.Thread(target=_heartbeat, args=(weakref.ref(self), self.done), daemon=True).start()

    def _exec(self, args, deadline, request_id=None):
        body = {"command": ["python3", "-ISB", "-c", _SENDER, "send", self.id, *args],
                "command_id": request_id or "aux-" + uuid.uuid4().hex, "timeout": 10}
        if self.root:
            body["root"] = True
        return self.invoke("POST", "/exec", body, command=True, replay=False, deadline=deadline)

    def _running(self, deadline):
        data = self.invoke("GET", f"/commands/{self.id}?stdout=0&stderr=0&wait=0",
                           command=True, replay=False, deadline=deadline)
        return data.get("command_id") == self.id and data.get("state") == "running"

    def _retry_open(self, until):
        if not self.fresh:
            return False
        try:
            return self._running(min(until, time.monotonic() + 10))
        except GaaraError as error:
            if _can_retry(error):
                return True
            raise GaaraError(error.code, "Could not send command input.") from None

    def beat(self):
        if self.done.is_set() or self.lock.locked():
            return
        if not self._running(time.monotonic() + 10):
            self.done.set()
            return
        box = self.invoke("GET", "", replay=False, deadline=time.monotonic() + 10)
        if self.done.is_set() or box.get("state") != "running":
            return
        result = self._exec(["beat"], time.monotonic() + 10)
        # A manual pause can race the last GET on servers without a wake guard.
        woke = result.get("woke")
        ms = result.get("wake_ms")
        if (result.get("wake_from") or isinstance(woke, dict) and woke.get("from")
                or type(ms) in (float, int) and ms > 0):
            self.done.set()
            self.invoke("POST", "/freeze", {}, replay=False, deadline=time.monotonic() + 10)
        elif result.get("exit_code") == 127 or result.get("stdout", "").strip() == '"closed"':
            self.done.set()

    def _send(self, *args):
        # The job may exit before a lost final write can be retried. Preserve
        # the short exec ID so the server can return its original receipt.
        request_id = "aux-" + uuid.uuid4().hex
        until = time.monotonic() + _STALL
        while not self.done.is_set():
            now = time.monotonic()
            if now >= until:
                raise GaaraError("timeout", "No progress writing command input for 30 seconds.")
            try:
                result = self._exec(args, min(until, now + 10), request_id)
            except GaaraError as error:
                if not _can_retry(error):
                    raise GaaraError(error.code, "Could not confirm the command input. It may have arrived."
                                     if error.command_id else "Could not send command input.") from None
                time.sleep(0.1)
                continue
            if result.get("exit_code") == 127:
                self.done.set()
                raise GaaraError("not_supported", "Command input requires python3 in the sandbox.")
            if self.root and result.get("user", "root") != "root":
                raise GaaraError("not_supported", "Command input requires the original user.")
            try:
                answer = json.loads(result["stdout"])
            except (KeyError, TypeError, ValueError):
                raise _unexpected() from None
            # Only a missing folder can mean startup. A runner that answered "closed" is final.
            if answer == "absent" and args[0] == "open":
                answer = "retry" if self._retry_open(until) else "closed"
            if answer in ("retry", "busy"):
                request_id = "aux-" + uuid.uuid4().hex
                time.sleep(max(0, min(0.1, until - time.monotonic())))
                continue
            if answer == "closed":
                self.done.set()
                break
            if answer == "occupied":
                raise GaaraError("already_exists", "The command input folder is already in use.")
            if answer == "conflict":
                raise GaaraError("input_conflict", "Another writer changed this input. Attach again to resume.")
            if result.get("exit_code") != 0 or type(answer) is not int or answer < 0:
                raise _unexpected()
            return answer
        if args[0] not in ("close", "open"):
            raise GaaraError("input_closed", _CLOSED)
        return None

    def open(self):
        if self.position is None:
            current = self._send("open")
            # Only attach resumes another writer's position. A new handle must detect conflicts.
            self.position = 0 if self.fresh else current

    def write(self, value):
        if isinstance(value, str):
            try:
                value = value.encode()
            except UnicodeError:
                raise _invalid("Supply UTF-8 text or bytes.") from None
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise _invalid("Supply UTF-8 text or bytes.")
        value = bytes(value)
        with self.lock:
            self.open()
            if self.done.is_set():
                raise GaaraError("input_closed", _CLOSED)
            token = uuid.uuid4().hex
            for index in range(0, max(1, len(value)), _CHUNK):
                chunk = value[index:index + _CHUNK]
                final = index + len(chunk) == len(value)
                ack = self._send("write", token, str(self.position), "1" if final else "0",
                                 base64.b64encode(chunk).decode())
                if ack != self.position + len(chunk):
                    raise _unexpected()
                self.position = ack

    def resize(self, cols, rows):
        size = _size(cols, rows)
        if not self.terminal:
            raise _invalid("Only a terminal can be resized.")
        with self.lock:
            self.open()
            self._send("resize", *size)

    def close(self):
        with self.lock:
            if not self.done.is_set():
                self.open()
                self._send("close", str(self.position))
                self.done.set()
