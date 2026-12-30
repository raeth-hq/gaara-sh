"""Run Harbor tasks on Gaara: harbor run ... -e gaara_sh.harbor:Gaara

Each trial gets a VM of its own with Docker in it. Harbor decides what to build, start and limit, as it does for
Docker on this computer. This module runs those steps in the VM and copies files in and out.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor, wait as _ended
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Any, Optional

try:
    _HARBOR = version("harbor")
except PackageNotFoundError:
    raise ImportError("gaara_sh.harbor needs Harbor 0.32. Install harbor in the same environment.") from None
if not _HARBOR.startswith("0.32."):
    raise ImportError(f"gaara_sh.harbor works with Harbor 0.32, but version {_HARBOR} is installed.")

import yaml
from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import ExecResult
from harbor.environments.docker.docker import (
    DockerEnvironment, DockerOptions, _sanitize_docker_compose_project_name)
from harbor.environments.docker.docker_unix import UnixOps
from harbor.environments.tar_transfer import extract_file
from harbor.models.task.config import TaskConfig, TaskOS
from harbor.models.task.paths import TaskPaths
from harbor.models.task.verifier_mode import (
    VerifierEnvironmentMode, resolve_step_verifier_mode, resolve_task_verifier_mode,
    resolve_verifier_environment_definition)
from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TrialConfig, VerifierConfig
from harbor.models.trial.paths import EnvironmentPaths
from harbor.trial.network_policy import resolve_trial_network_plan
from harbor.utils.path_safety import validated_download_path
from pydantic import Field, model_validator

from . import _create_options
from .client import Gaara as Client
from .client import _LOST_CREATE, GaaraError, _path
from .commands import _call, _payload

LIFETIME = 3 * 3600  # A VM ends this long after Harbor last renewed it.
RENEW = 600
LATE = 60  # How long a VM is looked for whose order got no answer.
PATIENCE = 30 * 60  # How long short calls are repeated while the connection is away.
RESERVE_MB = 512  # Memory for the system beside the task.
INLINE = 32 * 1024
CALL = 60000
MIB = 1024**2
PART = 4 * MIB
SAVE = 60  # Seconds between two rounds that bring new logs here while a command runs.
SAVE_ROUND, SAVE_FILE, SAVE_TRIAL = 16 * MIB, 50 * MIB, 500 * MIB  # The most in one round, for one file and in one trial.
SAVE_FILES = 2000
SAVE_CALLS = 50000  # Far below the limit of the service.
TOGETHER = 4  # Parts of one copy into the VM at the same time. With 1 they go one after the other, as those out of it do.
AT_MOST = 12  # Parts of all copies together, for this harbor process. A second one has its own 12.
AT_ONCE = 15  # Seconds. A refusal within this time says that the service takes one part of a copy at a time.
IDLE = 3  # Seconds without a request after which a connection is not used again.

_GUEST = (Path(__file__).parent / "_harbor_guest.py").read_text()
_BASE = "/workspace/.harbor"
_TASK = "/opt/harbor/environment"
_COMPOSE = "/run/harbor/compose"
_LOGIN = "/run/harbor/login"
_SOCKET = "/var/run/docker.sock"
_SYSTEM = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}

# Tasks may ask for a verifier in an environment of its own. It starts in a VM of its own when the agent's
# work is done. False refuses such tasks before a VM starts.
_SEPARATE_VERIFIER = True

NOTICE = "Gaara: keep this computer on and online until the run ends. Harbor runs here and the results pass through it."
LONG_NOTICE = ("Gaara: the agent may run for {hours:g} hours, and this computer has to stay on for all of it. "
               "Harbor can also run inside the VM. Then this computer may be off.")

_HINTS = {
    "Gaara picks the server.": "region target namespace platform endpoint",
    "Set GAARA_API_KEY in the environment.": "api_key token",
    "Set GAARA_URL in the environment.": "base_url api_url",
    "Pass variables with --ae NAME=VALUE.": "secrets secret vault vaults env",
    "Pass files with the task's environment folder.": "volumes volume mounts",
    "Use registry_user and registry_password_env.": "registry_secret registry_auth registry_password",
    "Use --override-cpus and --override-memory-mb, or size.": "cpu cpus vcpu vcpus memory memory_mb machine_type",
    "Set docker_image in the task.": "image template template_id snapshot snapshot_name snapshot_id task_image",
    "The VM is renewed while Harbor runs.": ("sandbox_timeout_sec sandbox_timeout_secs sandbox_idle_timeout_secs timeout "
                                             "timeout_sec timeout_secs timeout_seconds timeout_minutes ttl ttl_seconds "
                                             "ttl_minutes max_lifetime_seconds auto_stop_interval_mins"),
    "Docker is set up in the VM.": "dind_image docker_ready_timeout_sec dockerd_wait_sec",
}
_HINT = {name: hint for hint, names in _HINTS.items() for name in names.split()}

# Errors that waiting does not solve.
_FINAL = set("""not_logged_in key_no_right environment_not_found not_found no_credit low_credit payment_required
vm_paused_no_credit account_suspended spending_limit permission_denied invalid_request not_supported
command_record_limit sandbox_stopped sandbox_failed not_open payments_closed network_blocked size_restricted
stored_limit key_limit traffic_limit name_taken file_not_found is_directory not_directory too_large""".split())
# Errors that waiting may solve: no room now, or something that is not ready yet.
_MEMORY = "memory_limit"  # The VMs of this account use all the memory it may have at once. The limit is in MB.
_FULL = {"server_busy", "running_limit", "capacity", "small_available", _MEMORY}
_SOON = set("""creates_paused too_many_requests rate_limited internet_pending not_ready sandbox_busy state_change_limit
network_unverified server_unreachable server_error timeout""".split())
# After these an order can still become a VM.
_UNSURE = {"timeout", "server_unreachable", "server_error", "not_ready"}
_LOST = {_LOST_CREATE}  # What the client says then.
# Errors that say something about one file or one request. After all other final ones the VM is of no more use.
_ASKED = {"file_not_found", "is_directory", "not_directory", "too_large", "invalid_request", "not_supported"}

_INSTALL = """set -eu
export DEBIAN_FRONTEND=noninteractive
if ! { command -v dockerd && docker compose version && docker buildx version && command -v unpigz; } \
    >/dev/null 2>&1; then
  printf '#!/bin/sh\\nexit 101\\n' >/usr/sbin/policy-rc.d
  chmod 755 /usr/sbin/policy-rc.d
  apt-get -qq -o Acquire::Retries=3 update
  apt-get -qq -o Acquire::Retries=3 install -y --no-install-recommends docker.io docker-compose-v2 docker-buildx pigz
  rm -f /usr/sbin/policy-rc.d
fi
docker info >/dev/null 2>&1 && exit 0
"""
_START = """mkdir -p /etc/docker /sys/fs/cgroup/harbor-docker
printf %s "$DAEMON" >/etc/docker/daemon.json
setsid sh -c 'echo $$ >/sys/fs/cgroup/harbor-docker/cgroup.procs
  echo -500 >/proc/self/oom_score_adj
  ulimit -n 524288
  exec dockerd' </dev/null >/var/log/harbor-docker.log 2>&1 &
for _ in $(seq 240); do
  docker info >/dev/null 2>&1 && exit 0
  sleep 0.25
