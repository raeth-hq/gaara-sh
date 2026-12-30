"""Runs in the VM as root via python3 -ISB -c. Starts, reads and ends the jobs of one Harbor trial.

A job outlives the call that started it. Its folder holds the output in parts and, at the end, the exit code.
Environment values stay in memory. They are never written to a file or an argument list.
"""
import base64
import hashlib
import http.client
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import threading
import time
from fnmatch import fnmatch
from urllib.parse import urlencode

MIB = 1024**2
PART = 4 * MIB
BEHIND = 16  # A copy out of a container waits when this many parts are unread.


class Refused(Exception):
    pass


def owner(path, base):
    # The file route runs as the VM's normal user, who owns the folder above the base.
    info = os.stat(os.path.dirname(base))
    os.chown(path, info.st_uid, info.st_gid)


def save(job, name, value):
    temp = os.path.join(job, f".{name}.{os.getpid()}.{threading.get_ident()}")
    with open(temp, "w") as file:
        json.dump(value, file)
    os.replace(temp, os.path.join(job, name))


def load(job, name):
    try:
        with open(os.path.join(job, name)) as file:
            return json.load(file)
    except (FileNotFoundError, ValueError):
        return None


class Docker(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("docker")
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self.path)

    def ask(self, method, url, body=None):
        data = None if body is None else json.dumps(body)
        self.request(method, url, data, {"Content-Type": "application/json"})
        return self.answer()

    def answer(self):
        response = self.getresponse()
        if response.status < 400:
            return response
        text = response.read().decode(errors="replace")
        try:
            text = json.loads(text)["message"]
        except (KeyError, TypeError, ValueError):
            pass
        raise Refused(text or f"Docker answered {response.status}.")


def started(proc, pid):
    try:
        with open(f"{proc}/{pid}/stat") as file:
            fields = file.read().rpartition(")")[2].split()
        # What has ended may stay in the list for good: the first process of a container need not collect it.
        return None if fields[0] == "Z" else (int(fields[1]), fields[19])
    except (OSError, IndexError, ValueError):
        return None


def family(pid, proc="/proc"):
    """The process and everything below it, with start times. A service that left its parent is not part of it."""
    rows = {int(name): started(proc, name) for name in os.listdir(proc) if name.isdigit()}
    found = [pid] if rows.get(pid) else []
    for parent in found:
        found.extend(child for child, row in rows.items() if row and row[0] == parent)
    return {child: rows[child][1] for child in found}


def finish(pid, proc="/proc", grace=5):
    seen = family(pid, proc)
    for number, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        for child in list(seen):
            seen.update(family(child, proc))
        until = time.monotonic() + wait
        for child, since in seen.items():
            row = started(proc, child)
            if row and row[1] == since:
                try:
                    os.kill(child, number)
                except ProcessLookupError:
                    pass
        while time.monotonic() < until:
            seen = {child: since for child, since in seen.items() if (started(proc, child) or (0, 0))[1] == since}
            if not seen:
                return
            time.sleep(0.05)


def below(top, path):
    """Open a folder of a container step by step. A link on the way ends it, because it could lead to files of the VM."""
    at = os.dup(top)
    for part in path.strip("/").split("/"):
        try:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
        finally:
            os.close(at)
        at = following
    return at


def wanted(folder, path):
    """Whether Harbor collects this file too: patterns for logs are about the whole path, those for artifacts work as in tar."""
    if path in folder["always"]:
        return True
    if path in folder["never"] or folder["include"] and not any(fnmatch(path, pattern) for pattern in folder["include"]):
        return False
    parts = path.split("/") if folder["tar"] else []
    pieces = {"/".join(parts[a:b + 1]) for a in range(len(parts)) for b in range(a, len(parts))}
    return not (any(fnmatch(path, pattern) for pattern in folder["exclude"]) or any(
        fnmatch(piece, pattern.removeprefix("./").strip("/")) for pattern in folder["tar"] for piece in pieces))


