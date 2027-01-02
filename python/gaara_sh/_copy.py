"""Copy one file in checked pieces, several at a time, with flat memory use."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import socket
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, nullcontext
from functools import lru_cache, partial
from pathlib import Path
from urllib.parse import quote

from .client import GaaraError, _invalid, _unexpected
from .commands import Commands

# Keep these equal to _copy_guest.py and copy.js.
PIECE = 8 * 1024**2
WINDOW = 8 * PIECE
BLOCK = 512 * 1024
WIDE = 2 * 720 * 1024  # One command reply, half on stdout and half on stderr.
PIECES = 4  # Raw requests at a time, on a server that takes several for one sandbox.
TOGETHER = 500_000_000  # Up to here, all pieces wait next to the finished file if there is room.
BLOCKS = 6  # Commands at a time, for a private file of root and for a sandbox without room.
QUICK = 2  # Seconds. A reply has 95, also on a slow line.


def _lost(error):
    return error.command_id is not None or error.code in ("server_unreachable", "timeout", "server_error")


@lru_cache(maxsize=1)
def script():
    return Path(__file__).with_name("_copy_guest.py").read_text(encoding="utf-8")


def _changed():
    return _invalid("The file changed or did not pass verification.")


def _no_space():
    return _invalid("There is not enough space in the sandbox.")


class _Stopped(Exception):
    """Ends requests of a copy that has already failed."""


class _Task:
    done = False
    value = None


class Turns:
    """The requests of all copies with one sandbox object, in the order they come.

    The server refuses a file request next to another one and next to a command
    that starts. Commands can run together.
    """

    def __init__(self):
        self._queue = []  # Waiting and running.
        self.ready = threading.Condition()

    @contextmanager
    def turn(self, file=False, check=lambda: None):
        place = (object(), file)
        try:
            with self.ready:
                self._queue.append(place)
                while not self._free(place):
                    check()
                    # A time limit keeps Ctrl-C working on every system.
                    self.ready.wait(0.5)
            yield
        finally:
            with self.ready:
                if place in self._queue:
                    self._queue.remove(place)
                self.ready.notify_all()

    def _free(self, place):
        before = self._queue[:self._queue.index(place)]
        return not before if place[1] else not any(file for _, file in before)


class Flight:
    """The requests of one copy. The first failure ends all of them."""

    def __init__(self, turns):
        self.turns = turns
        self.limit = self.share = 1
        self.parallel = False
        self.landed = set()
        self._width = max(PIECES, BLOCKS)
        self._reduced = 0.0
        self._error = None
        self._ready = threading.Condition()
        self._stopped = threading.Event()
        self._sockets = {}
        self._threads = set()

    def widen(self, pieces):
        """The server takes several file requests for one sandbox at a time, also next to commands."""
        self.parallel = True
        self.limit = PIECES
        self.share = min(PIECES, pieces)

    def turn(self, file=False):
        return nullcontext() if self.parallel else self.turns.turn(file, self.check)

    # The client calls these five while a request runs.
    def connect(self, connection):
        self.check()
        connection.connect()
        with self._ready:
            # The response may outlive connection.sock.
            self._sockets[connection] = connection.sock
        self.check()

    def release(self, connection):
        with self._ready:
            self._sockets.pop(connection, None)

    def check(self):
        if self._stopped.is_set():
            raise _Stopped()

    def slow(self, started):
        # Several requests refused together count as one refusal.
        with self._ready:
            if started >= self._reduced:
                self._width = max(1, min(self._width, self.limit) // 2)
                self._reduced = time.monotonic()

    def quick(self):
        with self._ready:
            self.limit = min(BLOCKS, self.limit + 1)

    def pause(self, delay):
        self._stopped.wait(delay)
        self.check()

    def start(self, work):
        task = _Task()

        def run():
            error = None
            try:
                task.value = work()
            except BaseException as exc:
                error = exc
            with self._ready:
                task.done = True
                self._error = self._error or error
                self._threads.discard(thread)
                self._ready.notify_all()
        thread = threading.Thread(target=run, daemon=True)
        with self._ready:
            self._threads.add(thread)
        thread.start()
        return task

    def until(self, ready):
        with self._ready:
            while True:
                if self._error:
                    raise self._error
                if ready():
                    return
                # A time limit keeps Ctrl-C working on every system.
                self._ready.wait(0.5)

    def result(self, task):
        self.until(lambda: task.done)
        return task.value

    def land(self, offset):
        with self._ready:
            self.landed.add(offset)
            self._ready.notify_all()

    def arrived(self, offsets):
        self.until(lambda: self.landed.issuperset(offsets))
        with self._ready:
            self.landed.difference_update(offsets)

    def ordered(self, jobs):
        """Run jobs together and yield their results in order.

        Prepare the next job while the others run, and start it before a result
        is used. So at most one more than those running is in memory.
        """
        waiting = deque()
        for job in jobs:
            ready = deque()
            while len(waiting) >= min(self.limit, self._width):
                ready.append(self.result(waiting.popleft()))
            waiting.append(self.start(job))
            del job
            while ready:
                yield ready.popleft()
        while waiting:
            yield self.result(waiting.popleft())

    def stop(self):
        self._stopped.set()
        with self._ready:
            self._error = self._error or _Stopped()
            self._ready.notify_all()
            sockets, threads = list(self._sockets.values()), list(self._threads)
        with self.turns.ready:
            self.turns.ready.notify_all()
        for sock in sockets:
            try:
                # Wake a thread that is blocked in this socket, also under TLS.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except (OSError, TypeError):
                pass
        end = time.monotonic() + 2
        for thread in threads:
            thread.join(max(0, end - time.monotonic()))


class _Copy:
    def __init__(self, files, name, root):
        self.files = files
        self.root = root
        self.flight = Flight(files._turns)
        self.stage = ".gaara-" + str(uuid.uuid4())
        self.args = dict(path=name)
        self.left = {}
        self.job = None
        self._invoke = partial(files._invoke, flight=self.flight)
        self._commands = Commands(self._invoke)

    def guest(self, op, **args):
        with self.flight.turn():
            return self.files._guest(op, self.root, script(), self._commands, **self.args, **args)

    def raw(self, method, offset, body=None):
        name = quote(self.stage + "/" + str(offset // PIECE), safe="")
        with self.flight.turn(file=True):
            return self._invoke(method, "/files/raw?path=" + name, body, binary=True)

    def check(self, size, **args):
        """Hash the whole file in the sandbox, for as long as the copy takes."""
        args = dict(self.args, sdk=True, root=self.root, size=size, **args)
        command = ["python3", "-ISB", "-c", script(), "check", json.dumps(args, ensure_ascii=False)]
        with self.flight.turn():
            handle = self._commands.start(command, min(86400, 7200 + size // 50_000), root=self.root)
        self.job = handle.id
        output = b""
        while b"\n" not in output:
            part = handle.read()
            if part is None:
                raise _unexpected()
            output += part["stdout"]
        data = json.loads(output)
        if not isinstance(data, dict) or not re.fullmatch("[a-f0-9]{64}", str(data.get("result"))):
            raise _changed()
        return data["result"]

    def finish(self, failed, clean=True):
        if failed:
            self.flight.stop()
        try:
            if clean:
                # A running check ends by itself once the stage is gone.
                args = dict(self.args, stage=self.stage, late=failed, **(self.left if failed else {}))
                with self.files._turns.turn():
                    self.files._guest("clean", self.root, script(), **args)
            elif failed and self.job:
                self.files._invoke("POST", f"/commands/{self.job}/stop", command=True, deadline=time.monotonic() + 5)
        except GaaraError:
            pass


class _Pieces:
    """Where a download gets its data: cut a window, fetch piece n, clean up.

    Fetching side by side, the checksum and the local file belong to receive().
    Another way to read pieces from the server only has to replace this class.
    """

    def __init__(self, copy):
        self.copy = copy
        self.staged = True
        self.size = self.version = None
        self._cut = 0
        self._first = None
        self._took = 0
        self._wide = False

    def open(self, limit):
        """Return the size, and the checksum when the file is short."""
        started = time.monotonic()
        try:
            # The helper decides whether the pieces may wait in the stage folder.
            first = self.copy.guest("read", offset=0, limit=limit, window=WINDOW, stage=self.copy.stage)
        except GaaraError as error:
            self.staged = _lost(error)
            raise
        self._took = time.monotonic() - started
        if not isinstance(first, dict):
            raise _changed()
        size, version, expected, cut = (first.get(k) for k in ("size", "version", "digest", "cut"))
        if (type(size) is not int or not 0 <= size <= limit or not isinstance(version, str) or not version
                or expected is None and size <= WINDOW):
            raise _changed()
        self.size, self.version = size, version
        self._cut = self._length(cut, 0) if cut else 0
        self.staged = self._cut > 0
        self._first = None if self._cut else first
        self.copy.args.update(limit=limit, version=version)
        return size, expected

    def jobs(self):
        """Yield one call for each piece, in the order of the file."""
        flight = self.copy.flight
        offset, end, before = 0, self._cut, range(0)
        while offset < end:
            window = range(offset, end, PIECE)
            task = flight.start(partial(self._next, end, before)) if end < self.size else None
            for start in window:
                yield partial(self._fetch, start)
            offset = end
            if task:
                end += flight.result(task)
                before = window
                if end == offset:
                    end += self._next(offset, window)
                    before = range(0)
        # Without room for a piece, and for a private file of root, the data comes
        # in the replies. Start as slowly as one short reply at a time.
        flight.limit = 1
        if self._first:
            first, self._first = self._data(self._first), None
            offset = len(first)
            if offset != min(BLOCK, self.size):
                raise _changed()
            self._time(self._took)
            yield lambda: first
        while offset < self.size:
            length = min(WIDE if self._wide else BLOCK, self.size - offset)
            yield partial(self._block, offset, length)
            offset += length

    def close(self, failed):
        self.copy.finish(failed, self.staged)

    def _length(self, length, offset):
        left = self.size - offset
        if type(length) is not int or not 0 <= length <= min(WINDOW, left) or length % PIECE and length != left:
            raise _changed()
        return length

    def _next(self, offset, drop):
        # The window before the current one makes room for the next.
        self.copy.flight.arrived(drop)
        part = self.copy.guest("read", offset=offset, stage=self.copy.stage, window=WINDOW,
                               drop=[drop.start // PIECE, -(-drop.stop // PIECE)])
        return self._length(self._same(part).get("cut"), offset)

    def _fetch(self, offset):
        data = self.copy.raw("GET", offset)
        if len(data) != min(PIECE, self.size - offset):
            raise _changed()
        self.copy.flight.land(offset)
        return data

    def _block(self, offset, length):
        found = b""
        while len(found) < length:
            started = time.monotonic()
            left = length - len(found)
            data = self._data(self.copy.guest("read", offset=offset + len(found), wide=left > BLOCK))[:left]
            if not data:
                raise _changed()
            self._time(time.monotonic() - started)
            found += data
        return found

    def _time(self, took):
        if took < QUICK:
            self._wide = True
            self.copy.flight.quick()

    def _data(self, part):
        self._same(part)
        try:
            return b"".join(base64.b64decode(part[k], validate=True) for k in ("data", "rest") if k in part)
        except (binascii.Error, TypeError, ValueError):
            raise _changed() from None

    def _same(self, part):
        if not isinstance(part, dict) or (part.get("version"), part.get("size")) != (self.version, self.size):
            raise _changed()
        return part


def receive(files, name, root, limit, write):
    copy = _Copy(files, name, root)
    flight, source = copy.flight, _Pieces(copy)
    failed = True
    try:
        size, expected = source.open(limit)
        if source.staged and size > PIECE and files._parallel():
            flight.widen(-(-size // PIECE))

        def whole():
            stage = {"stage": copy.stage} if source.staged else {}
            try:
                return copy.check(size, **stage)
            except (GaaraError, ValueError):
                flight.check()
                return copy.guest("check", size=size)  # A server without long commands.

        check = flight.start(whole) if expected is None else None
        digest, offset = hashlib.sha256(), 0
        for data in flight.ordered(source.jobs()):
            digest.update(data)
            write(data)
            offset += len(data)
            del data
        if check:
            expected = flight.result(check)
        if offset != size or digest.hexdigest() != expected:
            raise _changed()
        failed = False
        return {"bytes": size, "sha256": expected}
    finally:
        source.close(failed)


def _plan(room, size):
    """Choose a window size, or None when all pieces fit next to the finished file."""
    if room is True:
        return None if size <= TOGETHER else (WINDOW, True)
    if not isinstance(room, dict) or any(type(room.get(k)) is not int for k in ("room", "free")):
        raise _unexpected()
    if room["room"] < size:
        raise _no_space()
    spare = min(room["free"], room["room"] - size) if room.get("same") else room["free"]
    if size <= PIECE or size <= spare and size <= TOGETHER:
        return None
    window = min(WINDOW, spare // 2 // PIECE * PIECE)
    if window:
        return window, True
    if spare < PIECE:
        raise _no_space()
    return PIECE, False  # One piece at a time still fits.


def send(files, source, size, unchanged, name, overwrite, mode, root):
    copy = _Copy(files, name, root)
    copy.args["stage"] = copy.stage
    flight = copy.flight
    failed = staged = True
    digest = hashlib.sha256()
    try:
        several = flight.start(files._parallel) if size > PIECE else None
        try:
            plan = _plan(copy.guest("prepare", force=overwrite), size)
        except GaaraError as error:
            staged = _lost(error) or error.message == _no_space().message
            raise
        window, together = plan or (max(size, 1), True)
        hidden = plan and ".gaara-" + str(uuid.uuid4())
        if hidden:
            copy.left = dict(hidden=hidden)
        appended, sums = [], []

        def piece(offset, data):
            reply = copy.raw("PUT", offset, data)
            if reply.get("written") is not True or reply.get("bytes") != len(data):
                raise _changed()
            flight.land(offset)

        def whole():
            try:
                return copy.check(size, hidden=hidden)
            except (GaaraError, ValueError):
                flight.check()
                return None  # The last step hashes the file instead.

        def append(offsets, sums, before):
            args = dict(version=flight.result(before)) if before else {}
            flight.arrived(offsets)
            part = copy.guest("append", offset=offsets.start, sums=sums, hidden=hidden, **args)
            if not isinstance(part, dict) or not isinstance(part.get("version"), str):
                raise _unexpected()
            if not before:
                copy.left["made"] = part.get("made")
            return part["version"]

        def jobs():
            for begin in range(0, size, window):
                if len(appended) > together:
                    # At most two windows wait in the stage folder.
                    flight.result(appended[-1 - together])
                sums.clear()
                offsets = range(begin, min(size, begin + window), PIECE)
                for offset in offsets:
                    data = source.read(PIECE)
                    if len(data) != min(PIECE, size - offset):
                        raise _changed()
                    digest.update(data)
                    sums.append([len(data), hashlib.sha256(data).hexdigest()])
                    yield partial(piece, offset, data)
                    del data
                if hidden:
                    before = appended[-1] if appended else None
                    appended.append(flight.start(partial(append, offsets, sums[:], before)))

        if several and flight.result(several):
            flight.widen(-(-size // PIECE))
        # The check follows the hidden file. It also tidies up if this program dies.
        check = flight.start(whole) if hidden else None
        for _ in flight.ordered(jobs()):
            pass
        args = dict(sums=sums)
        if hidden:
            args = dict(hidden=hidden, version=flight.result(appended[-1]))
            found = flight.result(check)
            if found not in (None, digest.hexdigest()):
                raise _changed()
            args["checked"] = found is not None
        unchanged()
        if copy.guest("put", digest=digest.hexdigest(), mode=mode, force=overwrite, **args) is not True:
            raise _unexpected()
        failed = False
        return {"bytes": size, "sha256": digest.hexdigest()}
    finally:
        copy.finish(failed, staged)
