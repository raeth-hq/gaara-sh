"""Snapshots of VMs that have Docker and the images of one task, so that its later trials load and build only what is new.

A snapshot is made after the images are there and before the first container. How many an account may have comes from the
service. Only snapshots with our kind of name are ever deleted, and none that somebody could be using.
"""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import stat
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .client import GaaraError

PREFIX = "harbor-cache-"
_OURS = re.compile(PREFIX + r"[0-9a-f]{20}")
DAYS = 14  # After this a snapshot is made again, so that what the VM itself brings does not get old either.
WAIT = 120  # Seconds in which the service has to finish a snapshot. It makes one at a time for an account.
# After these the snapshot can still get ready, or another one is in the way for a moment.
_AGAIN = {"snapshot_not_ready", "name_in_use", "sandbox_busy", "timeout", "server_unreachable", "server_error"}
_STILL = {"frozen", "paused", "saved", "stopped", "failed"}  # A VM in one of these states does no work for a run.

TAGS = set()  # The labels of this run's VMs.
_TASKS = {}  # Name of a snapshot: what this run knows about it.
_LOCK = threading.Lock()  # For _TASKS.
_ROOM = threading.Lock()  # One trial at a time looks for a free place.
_SAVING = threading.Lock()


class _Task:
    def __init__(self):
        self.settled = threading.Event()  # Until then the others with the same files wait for the trial that builds.
        self.id = None  # The snapshot. None if there is none.
        self.planned = self.made = False  # It has a free place. This run made it.


def content(folder, more):
    """One word for all that the images of a task are made of: the files with their modes, and what else counts."""
    whole = hashlib.sha256(repr(more).encode())
    folder = Path(folder)
    for path in sorted(folder.rglob("*")) if folder.is_dir() else ():
        if path.name == ".DS_Store":  # macOS adds it when somebody opens the folder.
            continue
        mode, name = path.lstat().st_mode, path.relative_to(folder).as_posix()
        whole.update(repr((name, stat.S_IFMT(mode), mode & 0o777)).encode())
        if stat.S_ISLNK(mode):
            whole.update(repr(os.readlink(path)).encode())
        elif stat.S_ISREG(mode):
            whole.update(str(path.stat().st_size).encode() + b"\n")
            with open(path, "rb") as file:
                while data := file.read(1 << 20):
                    whole.update(data)
    return whole.hexdigest()


def _old(row):
    made = datetime.fromisoformat(row.created_at.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - made).days >= DAYS


class Cache:
    """The snapshot of one task, as one trial sees it."""

    full = False  # The service has refused one more. Then nobody asks again in this run.

    def __init__(self, content, say, stopped):
        self.content, self.say, self.stopped = content, say, stopped
        self.name = self.task = None
        self.builds = False  # This trial makes the snapshot.

    def find(self, client, size, until):
        """The snapshot to start from. None if this trial has to build, for itself or also for those that wait for it."""
        self.name = PREFIX + hashlib.sha256(f"{self.content} {size}".encode()).hexdigest()[:20]
        with _LOCK:
            self.builds = self.name not in _TASKS
            self.task = _TASKS.setdefault(self.name, _Task())
        if not self.builds:
            while not self.task.settled.wait(0.5):
                if self.stopped() or time.monotonic() >= until:
                    return None
            return self.task.id
        try:
            with _ROOM:
                self._look(client)
        except GaaraError as error:
            self.say(("cache", error.code), f"cache: the snapshots of this account cannot be used now. {error.message} "
                     "Trials start without them.")
            self.leave()
        except BaseException:
            self.leave()
            raise
        return self.task.id

    def _look(self, client):
        """Find this task's snapshot, or a free place for it."""
        rows = client.snapshots.list()
        own = next((row for row in rows if row.name == self.name), None)
        if own and not _old(own):
            return self._settle(own.id)
        if Cache.full:
            return self.leave()
        usage = client.snapshots.usage()
        most, room = usage["max_snapshots"], usage["max_bytes"] - usage["used_bytes"]
        spare = int(most > 1)  # One place stays free for a snapshot of the user's own.
        there = {row.name for row in rows}
        with _LOCK:
            free = most - spare - len(rows) - sum(bool(task.planned or task.id) and name not in there
                                                         for name, task in _TASKS.items())
        unused, others = self._unused(client, rows) if own or free < 1 or room <= 0 else ([], False)
        if own and own not in unused:
            return self._settle(own.id)  # Somebody uses the old one, so it stays, and it is still right.
        for row in sorted(unused, key=lambda row: (row is not own, row.created_at)):
            if row is not own and free > 0 and room > 0:
                break
            client.snapshots.delete(row.id)
            free, room = free + 1, room + row.bytes_used
        if free < 1 or room <= 0:
            what = f"{most} snapshot{'s' * (most != 1)}" if free < 1 else f"{usage['max_bytes'] / 2**30:.0f} GB of snapshots"
            self.say(("cache", "full"), f"cache: this Gaara account can have {what}, and there is no room for another task."
                     + " One place stays free for your own." * spare
                     + " Another Harbor run uses this account now, so none of the old ones was deleted." * others
                     + " Tasks without a snapshot start as usual.")
            return self.leave()
        self.task.planned = True

    def _unused(self, client, rows):
        """Our snapshots that nobody needs now, and whether another run is going on. That run can need any of them."""
        used = set()
        for box in client.list():
            tag = (box.info.get("labels") or {}).get("harbor")
            if tag is not None and tag not in TAGS and box.state not in _STILL:
                return [], True
            used.add(box.info.get("from_snapshot_id"))
        with _LOCK:
            used |= {name for name in _TASKS if name != self.name}
        return [row for row in rows if _OURS.fullmatch(row.name) and not {row.id, row.name} & used], False

    def _settle(self, identifier):
        self.task.id, self.task.planned, self.builds = identifier, False, False
        self.task.settled.set()

    def leave(self):
        """This trial makes no snapshot after all. The others with the same files do not wait for each other either."""
        if self.builds:
            self._settle(None)

    def forget(self):
        """The snapshot cannot be used, for example because somebody deleted it."""
        self.task.id = None

    def save(self, box):
        """Make the snapshot. Returns whether it is there."""
        try:
            with _SAVING:
                self._settle(self._take(box))
            return True
        except GaaraError as error:
            Cache.full = Cache.full or error.code == "snapshot_limit"
            self.say(("cache", "save", error.code), f"cache: a snapshot could not be made. {error.message} "
                     "The trials of this task build for themselves.")
            return False
        finally:
            self.leave()

    def _take(self, box):
        until = time.monotonic() + WAIT
        while True:
            try:
                row = box.snapshot(self.name)
            except GaaraError as error:
                # The answer can be lost although the snapshot was made. Or another computer has just made the same one.
                row = next((row for row in box._client.snapshots.list() if row.name == self.name), None)
                if row is None:
                    if error.code not in _AGAIN or time.monotonic() >= until or self.stopped():
                        raise error from None
                    time.sleep(2)
                    continue
            self.task.made = row.source_id == box.id
            return row.id


@atexit.register
def _last_line():
    """Snapshots stay in the account after the run, so nobody should have to look for them."""
    kept = {name: task for name, task in _TASKS.items() if task.id}
    if kept:
        print(f"Gaara: the cache option keeps {len(kept)} snapshot{'s' * (len(kept) != 1)} in your account for the next run, "
              f"{sum(task.made for task in kept.values())} of them new: {', '.join(sorted(kept))}. Each holds the environment "
              "folder and the images of one task, and takes one of the places for snapshots that your account has. If you do not "
              "need them any more, delete them in the dashboard.", file=sys.stderr, flush=True)