done
tail -n 20 /var/log/harbor-docker.log
exit 1
"""


def _source(volume):
    """The path on this computer that a volume in a Compose file names. Empty if it names none."""
    if isinstance(volume, dict):
        return str(volume.get("source") or "") if volume.get("type") == "bind" else ""
    # Without a dot, slash or tilde it is the name of a volume. Without a colon there is no source.
    return re.match(r"(?:([./~][^:]*):)?", str(volume))[1] or ""


def _leaves(source, folder, root):
    """Whether the path, seen from the folder, is outside root. An absolute path is not in the VM, wherever it points."""
    return source.startswith(("/", "~")) or not (folder / source).resolve().is_relative_to(root)


def _hide(text, values, least=6):
    """The text with *** in place of each value of at least this length.

    Tools also print a value in one line, with its line breaks as \\n, or only one line of it.
    """
    forms = set()
    for value in map(str, values):
        if len(value) < least:
            continue
        parts = [value, *(part for part in (value.strip(), *value.splitlines()) if len(part) > 5)]
        forms.update(form for part in parts for form in (part, json.dumps(part)[1:-1], json.dumps(part, ensure_ascii=False)[1:-1]))
    # All at once and the longest first: a short value must not leave the rest of a longer one that begins with it.
    pattern = "|".join(map(re.escape, sorted(forms, key=len, reverse=True)))
    return re.sub(pattern, "***", text) if pattern else text


_POOL = ThreadPoolExecutor(max_workers=256, thread_name_prefix="gaara-harbor")
_SAID = set()
_SAYING = threading.Lock()
_OPEN = set()
_AGENTS = weakref.WeakValueDictionary()  # The folder of a trial: the VM its agent works in.


def _when(moment):
    """A time for people, in the time zone of this computer."""
    moment = datetime.fromtimestamp(moment).astimezone()
    return f"{moment:%b} {moment.day} at {moment:%H:%M %Z}"


class Refused(ValueError):
    """The task cannot run here. No VM was started."""


class ServerFull(RuntimeError):
    """There was no room for the VM within the time Harbor gives the start."""


class _Stopped(RuntimeError):
    pass


def _once(key, say, text):
    with _SAYING:
        if key not in _SAID:
            _SAID.add(key)
            say(text)


def _running():
    """How many VMs this process has now, without those that still start or are being deleted."""
    return sum(machine.box is not None and not machine.closing.is_set() for machine in list(_OPEN))


def _print(text):
    print(text, file=sys.stderr, flush=True)


@atexit.register
def _leave():
    for machine in list(_OPEN):
        machine.delete(wait=30)


class GaaraOptions(DockerOptions):
    """Options for --ek NAME=VALUE."""

    keep_containers: bool = Field(default=False, description="Keep the VM after the trial until its lifetime ends.")
    size: Optional[str] = Field(default=None, description="VM size by name. By default the smallest that fits the task.")
    registry: Optional[str] = Field(default=None, description="Image registry to log in to. By default Docker's own.")
    registry_user: Optional[str] = Field(default=None, description="User name for the image registry.")
    registry_password_env: Optional[str] = Field(
        default=None, description="NAME of the environment variable on this computer that holds the password.")
    ignore_disk: bool = Field(default=False, description="Start a task that asks for more disk than the VM has.")

    @model_validator(mode="after")
    def _login(self):
        if bool(self.registry_user) != bool(self.registry_password_env) or (self.registry and not self.registry_user):
            raise ValueError("Use registry_user and registry_password_env together.")
        if self.registry_password_env and not re.fullmatch(r"[A-Za-z_]\w*", self.registry_password_env):
            raise ValueError("registry_password_env takes the name of an environment variable, not the password.")
        return self


_ONE_BY_ONE = threading.Event()  # The service refuses parts at the same time, so this run sends no more of them.


class _Answer(http.client.HTTPResponse):
    whole = None  # Whether it was read to its end. Only then the next request can use the same connection.

    def close(self):
        if self.whole is None:
            self.whole = self.isclosed() or self.length == 0
        super().close()


class _Line:
    """One connection for all requests of a copy.

    The client opens a new one for each request. For a large copy that is several round trips for every part, and each
    new connection starts slowly. The VM takes one part after the other. But parts at the same time, each on a line of its
    own, share the time on the way between this computer and the service.
    """

    sent = 0  # When the last request had left this computer.
    once = False  # The client repeats a refused request for up to a minute. With this it does not, so that we hear of it.

    def __init__(self, box):
        self.path, self.client, self.open = box._path, copy.copy(box._client), None
        self.kind, self.client._connection = self._kept(self.client._connection), self._connect
        self.files = type(box.files)(self.invoke, None)

    def invoke(self, method, suffix, *args, replay=True, **kwargs):
        return self.client._request(method, self.path + suffix, *args, replay=replay and not self.once, **kwargs)

    def _kept(line, kind):
        class Kept(kind):
            response_class = _Answer
            answer = since = None

            def request(self, *args, **kwargs):
                self.answer = None
                super().request(*args, **kwargs)
                line.sent = time.monotonic()

            def getresponse(self):
                self.answer = super().getresponse()
                return self.answer

            def close(self):
                """The client calls this after each request."""
                if self.answer is not None and self.answer.whole and not self.answer.will_close:
                    self.since = time.monotonic()
                else:
                    super().close()
        return Kept

    def _connect(self, host, port, timeout):
        if self.open is None or self.open.sock is None or time.monotonic() - self.open.since > IDLE:
            self.close()
            self.open = self.kind(host, port, timeout=timeout)
        else:
            self.open.sock.settimeout(timeout)
        return self.open

    def close(self):
        if self.open is not None:
            self.open.answer = None
            self.open.close()


class _Shared:
    """The parts that all copies of this process have under way.

    The service takes a limited number of parts of one account at the same time. So each copy always has its one part, and
    more only while there are fewer than AT_MOST. Nobody waits here for a part to become free, so copies cannot wait for
    each other. Copies that begin later still get their one, so for one row it can be a few more.
    """

    def __init__(self):
        self.lock, self.taken = threading.Lock(), 0

    @property
    def free(self):
        return max(0, AT_MOST - self.taken)

    def add(self, count):
        with self.lock:
            self.taken += count

    def take(self, wanted):
        with self.lock:
            got = min(wanted, self.free)
            self.taken += got
            return got


_SHARED = _Shared()


class _Lines:
    """The requests for the parts of one copy: into the VM several at the same time, out of it one after the other.

    A part that failed is sent again alone. After a refusal this copy goes on one by one. If the service refuses the parts
    at once because it takes only one request for a VM at a time, all copies of this run do. If a command came in between, it
    may have kept the VM busy. Then the next copy tries again.
    """

    def __init__(self, machine):
        self.machine, self.lines, self.threads = machine, [_Line(machine.box)], None
        self.alone = machine.brief  # The rounds that save logs take their time.
        _SHARED.add(1)  # The one that this copy always has, until close().

    @property
    def one(self):
        return self.lines[0]

    @property
    def width(self):
        return 1 if self.alone or _ONE_BY_ONE.is_set() else min(TOGETHER, 1 + _SHARED.free)

    def run(self, acts):
        """The results in the order of the acts. If other copies have taken the free parts, they go in several rows."""
        found = []
        while len(found) < len(acts):
            more = _SHARED.take(min(len(acts) - len(found), self.width) - 1)
            jobs = []
            try:
                found += self._row(acts[len(found):len(found) + 1 + more], jobs)
            finally:
                _ended(jobs)  # After an error the others are still under way.
                _SHARED.add(-more)
        return found

    def _row(self, acts, jobs):
        """Each act gets a line of its own."""
        if len(acts) == 1:
            return [self.machine.retry(lambda _: self.machine.file(acts[0], self.one), part=True)]
        while len(self.lines) < len(acts):
            self.lines.append(_Line(self.machine.box))
        if self.threads is None:
            self.threads = ThreadPoolExecutor(TOGETHER)
            with self.machine.counting:
                self.machine.rows += 1
        for act, line in zip(acts, self.lines):
            jobs.append(self.threads.submit(self._part, act, line))
        return [job.result() for job in jobs]

    def _part(self, act, line):
        others = self.machine.calls[0]

        def go(attempt):
            if attempt:
                return self.machine.file(act, line)
            try:
                with self.machine.beside():
                    line.once = True
                    return act(line)
            except GaaraError as error:
                self.alone = self.alone or error.code != "server_unreachable"  # A connection can end at any time.
                if error.code == "sandbox_busy" and time.monotonic() - line.sent < AT_ONCE and others == self.machine.calls[0]:
                    _ONE_BY_ONE.set()
                    _once("parts", self.machine.logger.debug, "The service takes one part of a copy at a time.")
                raise
            finally:
                line.once = False
        return self.machine.retry(go, part=True)

    def close(self):
        try:
            if self.threads:
                self.threads.shutdown()
                with self.machine.counting:
                    self.machine.rows -= 1
            for line in self.lines:
                line.close()
        finally:
            _SHARED.add(-1)


class _NoVM(RuntimeError):
    """Harbor collects logs and results even if there never was a VM."""

    text = "The Gaara VM did not start, so there is nothing to copy."

    def __init__(self):
        super().__init__(self.text)

    @classmethod
    def once(cls):
        """A filter for a trial's log. Harbor would write a traceback for each thing that it cannot copy."""
        said = []

        def keep(record):
            if not (record.exc_info and isinstance(record.exc_info[1], cls)) and cls.text not in record.getMessage():
                return True
            said.append(record)
            record.msg, record.args, record.exc_info = cls.text, (), None
            return len(said) == 1
        return keep