def listing(top, folder):
    """The regular files in one folder of a container: path, what tells a changed file, and size. No link is followed."""
    try:
        at = below(top, folder["path"])
    except OSError:
        return
    try:
        for where, _, names, here in os.fwalk(".", dir_fd=at):
            for name in names:
                path = os.path.normpath(os.path.join(where, name))
                try:
                    info = os.stat(name, dir_fd=here, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and wanted(folder, path):
                    yield f"{folder['path']}/{path}", trace(info), info.st_size
    finally:
        os.close(at)


def trace(info):
    return [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


class Job:
    def __init__(self, folder, spec, base):
        self.folder, self.spec, self.base = folder, spec, base
        self.size, self.file, self.lock = 0, None, threading.Lock()
        self.reason = self.kill = None
        self.over = threading.Event()
        self.hash, self.sum = hashlib.sha256(), None  # Of a whole copy, to compare it on the other side.

    # Output
    def part(self, number):
        return os.path.join(self.folder, f"o.{number}")

    def write(self, data):
        with self.lock:
            while data:
                number, used = divmod(self.size, PART)
                if not used:
                    while (self.spec["kind"] == "get" and number >= BEHIND and not self.reason
                           and os.path.exists(self.part(number - BEHIND))):
                        time.sleep(0.05)
                    if self.file:
                        self.file.close()
                    self.file = open(self.part(number), "wb", 0)
                    owner(self.part(number), self.base)
                count = self.file.write(data[:PART - used])
                if self.spec["kind"] in ("get", "news"):
                    self.hash.update(data[:count])
                self.size += count
                data = data[count:]

    # Input
    def parts(self):
        if "data" in self.spec:
            yield base64.b64decode(self.spec["data"])
            return
        number = 0
        while True:
            ready = load(self.folder, "ready") or {"count": 0}
            if self.reason:
                raise Refused("The copy was stopped.")
            if number < ready["count"]:
                name = os.path.join(self.folder, f"i.{number}")
                with open(name, "rb") as file:
                    data = file.read()
                os.unlink(name)
                number += 1
                self.hash.update(data)
                save(self.folder, "taken", number)
                yield data
            elif ready.get("end"):
                self.sum = self.hash.hexdigest()
                return
            else:
                time.sleep(0.05)

    def watch(self):
        limit = self.spec.get("timeout")
        until = time.monotonic() + limit if limit else None
        while not self.over.wait(0.1):
            if not self.reason:
                if os.path.exists(os.path.join(self.folder, "stop")):
                    self.reason = "stopped"
                elif until is not None and time.monotonic() >= until:
                    self.reason = "timeout"
            if self.reason and self.kill:
                self.kill()
                return

    # Kinds
    def run(self):
        for path, text in self.spec.get("files", {}).items():
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            with open(path, "w") as file:
                file.write(text)
        feed = self.spec.get("input") or "data" in self.spec
        process = subprocess.Popen(
            self.spec["argv"], env=self.spec["env"], cwd=self.spec.get("cwd") or "/", start_new_session=True,
            stdin=subprocess.PIPE if feed else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def end():
            """End the whole group. The first process may go at once while others ignore the signal."""
            for number, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
                until = time.monotonic() + wait
                try:
                    os.killpg(process.pid, number)
                    while time.monotonic() < until:
                        process.poll()
                        os.killpg(process.pid, 0)
                        time.sleep(0.05)
                except (ProcessLookupError, PermissionError):
                    return

        def read():
            while data := process.stdout.read1(65536):
                self.write(data)

        self.kill = end
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        if feed:
            try:
                for data in self.parts():
                    process.stdin.write(data)
                process.stdin.close()
            except BrokenPipeError:
                pass
            except Refused:
                end()
        code = process.wait()
        # A program left in the background may keep the pipe open.
        reader.join(2)
        return code if code >= 0 else 128 - code

    def container(self):
        labels = [f"com.docker.compose.{name}={self.spec[name]}" for name in ("project", "service")]
        query = urlencode({"all": 1, "filters": json.dumps({"label": labels + ["com.docker.compose.oneoff=False"]})})
        rows = json.loads(Docker(self.spec["socket"]).ask("GET", "/containers/json?" + query).read())
        if not rows:
            raise Refused(f"service \"{self.spec['service']}\" is not running")
        return min(rows, key=lambda row: int(row["Labels"].get("com.docker.compose.container-number", 1)))["Id"]

    def execute(self):
        path = self.spec["socket"]
        body = {"AttachStdout": True, "AttachStderr": True, "Cmd": self.spec["argv"],
                "Env": [f"{name}={value}" for name, value in self.spec["env"].items()]}
        if self.spec.get("user"):
            body["User"] = self.spec["user"]
        if self.spec.get("cwd"):
            body["WorkingDir"] = self.spec["cwd"]
        try:
            made = Docker(path).ask("POST", f"/containers/{self.container()}/exec", body)
        except Refused as error:
            self.write(f"{error}\n".encode())
            return 1
        name = json.loads(made.read())["Id"]

        def info():
            return json.loads(Docker(path).ask("GET", f"/exec/{name}/json").read())

        def end():
            pid = info().get("Pid")
            if pid:
                finish(pid)

        if self.reason:
            return 137
        try:
            stream = Docker(path).ask("POST", f"/exec/{name}/start", {"Detach": False, "Tty": False})
        except Refused as error:
            self.write(f"{error}\n".encode())
            return info().get("ExitCode") or 126
        self.kill = end
        while len(head := stream.read(8)) == 8:
            left = int.from_bytes(head[4:], "big")
            while left:
                data = stream.read(min(left, 65536))
                if not data:
                    break
                self.write(data)
                left -= len(data)
        # A program may close its output long before it ends.
        delay = 0.01
        while (state := info()).get("Running") or state.get("ExitCode") is None:
            time.sleep(delay)
            delay = min(1, delay * 2)
        return state["ExitCode"]

    def archive(self, method, **more):
        docker = Docker(self.spec["socket"])
        query = {"path": self.spec["path"], **({"noOverwriteDirNonDir": "true"} if method == "PUT" else {})}
        url = f"/containers/{self.container()}/archive?" + urlencode(query)
        self.kill = lambda: docker.sock and docker.sock.shutdown(socket.SHUT_RDWR)
        try:
            docker.request(method, url, **more)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Docker refused before it read everything. Its answer says why.
        return docker.answer()

    def put(self):
        self.archive("PUT", body=self.parts(), encode_chunked=True,
                     headers={"Content-Type": "application/x-tar", "Transfer-Encoding": "chunked"}).read()
        return 0

    def get(self):
        stream = self.archive("GET")
        while data := stream.read(262144):
            self.write(data)
        self.sum = self.hash.hexdigest()
        return 0

    # Logs while a command runs
    def news(self):
        """What changed in the log folders since the round that the other side has: lines of JSON, some with bytes behind them.

        A file that only grew sends its new end. That it only grew is known from the checksum of the part already sent.
        """
        try:
            os.nice(19)
        except OSError:
            pass  # A round is worth more than its low priority.
        spec, now, name = self.spec, time.time(), os.path.basename(self.folder)
        old = spec["since"] and load(self.base, "saved." + spec["since"]) or {}
        about = Docker(spec["socket"]).ask("GET", f"/containers/{self.container()}/json").read()
        pid = json.loads(about)["State"]["Pid"]
        if not pid:
            raise Refused("The container does not run.")
        top = os.open(f"/proc/{pid}/root", os.O_RDONLY | os.O_DIRECTORY)
        rows = [row for folder in spec["folders"] for row in listing(top, folder)]
        rows.sort(key=lambda row: (row[0] not in old, row[2]))
        more, rows = max(0, len(rows) - spec["files"]), rows[:spec["files"]]
        # New files first, then those that waited longest.
        rows.sort(key=lambda row: (old[row[0]][3] if row[0] in old else 0, row[2]))
        self.new, self.left, self.waits, self.room = {}, [], 0, spec["round"]
        for path, mark, size in rows:
            if self.reason:
                raise Refused("The round took too long.")
            was = old.get(path)  # What tells a change, the bytes sent, their checksum, when, and whether it is left out.
            if was and (was[4] or was[0] == mark and was[1] == size):
                self.new[path] = was
                continue
            try:
                kept = self.piece(top, path, was, now)
            except OSError:
                continue  # It is gone by now.
            if kept:
                self.new[path] = kept
        os.close(top)
        for path in old:
            if path not in self.new:
                self.line(gone=path)
        save(self.base, "saved." + name, self.new)
        for other in os.listdir(self.base):
            if other.startswith("saved.") and other[6:] not in (name, spec["since"]):
                os.unlink(os.path.join(self.base, other))
        self.line(left=self.left[:20], more=more, waits=self.waits)
        self.sum = self.hash.hexdigest()
        return 0

    def line(self, data=b"", **item):
        self.write(json.dumps(item).encode() + b"\n" + data)

    def piece(self, top, path, was, now):
        """Send what is new in one file and return what is known about it now."""
        folder, _, name = path.rpartition("/")
        at = below(top, folder)
        try:
            file = open(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at), "rb", 0)
        finally:
            os.close(at)
        with file:
            info, whole, start = os.fstat(file.fileno()), hashlib.sha256(), 0
            size, most = info.st_size, self.spec["round"]
            if not stat.S_ISREG(info.st_mode):
                return was
            if size > self.spec["file"]:
                self.left.append(path)
                return was
            if was and size >= was[1]:
                while start < was[1] and (data := file.read(min(MIB, was[1] - start))):
                    whole.update(data)
                    start += len(data)
                if whole.hexdigest() != was[2]:
                    whole, start = hashlib.sha256(), 0
                    file.seek(0)
            if was and was[1] and not start:  # It was written anew. Such a file comes less often the larger it is.
                if size > most:
                    self.left.append(path)
                    return [*was[:4], True]
                if now - was[3] < 60 * size / MIB - 30:
                    self.waits += 1
                    return was
            if was and start == size:
                return [trace(info), start, was[2], now, False]
            if self.room <= 0 or not start and self.room < min(size, most):
                self.waits += 1
                return was
            sent = start
            while sent < size and self.room > 0 and (data := file.read(min(MIB, size - sent, self.room))):
                self.line(data, bytes=len(data))
                whole.update(data)
                sent += len(data)
                self.room -= len(data)
            self.waits += sent < size
            self.line(path=path, start=start, size=sent, sum=whole.hexdigest(), whole=sent >= size)
            return [trace(info), sent, whole.hexdigest(), now, False]

    def supervise(self):
        watcher = threading.Thread(target=self.watch, daemon=True)
        watcher.start()
        result = {}
        try:
            kinds = {"run": self.run, "exec": self.execute, "put": self.put, "get": self.get, "news": self.news}
            result["code"] = kinds[self.spec["kind"]]()
            if self.sum:
                result["sum"] = self.sum
        except Refused as error:
            result.update(code=1, error=str(error))
        except Exception as error:
            result.update(code=1, error=f"{type(error).__name__}: {error}")
        self.over.set()
        watcher.join(15)  # Its last signals come seconds after the first process has ended.
        if self.reason:
            result["ended"] = self.reason
        save(self.folder, "exit", result)


def alone():
    # A group of its own: the end of the call that started this must not end the job.
    group = "/sys/fs/cgroup/harbor-jobs"
    for path, text in ((group + "/cgroup.procs", str(os.getpid())), ("/proc/self/oom_score_adj", "-900")):
        try:
            if path.startswith(group):
                os.makedirs(group, exist_ok=True)
            with open(path, "w") as file:
                file.write(text)
        except OSError:
            pass


def begin(folder, spec, base):
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        return  # A repeated call. The job runs or has run.
    owner(folder, base)
    child = os.fork()
    if child:
        os.waitpid(child, 0)
        return
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for number in (0, 1, 2):
            os.dup2(null, number)
        alone()
        save(folder, "pid", os.getpid())
        Job(folder, spec, base).supervise()
    finally:
        os._exit(0)


def alive(folder):
    pid = load(folder, "pid")
    if pid is None:
        return time.time() - os.stat(folder).st_mtime < 10
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def have(folder):
    numbers = [int(name[2:]) for name in os.listdir(folder) if name.startswith("o.")]
    return max(numbers) * PART + os.path.getsize(os.path.join(folder, f"o.{max(numbers)}")) if numbers else 0


def read(folder, call):
    now = time.monotonic()
    until, soon = now + call.get("wait", 0), now + call.get("soon", 60)
    offset, room = call.get("offset", 0), call.get("room", 0)
    for name in os.listdir(folder):
        if name.startswith("o.") and int(name[2:]) < offset // PART:
            os.unlink(os.path.join(folder, name))
    pause = 0.005
    while True:
        running = alive(folder)
        end = load(folder, "exit")
        if end is None and not running:
            end = {"code": 1, "error": "The command's helper in the VM ended early.", "ended": "lost"}
        size = max(offset, have(folder))
        taken = load(folder, "taken") or 0
        if (end or time.monotonic() >= min(until, soon if size > offset else until)
                or size - offset >= call.get("enough", room or PART) or ("taken" in call and taken >= call["taken"])):
            break
        time.sleep(pause)
        pause = min(0.1, pause * 1.5)
    data = b""
    while len(data) < min(room, size - offset):
        number, used = divmod(offset + len(data), PART)
        with open(os.path.join(folder, f"o.{number}"), "rb") as file:
            file.seek(used)
            data += file.read(min(room, size - offset) - len(data))
    return {"size": size, "data": base64.b64encode(data).decode(), "exit": end, "taken": taken}


def main():
    call = json.loads(os.environ.pop("HARBOR_CALL"))
    base = call["base"]
    if not os.path.isdir(base):
        os.makedirs(base, 0o700, exist_ok=True)
        owner(base, base)
    for name in call.get("done", ()):
        shutil.rmtree(os.path.join(base, name), ignore_errors=True)
    if "id" not in call:
        return {}
    folder = os.path.join(base, call["id"])
    if "spec" in call:
        if call.get("argv_file"):
            name = folder + ".argv"
            if os.path.exists(name):
                with open(name) as file:
                    call["spec"]["argv"] = json.load(file)
        begin(folder, call["spec"], base)
        if call.get("argv_file"):
            try:
                os.unlink(folder + ".argv")
            except FileNotFoundError:
                pass
    if call.get("stop"):
        try:
            os.mkdir(folder, 0o700)  # The start may still be on its way. It then finds this folder and does nothing.
            save(folder, "exit", {"code": 137, "ended": "stopped"})
        except FileExistsError:
            save(folder, "stop", True)
    if "ready" in call:
        save(folder, "ready", call["ready"])
    return read(folder, call)


if __name__ == "__main__":
    print(json.dumps(main()))