class _Machine:
    """One VM. Every call may block, so the environment runs them in threads."""

    lifetime = LIFETIME
    patience = PATIENCE
    verifier = False  # The VM of a separate verifier. It starts when the agent's VM is gone.
    lost = None  # Why this VM cannot be used any more, if it was lost before its work was done.
    brief = False  # One try for each request.

    def __init__(self, logger, title):
        self.tag = uuid.uuid4().hex
        self.name = f"harbor-{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:22] or 'task'}-{self.tag[:8]}"
        self.logger = logger
        self.box = self.client = self.size = self.most = self.unfit = None
        self.asking = False
        self.unseen, self.late, self.known = 0, 0, set()  # Orders without an answer, until when to look for their VMs, and all VMs.
        self.later = []  # What the task's separate verifiers will need: (machine, needs, size).
        self.absent = set()  # What Harbor asked for and what its container does not have: (service, path).
        self.saver, self.copying, self.calls = None, set(), [0]  # Who brings logs here, the copies under way, and all calls.
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self.door, self.turn = threading.Lock(), threading.Lock()
        self.counting, self.held, self.room = threading.Lock(), False, threading.BoundedSemaphore(TOGETHER)
        self.parts, self.through = 0, 0  # Parts under way together, and when the last one got through.
        self.rows, self.first = 0, {}  # Copies that send several at once, and calls that go before their next parts: until when.
        self.received = []

    # Life
    def choose(self, needs, wanted):
        """Pick a size from what the service offers this account. Returns what create needs for it."""
        config = self.config
        sizes = [row for row in config.get("sizes") or () if isinstance(row, dict) and row.get("size")]
        account = Client()
        account._base = account._base.removesuffix("/sandboxes")
        try:
            limits = dict(account._request("GET", "/account")["limits"])
        except (KeyError, TypeError, ValueError):
            limits = {}
        except GaaraError as error:
            if error.code in _SOON:
                raise
            limits = {}  # An older service refuses a size only when the VM is created.
        allowed, self.most = limits.get("max_sizes"), limits.get("max_running")
        if isinstance(allowed, list):
            sizes = [row for row in sizes if row["size"] in allowed]
        sizes.sort(key=lambda row: (row.get("memory_mb") or 0, row.get("vcpu") or 0))
        if not sizes:
            raise Refused("The Gaara account has no VM size to use. No VM was started.")

        def show(row):
            units = {"vcpu": "CPUs", "memory_mb": "MB memory", "disk_gb": "GB disk"}
            return f"{row['size']} ({', '.join(f'{row[key]} {unit}' for key, unit in units.items() if row.get(key))})"

        cpus, memory, storage = (needs[name] or 0 for name in ("cpus", "memory", "storage"))
        texts = {"vcpu": f"{cpus:g} CPU{'s' * (cpus != 1)}", "memory_mb": f"{memory} MB memory", "disk_gb": f"{storage} MB disk"}
        least = {"vcpu": cpus, "memory_mb": memory and memory + RESERVE_MB, "disk_gb": storage / 1024}

        def lacks(row):
            return [texts[key] for key, asked in least.items() if row.get(key) and asked > row[key]]

        asks = ", ".join(texts[key] for key in ("vcpu", "memory_mb") if least[key])
        if wanted:
            row = next((row for row in sizes if row["size"] == wanted), None)
            if row is None:
                raise Refused(f"This Gaara account has no size {wanted!r}. Use one of: "
                              f"{', '.join(row['size'] for row in sizes)}. No VM was started.")
            short = lacks(row)
            why = f"Chosen by hand. A task asks for more: {', '.join(short)}." if short else "Chosen by hand."
        else:
            row = next((row for row in sizes if not lacks(row)), None)
            why = f"The smallest that fits a task with {asks}." if asks else "The smallest, the task asks for nothing."
            # Those with too little disk and enough of the rest, the one with most disk first.
            near = sorted((row for row in sizes if lacks(row) == [texts["disk_gb"]]), key=lambda row: -row["disk_gb"])
            if row is None and near and needs.get("ignore_disk"):
                row, why = near[0], f"It has the most disk. The task asks for {texts['disk_gb']}."
                _once(("disk", storage, row["size"]), self.logger.warning, self.too_little(storage, row["disk_gb"]))
            if row is None:
                switch = "If it needs less, start it anyway with --ek ignore_disk=true. " if near else ""
                raise Refused(f"The task is too large. It asks for {', '.join(lacks(sizes[-1]))}. The largest size "
                              f"of this Gaara account is {show(sizes[-1])}. The system keeps {RESERVE_MB} MB memory. "
                              f"{switch}No VM was started.")
        _once(("size", row["size"], bool(wanted)), self.logger.info, f"Gaara VM size {show(row)}. {why}")
        self.size, smaller = row, sizes[:sizes.index(row)][-1:]
        if not smaller:
            instead = "This account has no smaller size."
        elif wanted:
            instead = f"Use a smaller one, for example --ek size={smaller[0]['size']}."
        else:
            room = {"vcpu": ("cpus", 1, 0), "memory_mb": ("memory-mb", 1, RESERVE_MB), "disk_gb": ("storage-mb", 1024, 0)}
            less = " ".join(f"--override-{name} {smaller[0][key] * unit - kept}" for key, (name, unit, kept) in room.items()
                            if smaller[0].get(key) and least[key] > smaller[0][key])
            instead = (f"The task asks for {', '.join(lacks(smaller[0]))}. Leave it out with --exclude-task-name, or give it less "
                       f"with {less}. That fits size {smaller[0]['size']}, but it changes every task of the run.")
        self.unfit = f"Size {show(row)} does not fit this Gaara account on this server, even with no other VM. {instead}"
        return {"size": row["size"], "mode": "always"}

    @staticmethod
    def too_little(asked, there):
        return (f"The task asks for {round(asked / 1024, 1):g} GB disk, the Gaara VM has {there} GB. It starts anyway, as "
                "ignore_disk says. If its images and files need more, it fails with a full disk.")

    def open(self, needs, wanted, until):
        with self.lock:
            self.client = Client()
            began, order, failed, alone = time.monotonic(), None, 0, None
            while not self.closing.is_set():
                sent = False
                try:
                    if order is None:
                        self.config = self.client._request("GET", "/api/config", config="create")
                        for word in ("command_env", "lifetime", "labels"):
                            _create_options.require(self.config, word)
                        order = self.choose(needs, wanted)
                        self.look_ahead()
                        _OPEN.add(self)
                    else:
                        # An order without a good answer can still become a VM, even minutes later. Two would cost twice.
                        self.sweep()
                    self.asking = sent = True
                    self.unseen += 1
                    try:
                        self.box = self.client.create(self.name, timeout=self.lifetime, internet=True,
                                                      labels={"harbor": self.tag}, _deadline=until + 20, **order)
                    finally:
                        self.asking, self.late = False, time.monotonic() + LATE
                    self.saw(self.box.id)
                    return
                except GaaraError as error:
                    if error.sandbox_id:
                        self.saw(error.sandbox_id)
                    elif sent and error.code not in _UNSURE:
                        self.unseen -= 1
                    if error.code == "not_supported" and isinstance(error.__context__, GaaraError):
                        error = error.__context__  # The settings could not be read. This is why.
                    text = "Gaara did not answer." if error.message in _LOST else error.message
                    whose = "the verifier's" if self.verifier else "another"
                    never = error.code in ("running_limit", _MEMORY) and error.limit == 0
                    if error.code == _MEMORY and self.fits(error) == 0:
                        never, text = True, (f"Your Gaara account can use {error.limit} MB for VMs at once on this server, "
                                             f"but one VM of this size has {self.size['memory_mb']} MB.")
                    full = error.code in _FULL and not never
                    # A VM that was made and does not work costs money each time.
                    failed += not full and (error.code not in _SOON or error.sandbox_id is not None)
                    if never or error.code in _FINAL - {"name_taken"} or failed >= 4:
                        raise RuntimeError(f"The Gaara VM did not start. {text}") from None
                    now = time.monotonic()
                    again = now + min(60, max(1, error.retry_after or 5))
                    others = self.others(until) if full and (error.code == _MEMORY or 1 in (self.most, error.limit)) else None
                    if error.code != _MEMORY or others is not False:
                        alone = None
                    elif alone is None:
                        alone = now  # The VM that was in the way can be gone since the refusal. So one is not enough.
                    elif now - alone >= 5:
                        raise RuntimeError(f"The Gaara VM did not start. {self.unfit}") from None
                    if full:
                        self.settle(until)
                        advice = self.advice(error, others)
                        if alone is None:
                            _once(("full", self.verifier), self.logger.warning,
                                  f"Gaara has no room for {whose} VM right now ({error.code}). Waiting. {advice}")
                        _once(("full", self.verifier, error.code), self.logger.debug, f"The service's answer: {error.code}. {text}")
                    else:
                        _once(("soon", error.code), self.logger.warning, f"The Gaara VM cannot start yet. {text} Waiting.")
                if again >= until:
                    waited = f"{max(1, round((time.monotonic() - began) / 60))} min"
                    longer = (f"{'Grade the files' if self.verifier else 'Start it again'} later, or wait longer with "
                              "--environment-build-timeout-multiplier.")
                    if full:
                        what = "verifier" if self.verifier else "trial"
                        raise ServerFull(f"Gaara had no room for this VM for {waited}, so the {what} did not start. "
                                         f"{advice} {text} {longer}")
                    raise RuntimeError(f"The Gaara VM did not start within {waited}. {text} {longer}")
                self.closing.wait(max(0, again - time.monotonic()))
            raise _Stopped("The trial was stopped before its VM started.")

    def look_ahead(self):
        """Refuse a task now if its verifier could not start later, when the agent's work is done."""
        for machine, needs, wanted in self.later:
            machine.config = self.config
            try:
                machine.choose(needs, wanted)
            except Refused as error:
                raise Refused(f"The task's verifier needs a VM of its own. {error}") from None

    def settle(self, until, always=False):
        """A refusal comes at once, a VM takes seconds. Until the others have their answer, the number of VMs is too low."""
        until = min(until, time.monotonic() + 20)
        said = ("full", self.verifier)
        while (always or said not in _SAID) and any(machine.asking for machine in list(_OPEN)) and time.monotonic() < until:
            if self.closing.wait(0.1):
                return

    def others(self, until):
        """Whether the account has another VM that takes memory. None if that is not known, then a trial goes on waiting.

        The service gives the same answer if other VMs use the memory and if this size is too large even without them.
        """
        until = min(until, time.monotonic() + 10)
        self.settle(until - 5, always=True)
        if any(machine.asking for machine in list(_OPEN)):
            return None
        client = copy.copy(self.client)
        client._environment = None  # The limit counts the VMs of all environments.
        try:
            rows = client._request("GET", "", deadline=until)["sandboxes"]
            # A paused VM keeps its memory until the service has saved it to the drive.
            return any((row.get("labels") or {}).get("harbor") != self.tag and
                       (row.get("engine_state") or row["state"]) not in ("saved", "deleted") for row in rows)
        except (GaaraError, AttributeError, KeyError, TypeError):
            return None

    def fits(self, error):
        """How many VMs of this size the stated memory holds. None if one of the two numbers is missing."""
        each = self.size and self.size.get("memory_mb")
        return error.limit // each if each and error.limit and error.limit > 0 else None

    def advice(self, error, others=None):
        """How many trials fit: what this run has now, and the account's limit if the service states it."""
        now = _running()
        have = f"This run has {now or 'no'} VM{'s' * (now > 1)} now."
        if error.code == _MEMORY and others is False:
            return have
        shared = others or now  # Else nothing else runs, and fewer trials at once would not help.
        most = error.limit if error.code == "running_limit" else self.most
        most = most if type(most) is int and most > 0 else None
        if error.code == _MEMORY:
            fits = self.fits(error)
            if fits is None or fits == 1 and not shared:
                most = None  # Memory is what is short, so the number of VMs alone would be a wrong hint.
            elif most is None or fits <= most:
                return (f"{have} Your Gaara account can use {error.limit} MB for VMs at once on this server: "
                        f"use -n {fits} for this size.")
        if most is None:
            return f"{have} If this happens often, run fewer trials at once with -n."
        limit = f"{have} This Gaara account can run {most} VM{'s' * (most != 1)} at once, its other VMs included"
        return f"{limit}: use -n {most}{' or less' * (most != 1)}." if most > 1 or shared else f"{limit}."

    @staticmethod
    def remove(box):
        try:
            box.delete()
        except GaaraError as error:
            if error.code != "not_found":
                raise

    def saw(self, identifier):
        if identifier not in self.known:
            self.known.add(identifier)
            self.unseen = max(0, self.unseen - 1)

    def sweep(self):
        for box in self.client.list(labels={"harbor": self.tag}):
            if box.state != "deleted":
                self.remove(box)
                self.saw(box.id)

    def renew(self):
        """The start of a command also holds the VM for a moment, and a copy starts many. Then ask again at once."""
        with self.alone():
            for left in range(9, -1, -1):
                try:
                    return self.box.set_lifetime(timeout=self.lifetime)
                except GaaraError as error:
                    if error.code != "sandbox_busy" or not left or self.closing.wait(0.3):
                        raise

    @contextlib.contextmanager
    def alone(self):
        """The service refuses a file or a renewal while another one for this VM is under way. Whoever waits here is next.

        So the parts of a long copy let the renewal through. A call that hangs on a lost line does not hold up the others.
        Where parts go together the service has a row of its own, so nothing waits here until all of them have arrived.
        """
        with self.door:
            mine = self.turn.acquire(timeout=0 if self.parts and not _ONE_BY_ONE.is_set() else 5)
        try:
            yield
        finally:
            if mine:
                self.turn.release()

    @contextlib.contextmanager
    def beside(self):
        """For a part that goes together with others. A command that was refused goes first."""
        while max(list(self.first.values()), default=0) > time.monotonic() and not self.closing.wait(0.05):
            pass
        with self.room:
            with self.door, self.counting:
                if not self.parts:
                    self.held = self.turn.acquire(timeout=5)
                self.parts += 1
            try:
                yield
            finally:
                with self.counting:
                    self.parts -= 1
                    if not self.parts and self.held:
                        self.turn.release()

    def delete(self, wait=300):
        """Delete the VM, also when the answer to its creation was lost. Then it can appear only after the first look."""
        self.closing.set()
        with self.lock:
            if self not in _OPEN:
                return
            until, attempt = time.monotonic() + wait, 0
            while True:
                attempt += 1
                try:
                    if self.box is not None:
                        self.remove(self.box)
                    if self.box is None or self.unseen:
                        self.sweep()
                    now = time.monotonic()
                    if not self.unseen or now >= min(until, self.late):
                        _OPEN.discard(self)
                        if self.unseen and (self.box is None or now < self.late):
                            self.logger.warning(
                                f"An order for the Gaara VM {self.name} got no answer, and no VM came from it so far. If one still "
                                "comes, delete it in the dashboard. Otherwise it ends by itself within "
                                f"{self.lifetime // 60} minutes.")
                        return
                except GaaraError as error:
                    if time.monotonic() >= until or error.code == "not_logged_in":
                        _OPEN.discard(self)
                        self.logger.warning(
                            f"Could not delete the Gaara VM {self.name}. {error.message} Delete it in the dashboard. "
                            f"Otherwise it ends by itself within {self.lifetime // 60} minutes.")
                        return
                time.sleep(min(10, attempt))

    def keep(self):
        _OPEN.discard(self)

    # Calls
    def retry(self, act, part=False):
        """Repeat a call that is safe to repeat. The work in the VM goes on meanwhile. A part waits while others get through."""
        until, attempt, away, began = time.monotonic() + self.patience, 0, None, time.time()
        while True:
            if self.closing.is_set():
                raise _Stopped("The trial was stopped.")
            try:
                result = act(attempt)
                self.first.pop(act, None)
                if part:
                    self.through = time.monotonic()
                if away and time.monotonic() - away > 60:
                    self.logger.warning(f"The Gaara VM {self.name} answers again.")
                    _SAID.discard(("away", self.name))
                return result
            except GaaraError as error:
                attempt += 1
                now = time.monotonic()
                if error.code in _FINAL and attempt >= 3:
                    text = (f"The Gaara VM {self.name} is gone." if error.code == "not_found" else
                            f"The Gaara VM {self.name} refused a call. {error.message}")
                    if error.code not in _ASKED:
                        self.lost = text = f"{text} {self.reason(began)}"
                    raise RuntimeError(text) from None
                if now >= until and not (part and now < self.through + self.patience):
                    self.lost = (f"No connection to the Gaara VM {self.name} for {self.patience // 60} minutes. "
                                 f"{error.message} {self.reason(began)}")
                    raise RuntimeError(self.lost) from None
                if away is None:
                    away = now
                elif now - away > 60:
                    _once(("away", self.name), self.logger.warning,
                          f"No good answer from the Gaara VM {self.name} for a minute. {error.message} The work there "
                          f"goes on. Trying again for up to {self.patience // 60} minutes.")
                pause = max(min(30, 0.25 * 2 ** min(attempt, 8)), error.retry_after or 0)
                if self.rows and not part and error.code == "sandbox_busy":
                    pause = max(0.3, error.retry_after or 0)
                    self.first[act] = now + pause + 1
                self.closing.wait(pause)

    def reason(self, since):
        """Why the VM is lost, as far as the service or this computer knows, and what was saved before."""
        try:
            facts = self.client._request("GET", self.box._path, replay=False, deadline=time.monotonic() + 10)
        except (AttributeError, GaaraError):
            facts = {}
        words = {"timeout": "It reached the end of its lifetime.", "idle_timeout": "It was deleted because it was idle.",
                 "requested": "It was deleted by a request, for example in the dashboard."}
        said = facts.get("failure") or facts.get("pause_message") or words.get(facts.get("end_reason"))
        if not isinstance(said, str) or not said.isprintable() or len(said) > 300:
            said = f"There was no good answer since {_when(since)}."
        return f"{said} {self.saver.lost() if self.saver else ''}".strip()

    def call(self, request, line=None):
        """One short call of the helper in the VM. Its content goes as an environment value, never as an argument."""
        if self.box is None:
            raise _NoVM
        done, self.received = self.received, []
        body = _payload(["python3", "-ISB", "-c", _GUEST], 30, True, 30)
        body["env"] = {"HARBOR_CALL": json.dumps({"base": _BASE, "done": done, **request})}
        if len(body["env"]["HARBOR_CALL"]) > CALL + 5000:
            raise ValueError("The environment variables of one command are over 60 KB.")

        def act(attempt):
            self.calls[0] += 1
            reply = _call(line.invoke if line else self.box._invoke, "POST", "/exec", body,
                          poll=self.brief or self.rows > 0)  # The client repeats a refused call itself, and nobody hears of it.
            if reply.get("exit_code") != 0:
                # Only errors of the system are safe to show. Others could repeat what the helper was given.
                last = (reply.get("stderr") or "").strip().rpartition("\n")[2]
                last = last if re.match(r"(OS|FileNotFound|Permission)Error", last) else last.partition(":")[0]
                if attempt >= 3:
                    raise RuntimeError(f"The helper in the Gaara VM {self.name} failed. {last}")
                body["command_id"] = str(uuid.uuid4())
                raise GaaraError("server_error", "The helper in the VM failed.")
            return json.loads(reply["stdout"])
        return self.retry(act)

    def begin(self, name, spec):
        """The first request of a job. A long command text goes as a file, environment values never do."""
        request = {"id": name, "spec": spec}
        if len(json.dumps(request)) > CALL and "argv" in spec:
            text = json.dumps(spec["argv"]).encode()
            self.call({})
            self.retry(lambda _: self.file(self.box.files.write, f"{_BASE}/{name}.argv", text))
            request = {"id": name, "spec": {key: value for key, value in spec.items() if key != "argv"}, "argv_file": True}
        return request

    def file(self, act, *args, **kwargs):
        with self.alone():
            return act(*args, **kwargs)

    def end(self, name):
        self.call({"id": name, "stop": True, "wait": 15})

    @contextlib.contextmanager
    def copies(self):
        """Large or small, a copy goes before the rounds that bring logs here."""
        mark = object()
        self.copying.add(mark)
        try:
            yield
        finally:
            self.copying.discard(mark)

    def receive(self, spec, target, name=None):
        """Copy a job's output to a file object. Whole parts use the file route, which is faster."""
        with self.copies():
            self._receive(spec, target, name or uuid.uuid4().hex)

    def _receive(self, spec, target, name):
        began, whole = time.monotonic(), hashlib.sha256()
        reply = self.call({"id": name, "spec": spec, "wait": 20, "room": 512 * 1024})
        data, offset = base64.b64decode(reply["data"]), 0
        if reply["exit"] and len(data) == reply["size"]:
            target.write(data)
            whole.update(data)
            offset = len(data)
        lines = _Lines(self)
        lines.alone = True
        try:
            offset = self._parts(name, lines, reply, offset, target, whole)
        finally:
            lines.close()
        self.copied(offset, "out of", began)

    def _parts(self, name, lines, reply, offset, target, whole):
        def get(number):
            path = "/files/raw?path=" + _path(f"{_BASE}/{name}/o.{number}")
            return lambda line: line.invoke("GET", path, binary=True, replay=not self.brief)

        while not (reply["exit"] and offset == reply["size"]):
            while True:
                first, size = offset // PART, reply["size"]
                there = -(-size // PART) if reply["exit"] else size // PART
                # The VM hears after every fourth part what it can delete.
                last = min(there, first + lines.width, (first // 4 + 1) * 4)
                if last <= first or offset == size:
                    break
                for data in lines.run([get(number) for number in range(first, last)]):
                    if len(data) != min(PART, size - offset):
                        raise RuntimeError("A copy out of the VM was cut short.")
                    target.write(data)
                    whole.update(data)
                    offset += len(data)
                if last % 4 == 0:
                    break
            reply = self.call({"id": name, "offset": offset, "wait": 0 if reply["exit"] else 20}, lines.one)
        self.received.append(name)
        if reply["exit"].get("error"):
            raise RuntimeError(reply["exit"]["error"])
        if reply["exit"].get("sum") != whole.hexdigest():
            raise RuntimeError(f"A copy out of the Gaara VM {self.name} is not the same as in the VM.")
        return offset

    def copied(self, size, way, began):
        """A large copy can take most of a trial's time after the agent's work. So say what it was."""
        if size >= 100e6:
            seconds = max(0.1, time.monotonic() - began)
            self.logger.info(f"Copied {size / 1e6:.0f} MB {way} the Gaara VM in {seconds:.0f} s, {size / 1e6 / seconds:.0f} MB/s.")

    def send(self, spec, write):
        """Give a job its input while `write` makes it, so no second copy exists on either side."""
        pipe, began = _Pipe(self, spec), time.monotonic()
        try:
            with self.copies():
                write(pipe)
                pipe.finish()
            self.copied(pipe.count * PART, "into", began)
        except BaseException:
            if pipe.name and not self.closing.is_set():
                self.end(pipe.name)
            raise
        finally:
            pipe.close()


class _Pipe:
    def __init__(self, machine, spec):
        self.machine, self.spec = machine, spec
        self.data, self.count, self.name = bytearray(), 0, None
        self.lines, self.batch, self.whole = None, [], hashlib.sha256()

    def close(self):
        if self.lines:
            self.lines.close()

    def write(self, data):
        self.data += data
        while len(self.data) >= PART:
            self.part(bytes(self.data[:PART]))
            del self.data[:PART]
        return len(data)

    def part(self, data):
        machine = self.machine
        if self.name is None:
            self.name = uuid.uuid4().hex
            machine.call({"id": self.name, "spec": {**self.spec, "input": True}})
            self.lines = _Lines(machine)
        self.batch.append(data)
        if len(self.batch) >= self.lines.width or (self.count + len(self.batch)) % 4 == 0:
            self.flush()

    def flush(self):
        machine, batch, self.batch = self.machine, self.batch, []

        def put(number, data):
            return lambda line: line.files.write(f"{_BASE}/{self.name}/i.{number}", data)
        if batch:
            self.lines.run([put(number, data) for number, data in enumerate(batch, self.count)])
        for data in batch:
            self.whole.update(data)
        self.count = count = self.count + len(batch)
        while batch and count % 4 == 0:  # At most 12 parts wait in the VM, however slow the reader is.
            reply = machine.call({"id": self.name, "ready": {"count": count}, "taken": count - 8, "wait": 20}, self.lines.one)
            self.check(reply)
            if reply["taken"] >= count - 8:
                break

    def check(self, reply):
        if reply["exit"]:
            raise RuntimeError(reply["exit"].get("error") or "A copy into the VM ended early.")

    def finish(self):
        machine, data = self.machine, bytes(self.data)
        if self.name is None and len(data) <= INLINE:
            self.name = uuid.uuid4().hex
            reply = machine.call({"id": self.name, "spec": {**self.spec, "data": base64.b64encode(data).decode()},
                                  "wait": 20, "room": 65536, "enough": 2**60})
        else:
            if data:
                self.part(data)
            self.flush()
            reply = machine.call({"id": self.name, "ready": {"count": self.count, "end": True}, "wait": 20,
                                  "room": 65536, "enough": 2**60})
        while not reply["exit"]:
            reply = machine.call({"id": self.name, "wait": 20, "room": 65536, "enough": 2**60})
        machine.received.append(self.name)
        end = reply["exit"]
        if end.get("error") or end["code"]:
            text = base64.b64decode(reply["data"]).decode(errors="replace").strip()
            raise RuntimeError(end.get("error") or text or f"exit code {end['code']}")
        # Without a sum the reader had enough before the end, as tar has when only zeros follow.
        if self.lines and end.get("sum", self.whole.hexdigest()) != self.whole.hexdigest():
            raise RuntimeError(f"A copy into the Gaara VM {machine.name} is not the same as on this computer.")


def _trace(path):
    """What tells whether a file here is still the one that was written. None if there is none."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _at_loss(path, here):
    name = PurePosixPath(path)
    return here.with_name(f"{name.stem}-at-loss{name.suffix}")


class _Saver:
    """Brings what is new in Harbor's log folders to this computer about once a minute, while a command runs.

    Harbor collects these folders at the end, as always. This is for a VM that is lost before. So everything else goes first,
    a round that fails is no error, and what the rounds wrote steps aside when Harbor collects. Then Harbor finds here
    exactly what it would find without them, and no score that they brought can become the result or look like it.
    """

    def __init__(self, machine, folders, root, logger):
        self.machine, self.folders, self.root, self.logger = machine, folders, Path(root).resolve(), logger
        # Path in the container: (path here, its trace, whether it is complete), and in aside also where it is now.
        self.mine, self.aside = {}, {}
        self.made, self.others, self.collected = set(), set(), set()
        self.since = self.at = None  # The last round that is in place here, and when it began.
        self.brought, self.late = 0, False
        self.turn, self.hands, self.over = 0, 0, False
        self.lock = threading.RLock()

    # A round
    def round(self):
        machine, name, began, data = self.machine, uuid.uuid4().hex, time.time(), io.BytesIO()
        with self.lock:
            turn, since, room = self.turn, self.since, min(SAVE_ROUND, SAVE_TRIAL - self.brought)
            # What Harbor has collected is not brought again. After a step it empties the folder here, then a new step begins.
            self.collected = {path for path in self.collected if any(self._here(path).iterdir())}
            folders = []
            for folder in self.folders:
                if folder["path"] not in self.collected:
                    start = folder["path"] + "/"
                    never = sorted(path[len(start):] for path in self.others if path.startswith(start))[:100]
                    folders.append({**{key: value for key, value in folder.items() if key != "here"}, "never": never})
        if room <= 0:
            _once(("saved", machine.name), self.logger.info, f"{SAVE_TRIAL // MIB} MB of logs were saved while the commands ran. "
                  "No more of them are saved before the end. Then Harbor collects all of them, as always.")
        if (not folders or room <= 0 or self.hands or self.over or machine.lost or machine.calls[0] > SAVE_CALLS
                or shutil.disk_usage(self.root).free < 1024 * MIB):
            return

        def once(act, part=False):
            if self.turn != turn or machine.copying or machine.closing.is_set() or machine.door.locked():
                raise _Stopped("Something else goes first.")
            return act(0)
        guest = copy.copy(machine)
        guest.brief, guest.retry, guest.received, guest.copying = True, once, [], set()
        try:
            guest.receive({"kind": "news", "socket": _SOCKET, **self.where, "folders": folders, "since": since, "round": room,
                           "file": SAVE_FILE, "files": SAVE_FILES, "timeout": 40}, data, name)
        finally:
            machine.received.append(name)
            self.brought += data.tell()
        data.seek(0)
        with self.lock:
            if self.turn == turn:
                self.since = None  # If something fails now, the next round brings everything again.
                self.place(data, since is None)
                self.since, self.at = name, began

    def place(self, data, anew):
        pieces, seen = [], set()
        while line := data.readline():
            item = json.loads(line)
            if "bytes" in item:
                pieces.append(data.read(item["bytes"]))
            elif "gone" in item:
                self.remove(item["gone"])
            elif "path" in item:
                seen.add(item["path"])
                self.write(item, pieces)
                pieces = []
            else:
                self.late = item["waits"] > 0
                if anew and not self.late:
                    for path in set(self.mine) - seen:
                        self.remove(path)
                for path in item["left"]:
                    _once(("large", self.machine.name, path), self.logger.info,
                          f"{path} is too large to be saved while the command runs. Harbor collects it at the end, as always.")
                if item["more"]:
                    _once(("many", self.machine.name), self.logger.info, f"The log folders hold more than {SAVE_FILES} files. "
                          "The others are not saved while the command runs. Harbor collects them at the end, as always.")

    def write(self, item, pieces):
        """Put one file in place, or its new end. It has its name only when it is complete, so it can be read at any moment."""
        path, old = item["path"], self.mine.get(item["path"])
        if old and _trace(old[0]) != old[1]:
            del self.mine[path]  # Somebody else changed or removed it. If there is one, it is not touched any more.
            old = None
        temp = None
        try:
            folder = next(folder for folder in self.folders if path.startswith(folder["path"] + "/"))
            target = validated_download_path(folder["here"], *path[len(folder["path"]) + 1:].split("/"))
            if os.path.lexists(target) and not (old and old[0] == target):
                raise FileExistsError
            if item["start"] != (old[1][1] if old and item["start"] else 0):
                raise EOFError
            for parent in reversed([target.parent, *target.parent.parents]):
                if not parent.exists():
                    parent.mkdir()
                    self.made.add(parent)
            temp, whole = target.parent / f".gaara-{uuid.uuid4().hex[:12]}", hashlib.sha256()
            with open(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600), "wb") as file:
                if item["start"]:
                    with open(old[0], "rb") as before:
                        while piece := before.read(MIB):
                            whole.update(piece)
                            file.write(piece)
                for piece in pieces:
                    whole.update(piece)
                    file.write(piece)
            if whole.hexdigest() != item["sum"]:
                raise EOFError
            whole = item["whole"] or bool(old and old[2])
            if whole:
                os.replace(temp, target)
                if old and old[0] != target:
                    old[0].unlink()
                temp = target
            elif old:
                old[0].unlink()
            self.mine[path], temp = (temp, _trace(temp), whole), None
        except EOFError:
            raise RuntimeError("The files here are not those of the last round.") from None
        except (OSError, RuntimeError, ValueError) as error:
            if getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
                raise
            self.others.add(path)  # A name that this computer cannot have, or a file that Harbor or the agent wrote here.
        finally:
            if temp:
                temp.unlink(missing_ok=True)

    def remove(self, path):
        here, trace, _ = self.mine.pop(path, (None, None, None))
        if here and _trace(here) == trace:
            here.unlink()

    # Harbor collects
    def _here(self, path):
        return next(folder["here"] for folder in self.folders if folder["path"] == path)

    def _meant(self, path, here, source, target):
        return target in (here, *here.parents) or source is not None and f"{path}/".startswith(f"{source}/")

    def concerns(self, source, target):
        return any(self._meant(folder["path"], folder["here"], source, target) or folder["here"] in target.parents
                   for folder in self.folders)

    def step_aside(self, source, target):
        """Stop a round and wait for its last file. Then put away what the rounds wrote where Harbor writes now."""
        with self.lock:
            self.turn, self.hands = self.turn + 1, self.hands + 1
            for path, (here, trace, whole) in list(self.mine.items()):
                if self._meant(path, here, source, target):
                    del self.mine[path]
                    if _trace(here) == trace:
                        away = self.root / ".gaara-logs" / here.relative_to(self.root)
                        away.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(here, away)
                        self.aside[path] = here, away, whole
            self.tidy()

    def came(self, source, target, good):
        """Harbor has what it wanted, or could not get it. Then the last saved state comes back if nobody needs the folder."""
        with self.lock:
            self.hands -= 1
            if good:
                for path, (here, away, _) in list(self.aside.items()):
                    if self._meant(path, here, source, target):
                        del self.aside[path]
                        away.unlink(missing_ok=True)
                self.collected.update(folder["path"] for folder in self.folders if folder["path"] == source)
            elif self.machine.lost:
                self.back()

    def back(self):
        for path, (here, away, whole) in self.aside.items():
            if whole and not os.path.lexists(here) and away.exists():
                here.parent.mkdir(parents=True, exist_ok=True)
                os.replace(away, here)
                self.mine[path] = here, _trace(here), whole
        self.aside = {}
        shutil.rmtree(self.root / ".gaara-logs", ignore_errors=True)
        self.no_score()

    def tidy(self):
        """Remove the folders that only the rounds needed."""
        for folder in sorted(self.made, reverse=True):
            with contextlib.suppress(OSError):
                folder.rmdir()
                self.made.discard(folder)

    def close(self):
        """The end of the trial. Only a lost VM, or a folder that could not be collected, leaves files of the rounds here."""
        with self.lock:
            self.turn, self.over = self.turn + 1, True
            for path, (_, _, whole) in list(self.mine.items()):
                if not self.machine.lost or not whole:
                    self.remove(path)
            self.back()
            self.tidy()

    def _scores(self, files):
        """The files that Harbor takes for the result: (path in the container, path here, its trace)."""
        names = {f"{folder['path']}/{name}" for folder in self.folders for name in folder["always"]}
        return [(path, here, trace) for path, (here, trace, whole) in sorted(files.items()) if whole and path in names]

    def no_score(self):
        """What a round brought may be from the middle of the tests. So a score that stays here gets a name that says so."""
        for path, here, trace in self._scores(self.mine):
            other = _at_loss(path, here)
            if here != other and _trace(here) == trace:
                if os.path.lexists(other):
                    self.remove(path)
                else:
                    os.replace(here, other)
                    self.mine[path] = other, _trace(other), True

    def lost(self):
        """The VM is gone. What is saved, for the text that the user sees. A round that is under way brings nothing more."""
        with self.lock:
            self.turn += 1
            self.no_score()
            return self.words()

    def words(self):
        with self.lock:
            files = {**self.aside, **self.mine}
            count = sum(whole for *_, whole in files.values())
            if not count:
                return "No logs were saved before."
            names = [_at_loss(path, here).name for path, here, _ in self._scores(files)]
            return (f"The logs until {_when(self.at)} are saved: {count} file{'s' * (count > 1)} in {self.root}."
                    + (" Some of them are older." if self.late else "")
                    + (f" {' and '.join(names)} {'are' if len(names) > 1 else 'is'} not a score, the result was lost with the VM."
                       if names else ""))


class _Transfer(UnixOps):
    """File copies between this computer and a service in the VM."""

    async def upload_file(self, source_path, target_path):
        source = Path(source_path)
        parent, name = self._container_file_target(source, target_path)
        if not target_path.endswith("/"):
            found = await self._env._as_root('if [ -d "$0" ]; then echo folder; else mkdir -p "$1"; fi', target_path, parent)
            if found == "folder":
                parent, name = target_path, source.name
        else:
            await self._env._as_root('mkdir -p "$0"', parent)
        await self._env._put(parent, [(source, name)])

    async def _copy_dir_in(self, source_dir, target_dir):
        source = Path(source_dir)
        if not source.is_dir():
            raise FileNotFoundError(f"The folder {source} does not exist.")
        await self._env._as_root('mkdir -p "$0"', target_dir)
        await self._env._put(target_dir, ((path, path.relative_to(source).as_posix()) for path in source.rglob("*")))

    async def _copy_out(self, service, source_path, target):
        with tempfile.TemporaryFile() as archive:
            await self._env._get(service, source_path, archive)
            await asyncio.to_thread(extract_file, archive, target)

    async def _archive_dir(self, service, source_dir, archive):
        await self._env._get(service, source_dir.rstrip("/") + "/.", archive)


def _pack(files, reset):
    def write(pipe):
        with tarfile.open(fileobj=pipe, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for path, name in files:
                if not path.is_socket():
                    tar.add(path, arcname=name, recursive=False, filter=reset)
    return write


class Gaara(DockerEnvironment):
    """Harbor's Docker environment, with Docker in a Gaara VM instead of on this computer."""

    options_model = GaaraOptions
    options: GaaraOptions

    # This VM gives a task one container on the VM's own network or on none.
    _networks = False

    # Before a VM starts
    @staticmethod
    def type():
        return "gaara"

    @classmethod
    def parse_options(cls, kwargs=None):
        known = set(GaaraOptions.model_fields)
        hints = [f"  Unknown option '{name}'. {_HINT[name]}" for name in kwargs or () if name not in known and name in _HINT]
        if hints:
            raise ValueError("Options that gaara does not have:\n" + "\n".join(hints))
        return super().parse_options(kwargs)

    @classmethod
    def preflight(cls, kwargs=None):
        options = cls.parse_options(kwargs)
        if not os.environ.get("GAARA_API_KEY"):
            raise SystemExit("Set GAARA_API_KEY to a Gaara API key and try again.")
        cls._password(options)
        _once("notice", _print, NOTICE)

    @staticmethod
    def _password(options):
        name = options.registry_password_env
        if name and not os.environ.get(name):
            raise SystemExit(f"The environment variable {name} is empty. It should hold the image registry password.")
        return os.environ[name] if name else None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._made_with = kwargs
        super().__init__(*args, **kwargs)
        if kwargs.get("logger"):
            kwargs["logger"].addFilter(_NoVM.once())
        self._platform = _Transfer(self)
        self._image_build_locks = {}  # Each VM builds for itself, so trials need not wait for each other.
        self._machine = _Machine(self.logger, self.environment_name)
        self._tasks = set()
        self._renewal = self._saving = None
        self._commands = 0  # Commands of Harbor that run now.

    def _requires_egress_control(self, **policies: Any) -> bool:
        return self._networks and super()._requires_egress_control(**policies)

    @property
    def capabilities(self):
        own = {"windows": False, "mounted": False}
        if not self._networks:
            own["disable_internet"] = True
        return super().capabilities.model_copy(update=own)

    def _trial(self):
        try:
            return json.loads(self.trial_paths.config_path.read_text())
        except (OSError, ValueError):
            return {}

    def _task_folder(self):
        """A step's verifier has its files in steps/NAME/tests, everything else is directly in the task's folder."""
        return next((folder for folder in self.environment_dir.parents[:3] if (folder / "task.toml").is_file()), None)

    def _task(self):
        try:
            return TaskConfig.model_validate_toml((self._task_folder() / "task.toml").read_text())
        except (OSError, TypeError, ValueError):
            return None

    def _is_verifier(self):
        return "__verifier__" in self.session_id

    def _verifiers(self, task):
        """The environments that Harbor will make for separate verifiers, to find out now whether they can work."""
        try:
            trial = TrialConfig.model_validate_json(self.trial_paths.config_path.read_text())
            parts = trial.agent, trial.environment, trial.verifier
        except (OSError, ValueError):
            parts = AgentConfig(), EnvironmentConfig(), VerifierConfig()
        if self._is_verifier() or task is None or parts[2].disable:
            return []
        found = []
        for step in task.steps or [None]:
            definition = resolve_verifier_environment_definition(
                task, TaskPaths(self._task_folder()), step, validate_inputs=False)
            if definition is None:
                continue
            plan = resolve_trial_network_plan(task, *parts, step, verifier_mode=VerifierEnvironmentMode.SEPARATE,
                                              env_config=definition.config)
            try:
                env = type(self)(**{
                    **self._made_with, "environment_dir": definition.directory, "task_env_config": definition.config,
                    "session_id": self.session_id + "__verifier__", "mounts": None, "extra_docker_compose": [],
                    "network_policy": plan.verifier_env_baseline, "phase_network_policies": [plan.verifier_phase]})
                env.validate_network_policy_support(plan.verifier_env_baseline)
                if plan.verifier_phase != plan.verifier_env_baseline and not env.capabilities.dynamic_network_policy:
                    raise ValueError("It changes its network rule while it runs.")
                env._refuse()
            except Exception as error:
                text = str(error).removesuffix("No VM was started.").strip()
                raise Refused(f"The task's separate verifier cannot run here. {text} No VM was started.") from None
            found.append(env)
        return found

    def _refuse(self):
        """Say what cannot work before a VM costs money."""
        task = self._task()
        separate = VerifierEnvironmentMode.SEPARATE
        if not _SEPARATE_VERIFIER and (self._is_verifier() or task and (
                resolve_task_verifier_mode(task) == separate
                or any(resolve_step_verifier_mode(task, step) == separate for step in task.steps or ()))):
            raise Refused("Gaara does not run tasks with a separate verifier environment yet. No VM was started.")
        # Harbor cuts the name of a separate verifier's environment to 63 characters. Then _is_verifier could not know it.
        trial = self.session_id.removesuffix("__env")
        names = [step.name for step in task.steps or () if resolve_step_verifier_mode(task, step) == separate] if task else []
        names += ["trial"] if task and resolve_task_verifier_mode(task) == separate else []
        if not self._is_verifier() and len(trial) > 43 and any(len(f"{trial}__verifier__{name}") > 63 for name in names):
            raise Refused(f"The trial name {trial} is too long for a task with a separate verifier. Use at most 43 characters. "
                          "No VM was started.")
        if self._uses_compose and not self._networks and not self._only_main():
            raise Refused("Gaara runs tasks with one container. This task brings its own Docker Compose file. "
                          "No VM was started.")
        mounts = [mount.get("source") for mount in self._host_mounts if mount.get("type") == "bind"]
        for source in mounts + self._outside():
            raise Refused(f"The mount of {source} needs a folder of this computer in the VM. "
                          "Put the files in the task's environment folder. No VM was started.")
        hours = self._agent_seconds(task) / 3600
        if hours >= 6:
            _once("long", self.logger.warning, LONG_NOTICE.format(hours=round(hours, 1)))

    def _only_main(self):
        """A Compose file that only changes main is still one container. Networks, variables and other files need more."""
        return self._user_service_explicit_networking() == {MAIN_SERVICE_NAME: False} and not any(
            re.search(r"\$|\b(include|extends)\b", path.read_text()) for path in self._user_compose_paths())

    def _outside(self):
        """Mounts in the Compose files from outside the task's environment folder. In the VM they would be empty."""
        root, found = self.environment_dir.resolve(), []
        for path in self._user_compose_paths():
            for service in ((yaml.safe_load(path.read_text()) or {}).get("services") or {}).values():
                for volume in (service or {}).get("volumes") or ():
                    if _leaves(_source(volume), root, root):
                        found.append(_source(volume))
        return found

    def _agent_seconds(self, task):
        trial = self._trial()
        agent = trial.get("agent") or {}
        base = agent.get("override_timeout_sec") or (task and task.agent.timeout_sec) or 0
        return min(base, agent.get("max_timeout_sec") or base) * self._multiplier(trial, "agent")

    @staticmethod
    def _multiplier(trial, name):
        own = trial.get(name + "_timeout_multiplier")
        return own if own is not None else trial.get("timeout_multiplier", 1)

    # Threads
    async def _thread(self, act, *args):
        return await asyncio.get_running_loop().run_in_executor(_POOL, act, *args)

    async def _finish(self, act, *args, wait=20):
        """Let this end even if the trial is cancelled, but do not hold the trial for long."""
        task = asyncio.ensure_future(self._thread(act, *args))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda task: task.cancelled() or task.exception())
        await asyncio.wait({task}, timeout=wait)

    # Jobs in the VM
    async def _job(self, spec, on_output=None):
        """Run one command to its end. It goes on in the VM while the connection is away."""
        machine, name = self._machine, uuid.uuid4().hex
        chunks, line, offset, calls = [], bytearray(), 0, 0
        try:
            request = await self._thread(machine.begin, name, spec)
            while True:
                # Fewer calls after a while: a VM keeps a record of each one.
                soon = 60 if on_output is None else 2 if calls < 300 else 5
                reply = await self._thread(machine.call, {**request, "offset": offset, "wait": 20, "soon": soon,
                                                          "room": 512 * 1024})
                request, calls = {"id": name}, calls + 1
                data = base64.b64decode(reply["data"])
                offset += len(data)
                chunks.append(data)
                last = reply["exit"] and offset == reply["size"]
                if on_output:
                    line += data
                    *whole, rest = bytes(line).split(b"\n")
                    line = bytearray(rest)
                    for text in [text + b"\n" for text in whole] + ([rest] if last and rest else []):
                        await on_output(text.decode(errors="replace"), "stdout")
                if last:
                    break
        except BaseException:
            if not machine.closing.is_set():
                await self._finish(machine.end, name)
            raise
        machine.received.append(name)
        end = reply["exit"]
        if end.get("ended") == "timeout":
            raise RuntimeError(f"Command timed out after {spec['timeout']} seconds")
        if end.get("error"):
            raise RuntimeError(end["error"])
        return ExecResult(stdout=b"".join(chunks).decode(errors="replace") or None, return_code=end["code"])

    async def _script(self, text, env=None, timeout=None):
        return await self._job({"kind": "run", "argv": ["bash", "-c", text], "env": {**_SYSTEM, **(env or {})},
                                "timeout": timeout})

    def _where(self, service):
        return {"socket": _SOCKET, "project": _sanitize_docker_compose_project_name(self.session_id), "service": service}

    async def _compose_exec(self, command, *, service, cwd, env, timeout_sec, user):
        shell = self._platform.exec_shell_args(command) if service == MAIN_SERVICE_NAME else ["sh", "-c", command]
        self._commands += 1
        try:
            return await self._job({"kind": "exec", **self._where(service), "argv": shell, "cwd": cwd,
                                    "env": {name: str(value) for name, value in (env or {}).items()},
                                    "timeout": timeout_sec or None, "user": None if user is None else str(user)},
                                   self._output_callback())
        finally:
            self._commands -= 1

    async def _as_root(self, script, *args):
        result = await self._job({"kind": "exec", **self._where(MAIN_SERVICE_NAME), "argv": ["sh", "-c", script, *args],
                                  "env": {}, "user": "root"})
        if result.return_code:
            raise RuntimeError((result.stdout or "").strip() or "The container refused the target folder.")
        return (result.stdout or "").strip()

    async def _put(self, folder, files):
        spec = {"kind": "put", **self._where(MAIN_SERVICE_NAME), "path": folder}
        await self._thread(self._machine.send, spec, _pack(files, self._platform._reset_tar_owner))

    async def _get(self, service, path, archive):
        """Harbor deletes the VM even if a copy out of it failed. So try again, and say what is missing."""
        for left in (2, 1, 0):
            try:
                await self._thread(self._machine.receive, {"kind": "get", **self._where(service), "path": path}, archive)
                break
            except RuntimeError as error:
                archive.seek(0)
                archive.truncate()
                if "Could not find the file" in str(error):
                    self._machine.absent.add((service or MAIN_SERVICE_NAME, path.removesuffix("/.")))
                    raise
                if self._machine.closing.is_set() or isinstance(error, _NoVM):
                    raise
                if not left or self._machine.lost:
                    self.logger.warning(f"{path} of {service or MAIN_SERVICE_NAME} could not be copied out of the VM. {error}")
                    raise
        archive.seek(0)

    @contextlib.asynccontextmanager
    async def _collects(self, source, target, service=None):
        """Harbor copies this path to this computer. What was saved there before steps aside."""
        saver, target = self._machine.saver, Path(target).resolve()
        source = "/" + str(source).strip("/") if service in (None, MAIN_SERVICE_NAME) else None
        if saver is None or not saver.concerns(source, target):
            yield
            return
        await self._thread(saver.step_aside, source, target)
        good = False
        try:
            yield
            good = True
        finally:
            await self._finish(saver.came, source, target, good)

    async def download_file(self, source_path, target_path):
        async with self._collects(source_path, target_path):
            await super().download_file(source_path, target_path)

    async def download_dir(self, source_dir, target_dir):
        async with self._collects(source_dir, target_dir):
            await super().download_dir(source_dir, target_dir)

    async def download_dir_filtered(self, *, source_dir, target_dir, **choice):
        async with self._collects(source_dir, target_dir):
            await super().download_dir_filtered(source_dir=source_dir, target_dir=target_dir, **choice)

    async def service_download_file(self, source_path, target_path, *, service=None):
        async with self._collects(source_path, target_path, service):
            await super().service_download_file(source_path, target_path, service=service)

    async def service_download_dir(self, source_dir, target_dir, *, service=None):
        async with self._collects(source_dir, target_dir, service):
            await super().service_download_dir(source_dir, target_dir, service=service)

    async def service_download_dir_with_exclusions(self, *, source_dir, target_dir, exclude, service=None):
        """Harbor lets the container pack such a folder. After a failure only a look there tells whether it exists."""
        try:
            async with self._collects(source_dir, target_dir, service):
                await super().service_download_dir_with_exclusions(
                    source_dir=source_dir, target_dir=target_dir, exclude=exclude, service=service)
        except Exception as error:
            if not self._machine.lost:
                with contextlib.suppress(Exception):  # Without an answer the folder counts as one that did not arrive.
                    look = await self.service_exec(f"test -e {shlex.quote(source_dir)}", service=service, timeout_sec=10,
                                                   user="root")
                    bare = " with code 127: " in str(error)
                    if bare and look.return_code == 0:
                        self.logger.warning(
                            f"{source_dir} was not copied. Harbor needs the program tar in the container to leave out files, and "
                            "it is not there. Harbor goes on without this folder, as it does with Docker on this computer.")
                    if bare or look.return_code == 1:
                        self._machine.absent.add((service or MAIN_SERVICE_NAME, source_dir.rstrip("/")))
            raise

    # Docker Compose in the VM
    def _network(self):
        """More Compose files for the VM's network."""
        if self._networks:
            return {}
        main = {"network_mode": "none" if self._network_disabled else "host"}
        if not self._use_prebuilt:
            main["build"] = {"network": "host"}
        return {"docker-compose-network.json": json.dumps({"services": {MAIN_SERVICE_NAME: main}})}

    _DAEMON = {"bridge": "none", "iptables": False, "ip6tables": False, "storage-driver": "overlay2",
               "features": {"containerd-snapshotter": False}, "exec-opts": ["native.cgroupdriver=cgroupfs"],
               "max-concurrent-downloads": 10}  # With pigz, big images are ready in about half the time.

    def _values(self):
        """Values for names in the task's own Compose files."""
        return {}

    def _setup(self):
        """The script that starts Docker in the VM, and its values."""
        return _INSTALL + _START, {"DAEMON": json.dumps(self._DAEMON)}

    async def _pull(self):
        if self._use_prebuilt:
            await self._run_docker_compose_command(["pull", MAIN_SERVICE_NAME])

    def _compose_call(self, command):
        root, files, paths = self.environment_dir.resolve(), {}, []
        env = {**self._values(), **_SYSTEM, **self._compose_infra_env_vars(), "CONTEXT_DIR": _TASK, "DOCKER_CONFIG": _LOGIN,
               "COMPOSE_BAKE": "false"}
        for number, path in enumerate(self._docker_compose_paths):
            path = Path(path).resolve()
            if path.is_relative_to(root):
                paths.append(f"{_TASK}/{path.relative_to(root).as_posix()}")
                continue
            text = path.read_text()
            if self._env_compose_path and path == self._env_compose_path.resolve():
                # Harbor writes the values into this file. In the VM it names them and Compose reads them from memory.
                values = json.loads(text)["services"][MAIN_SERVICE_NAME]["environment"]
                names = {name: f"HARBOR_VALUE_{index}" for index, name in enumerate(values)}
                env.update((names[name], str(value)) for name, value in values.items())
                text = json.dumps({"services": {MAIN_SERVICE_NAME: {"environment": {
                    name: "${%s}" % names[name] for name in values}}}})
            paths.append(f"{_COMPOSE}/{number}-{path.name}")
            files[paths[-1]] = text
        for name, text in self._network().items():
            paths.append(f"{_COMPOSE}/{name}")
            files[paths[-1]] = text
        argv = ["docker", "compose", "--project-name", _sanitize_docker_compose_project_name(self.session_id),
                "--project-directory", _TASK]
        for path in paths:
            argv += ["-f", path]
        return {"kind": "run", "argv": argv + command, "env": env, "cwd": _TASK, "files": files}

    async def _run_docker_compose_command(self, command, check=True, timeout_sec=None, stdin_data=None, on_output=None):
        if stdin_data is not None:
            raise NotImplementedError("Input for Docker Compose is not supported.")
        result = await self._job({**self._compose_call(command), "timeout": timeout_sec or None}, on_output)
        if check and result.return_code:
            raise RuntimeError(self._explain(f"docker compose {command[0]}", result))
        return result

    def _explain(self, what, result):
        text = _hide(result.stdout or "", [*self._startup_env().values(), *self._compose_task_env.values(),
                                           *self._values().values()]).strip()
        if re.search(r"toomanyrequests|pull rate limit", text, re.I):
            return ("The image registry's download limit is reached for this address. Use your own login: "
                    "--ek registry_user=NAME --ek registry_password_env=VARIABLE. "
                    f"Last output of {what}:\n{text[-1000:]}")
        return f"{what} failed in the VM with exit code {result.return_code}. Last output:\n{text[-4000:]}"

    # Calls that would reach Docker on this computer
    @classmethod
    def _detect_daemon_os(cls):
        return TaskOS.LINUX.value

    @classmethod
    def _egress_control_kernel_support(cls):
        return True  # Asked only if _networks is set.

    def _validate_daemon_mode(self):
        pass

    async def _is_rootless_docker(self):
        return True

    async def _chown_to_host_user(self, path, recursive=False, service=None):
        pass  # Harbor downloads the logs, so their owner in the container does not matter.

    async def prepare_logs_for_host(self):
        pass

    async def attach(self):
        raise NotImplementedError("Harbor cannot attach to a Gaara VM. Use the dashboard's terminal.")

    async def _write_resources_compose_file(self):
        path = await super()._write_resources_compose_file()
        compose = json.loads(path.read_text())
        main, there = compose["services"][MAIN_SERVICE_NAME], self._machine.size.get("vcpu")
        if there and main.get("cpus", 0) > there:
            main["cpus"] = float(there)  # Only after a size chosen by hand. Docker refuses more than the VM has.
            path.write_text(json.dumps(compose))
        return path

    async def _validate_image_os(self, image_name):
        """Harbor calls this after the build and before the container starts."""
        await self._pull()
        await self._script(f"rm -rf {_LOGIN}")
        result = await self._job({"kind": "run", "env": _SYSTEM,
                                  "argv": ["docker", "image", "inspect", "--format", "{{.Os}}", image_name]})
        found = (result.stdout or "").strip().lower()
        if not result.return_code and found not in ("", "linux"):
            raise RuntimeError(f"The image {image_name} is made for {found}. Gaara runs Linux images.")

    async def _login(self):
        password = self._password(self.options)
        if password is None:
            return
        result = await self._script(
            f'mkdir -p -m 700 {_LOGIN}; printf %s "$PASSWORD" | docker login -u "$REGISTRY_USER" --password-stdin $REGISTRY',
            {"DOCKER_CONFIG": _LOGIN, "PASSWORD": password, "REGISTRY_USER": self.options.registry_user,
             "REGISTRY": self.options.registry or ""}, timeout=120)
        if result.return_code:
            text = _hide(result.stdout or "", [password], least=1).strip()
            raise RuntimeError(f"The image registry refused the login of {self.options.registry_user}.\n{text[-500:]}")

    # Start and stop
    def _needs(self):
        return {"cpus": self._effective_cpus, "memory": self._effective_memory_mb, "storage": self._effective_storage_mb,
                "ignore_disk": self.options.ignore_disk}

    async def start(self, force_build):
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError  # Harbor loses a Ctrl+C that comes while it deletes the agent's VM.
        agent = _AGENTS.get(str(self.trial_paths.trial_dir)) if self._is_verifier() else None
        missing = [] if agent is None else self._missing(agent)
        if agent is not None and agent.lost or missing:
            # Harbor would grade the little that arrived, and our failure would look like an agent that failed.
            text = agent.lost or f"{', '.join(missing)} could not be copied from the Gaara VM {agent.name} to this computer."
            text += " So the agent's work did not arrive whole, and nothing is graded."
            self.logger.warning(text)
            raise RuntimeError(text)
        try:
            await self._start(force_build)
        except Exception:
            task = self._task()
            if self._is_verifier() and task and not task.steps and self.trial_paths.artifacts_manifest_path.is_file():
                switch = (self._trial().get("environment") or {}).get("import_path") or "gaara_sh.harbor:Gaara"
                self.logger.warning(
                    "The verifier did not start. What was collected from the agent's VM is on this computer. Grade it later, "
                    f"without the agent: harbor job regrade {shlex.quote(str(self.trial_paths.trial_dir.resolve().parent))} "
                    f"-p {shlex.quote(str(self._task_folder()))} -e {switch}")
            raise

    def _missing(self, agent):
        """What the agent left behind and what did not arrive here, for example because the disk is full."""
        try:
            rows = json.loads(self.trial_paths.artifacts_manifest_path.read_text())
            return [row["source"] for row in rows if row["status"] == "failed"
                    and (row.get("service") or MAIN_SERVICE_NAME, row["source"].rstrip("/")) not in agent.absent]
        except (KeyError, OSError, TypeError, ValueError):
            return []

    async def _start(self, force_build):
        self._refuse()
        trial, task = self._trial(), self._task()
        # Harbor gives a separate verifier the start time of the task's own environment.
        own = task.environment if task else self.task_env_config
        seconds = own.build_timeout_sec * self._multiplier(trial, "environment_build")
        self._machine.verifier = self._is_verifier()
        if not self._machine.verifier:
            _AGENTS[str(self.trial_paths.trial_dir)] = self._machine
        self._machine.later = [(env._machine, env._needs(), env.options.size) for env in self._verifiers(task)]
        marks = [time.monotonic()]
        await self._thread(self._machine.open, self._needs(), self.options.size, marks[0] + max(30, seconds - 30))
        marks.append(time.monotonic())
        self._renewal = asyncio.ensure_future(self._renew())
        self._machine.saver = _Saver(self._machine, self._saved(task), self.trial_paths.trial_dir, self.logger)
        self._machine.saver.where = self._where(MAIN_SERVICE_NAME)
        ready = await self._script(*self._setup())
        if ready.return_code:
            raise RuntimeError(self._explain("The setup of Docker", ready))
        marks.append(time.monotonic())
        await self._thread(self._copy_folder, self.environment_dir, _TASK)
        await self._login()
        await super().start(force_build)
        self._saving = asyncio.ensure_future(self._save())
        spent = [f"{after - before:.1f} s" for before, after in zip(marks, marks[1:] + [time.monotonic()])]
        self.logger.debug(f"Gaara start: VM {spent[0]}, Docker {spent[1]}, image and container {spent[2]}")

    def _copy_folder(self, root, target):
        files = [(path, path.relative_to(root).as_posix()) for path in root.rglob("*")] if root.is_dir() else []
        self._machine.send({"kind": "run", "env": _SYSTEM, "argv": [
            "sh", "-c", f"mkdir -p {target} && exec tar -xf - -C {target}"]}, _pack(files, self._platform._reset_tar_owner))

    async def _renew(self):
        while True:
            await asyncio.sleep(RENEW)
            for _ in range(5):
                try:
                    await self._thread(self._machine.renew)
                    break
                except GaaraError as error:
                    self.logger.debug(f"The VM's lifetime was not renewed ({error.code}). {error.message}")
                    await asyncio.sleep(60)

    def _saved(self, task):
        """The log folders that Harbor collects from main at the end, where they belong here, and what Harbor leaves out."""
        paths, trial, found = EnvironmentPaths(), self._trial(), []
        roles = {str(paths.agent_dir): "agent", str(paths.user_agent_dir): "user_agent", str(paths.verifier_dir): "verifier",
                 str(paths.artifacts_dir): "artifacts"}
        # A verifier with an environment of its own leaves its files there, and nobody collects this folder here.
        steps = task.steps or () if task else ()
        modes = [resolve_step_verifier_mode(task, step) for step in steps] or [resolve_task_verifier_mode(task) if task else None]
        if VerifierEnvironmentMode.SEPARATE in modes and not self._is_verifier():
            del roles[str(paths.verifier_dir)]
        rows = [*(task.artifacts if task else ()), *(row for step in steps for row in step.artifacts),
                *(trial.get("artifacts") or ())]
        rows = [row if isinstance(row, dict) else dict(source=getattr(row, "source", row), exclude=getattr(row, "exclude", None))
                for row in rows]
        for mount in self._mounts:
            path, own = str(mount.get("target")).rstrip("/"), {}
            here = Path(str(mount.get("source"))).resolve()
            if roles.get(path) is None or not here.is_relative_to(self.trial_paths.trial_dir.resolve()):
                continue
            if roles[path] != "artifacts":
                own = trial.get(roles[path]) or {}
            found.append({
                "path": path, "here": here, "include": own.get("include_logs") or [], "exclude": own.get("exclude_logs") or [],
                "always": ["reward.txt", "reward.json"] if roles[path] == "verifier" else [],
                "tar": [pattern for row in rows if str(row["source"]).rstrip("/") == path for pattern in row.get("exclude") or ()]
                if roles[path] == "artifacts" else []})
        return found

    async def _save(self):
        while True:
            await asyncio.sleep(SAVE)
            if self._commands:
                try:
                    await self._thread(self._machine.saver.round)
                except Exception as error:
                    self.logger.debug(f"The logs were not saved this time ({type(error).__name__}). {error}")

    async def stop(self, delete):
        for task in (self._renewal, self._saving):
            if task:
                task.cancel()
        machine = self._machine
        if machine.saver:
            await self._finish(machine.saver.close)
            machine.saver = None
        try:
            if machine.box is not None and (self._keep_containers or not delete):
                if self.options.registry_user:
                    await self._script(f"rm -rf {_LOGIN}", timeout=20)
                machine.closing.set()
                machine.keep()
                self.logger.warning(
                    f"Kept the Gaara VM {machine.name} ({machine.box.id}). It costs money and ends by itself within "
                    f"{machine.lifetime // 60} minutes. Its container belongs to the Compose project "
                    f"{_sanitize_docker_compose_project_name(self.session_id)}.")
            else:
                # Ends the deletion even if this is cancelled: the thread does not stop with the trial.
                await asyncio.shield(self._thread(machine.delete))
        finally:
            self._cleanup_mounts_compose_file()
            self._cleanup_resources_compose_file()
            self._cleanup_env_compose_file()
            self._cleanup_compose_env_file()
            self._cleanup_egress_control_services_compose_file()
