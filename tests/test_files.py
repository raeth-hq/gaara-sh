"""File cases for both packages. shared.test.mjs runs the same table against TypeScript."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh.client import Gaara, GaaraError

SCRIPT = (ROOT / "python/gaara_sh/_guest.py").read_text()
COPY = (ROOT / "python/gaara_sh/_copy_guest.py").read_text()
PIECE = 8 * 1024**2
WINDOW = 8 * PIECE
KEY = "test-" + uuid.uuid4().hex
NODE = os.environ.get("GAARA_TEST_NODE")
ODD = "-' \n$文;echo surprising"
DATA = b"\x00\xff\x01hello" * 175000
BIG = DATA * 15
assert len(BIG) == 21000000


# Simulate the switch between root and the normal user. Nobody is elevated. While
# switched, a file or folder that others can't read refuses, and only then may
# pieces be written. Each stage folder leaves a line outside the sandbox.
SWITCH = """
import types
switched = False
def seteuid(uid):
    global switched
    switched = uid != 0
os.setgroups = os.setegid = lambda value: None
os.seteuid = seteuid
pwd.getpwnam = lambda name: types.SimpleNamespace(pw_uid=1000, pw_gid=1000)
plain_open, plain_mkdir = os.open, os.mkdir
def checked_open(name, flags, mode=0o777, *, dir_fd=None):
    if flags & os.O_CREAT:
        assert switched or not str(name).isdigit(), "Root wrote a piece."
    elif switched and not str(name).startswith(".gaara-"):
        if not os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode & stat.S_IROTH:
            raise PermissionError(errno.EACCES, "Simulated")
    return plain_open(name, flags, mode, dir_fd=dir_fd)
def checked_mkdir(name, mode=0o777, *, dir_fd=None):
    if name.startswith(".gaara-"):
        assert switched and mode == 0o700
        with open(os.environ["HOME"] + "/stages", "a") as log:
            log.write(name + "\\n")
    return plain_mkdir(name, mode, dir_fd=dir_fd)
os.open, os.mkdir = checked_open, checked_mkdir

"""


def fingerprint(data):
    return dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


class Server(ThreadingHTTPServer):
    """Runs the shipped guest scripts in a local folder that stands for the sandbox.

    Like the app, it takes one file request at a time and refuses a second one,
    also next to a command that starts. Commands start together. A server with
    parallel_files in its features takes all of them together.
    """
    daemon_threads = True
    request_queue_size = 32
    slow_command = slow_raw = 0

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.lock = threading.Lock()
        self.line = threading.Lock()
        self.refused = 0
        self.reset(None)

    def reset(self, cwd):
        self.cwd = cwd
        self.holders = []
        self.calls = []
        self.raws = []
        self.jobs = {}
        self.fault = ""
        self.features = ["commands"]
        self.asked = 0  # How often a client read the settings of its account.
        self.on_raw = lambda method, index, data: data
        self.space = lambda script: script
        self.on_guest = lambda op, args, script: script
        self.on_answer = lambda op, args, output, stderr: (output, stderr)
        self.gaara = True  # Whether the sandbox has its normal user.
        self.rate = 0  # Bytes per second for all replies together.
        self.running = []  # A late request of an earlier test keeps its own list.
        self.most = self.commands = self.most_commands = 0

    @contextmanager
    def exclusive(self, kind):
        """Say whether the sandbox is free for a file request or for the start of a command."""
        with self.lock:
            holders = self.holders
            free = ("parallel_files" in self.features or not holders
                    or kind == "command" and "file" not in holders)
            if free:
                holders.append(kind)
            else:
                self.refused += 1
        try:
            yield free
        finally:
            if free:
                with self.lock:
                    holders.remove(kind)

    def handle_error(self, request, address):
        # A cancelled copy closes its connections in the middle.
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, address)

    def guest(self, argv, root, **options):
        return subprocess.Popen([sys.executable, *argv[1:]], cwd=self.cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={"HOME": str(self.cwd.parent), "PATH": os.environ["PATH"]}, **options)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200, headers=()):
        payload = data if isinstance(data, (bytes, bytearray)) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json" if payload is not data else "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        for item in headers:
            self.send_header(*item)
        self.end_headers()
        if self.server.rate:
            with self.server.line:
                time.sleep(len(payload) / self.server.rate)
        self.wfile.write(payload)

    def body(self):
        size, parts = int(self.headers["Content-Length"]), []
        while size:
            data = self.rfile.read1(min(size, 1 << 20))
            if not data:
                raise ConnectionResetError("cut")
            parts.append(data)
            size -= len(data)
        return b"".join(parts)

    def raw(self, data=None):
        with self.server.exclusive("file") as free:
            data = self.piece(data) if free else (dict(code="sandbox_busy"), 409)
        if data is not None:
            self.reply(*data if isinstance(data, tuple) else (data,))

    def piece(self, data):
        s = self.server
        route = unquote(self.path)
        match = re.fullmatch(r"/v1/sandboxes/sbx_1/files/raw\?path=([.]gaara-[a-f0-9-]{36}/([0-9]+))", route)
        assert match, route
        with s.lock:
            running = s.running
            running.append(self)
            s.most = max(s.most, len(running))
            s.raws.append((self.command, int(match[2])))
        try:
            time.sleep(s.slow_raw)
            target = s.cwd / match[1]
            data = s.on_raw(self.command, int(match[2]), target.read_bytes() if data is None else data)
            if self.command == "PUT" and isinstance(data, bytes):
                target.write_bytes(data)
                data = dict(written=True, bytes=len(data))
        except FileNotFoundError:
            data = dict(code="file_not_found"), 404
        finally:
            with s.lock:
                running.remove(self)
        return data

    def check(self, command, root):
        """Only the shipped scripts and this fixture's relative paths can run."""
        exe, flags, dash, script, op, raw = command
        assert (exe, flags, dash) == ("python3", "-ISB", "-c") and script in (SCRIPT, COPY)
        assert len(json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode()) <= 30000
        args = json.loads(raw)
        assert args["sdk"] and root is args["root"]
        for field in ("path", "dest"):
            value = args.get(field, ".")
            assert not value.startswith("/") and ".." not in value.split("/")
        return op, args, script

    def simulate_root(self, script):
        # Simulate privilege metadata. This test never elevates a process.
        script = script.replace("os.geteuid() != 0", "False")
        script = script.replace('if args.get("root") and op in ("prepare", "clean"):', "if False:")
        start = 'if __name__ == "__main__":'
        if "def lowered(" in script and self.server.gaara:
            script = script.replace(start, SWITCH + start)
        else:
            script = script.replace('user = pwd.getpwnam("gaara")', "raise KeyError()")
        return script.replace('dir="/tmp" if args.get("root")', 'dir=".." if args.get("root")')

    def job(self, url):
        s = self.server
        name = url.path.split("/")[5]
        if self.command == "POST":
            s.jobs[name]["proc"].kill()
            return self.reply({})
        query = {k: int(v[0]) for k, v in parse_qs(url.query).items()}
        job, end = s.jobs[name], time.monotonic() + query["wait"]
        while time.monotonic() < end and len(job["out"]) == query["stdout"] and job["reader"].is_alive():
            time.sleep(0.01)
        ended = not job["reader"].is_alive()
        out = bytes(job["out"][query["stdout"]:])
        data = dict(command_id=name, user=job["user"], state="finished" if ended else "running", stderr="",
                    stdout=base64.b64encode(out).decode(), next_stdout=query["stdout"] + len(out), next_stderr=0)
        if ended:
            data.update(exit_code=0, end_reason="exited")
        self.reply(data)

    def do_GET(self):
        if self.path == "/v1/sandboxes/sbx_1":
            assert self.headers["Authorization"] == "Bearer " + KEY
            return self.reply(dict(id="sbx_1", name="box", state="running"))
        url = urlsplit(self.path)
        if url.path != "/api/config":
            assert self.headers["Authorization"] == "Bearer " + KEY
            return self.job(url) if "/commands/" in url.path else self.raw()
        if self.headers.get("Authorization") is None:
            return self.reply(dict(engine=False, features=self.server.features))
        assert self.headers["Authorization"] == "Bearer " + KEY
        self.server.asked += 1
        if self.server.fault == "settings":
            return self.reply(dict(code="server_error"), 500)
        self.reply(dict(engine=False, features=self.server.features))

    def do_PUT(self):
        assert self.headers["Authorization"] == "Bearer " + KEY
        data = self.body()
        assert 0 < len(data) <= PIECE
        if self.server.fault == "lost_part":
            return
        if self.server.fault == "corrupt":
            data = bytes([data[0] ^ 1]) + data[1:]
        self.raw(data)

    def do_POST(self):
        assert self.headers["Authorization"] == "Bearer " + KEY
        s = self.server
        if self.path.endswith("/stop"):
            return self.job(urlsplit(self.path))
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        root = payload.get("root", False)
        op, args, script = self.check(payload["command"], root)
        with s.exclusive("command") as free:
            time.sleep(0.01)
        if not free:
            return self.reply(dict(code="sandbox_busy"), 409)
        with s.lock:
            s.calls.append((op, root))
            s.commands += 1
            s.most_commands = max(s.most_commands, s.commands)
        try:
            time.sleep(s.slow_command)
            if self.path == "/v1/sandboxes/sbx_1/commands":
                return self.start_job(payload, op, args, script, root)
            assert self.path == "/v1/sandboxes/sbx_1/exec" and payload["timeout"] == 30
            self.execute(payload, op, args, script, root)
        finally:
            with s.lock:
                s.commands -= 1

    def start_job(self, payload, op, args, script, root):
        s, name = self.server, payload["command_id"]
        assert op == "check" and 7200 <= payload["timeout"] <= 86400
        script = s.on_guest(op, args, s.space(self.simulate_root(script) if root else script))
        proc = s.guest([*payload["command"][:3], script, op, payload["command"][5]], root)
        job = dict(proc=proc, out=bytearray(), user="root" if root else "gaara")

        def drain():
            with proc.stdout, proc.stderr:
                for line in proc.stdout:
                    job["out"] += line
                job["error"] = proc.stderr.read()
            proc.wait()
        job["reader"] = threading.Thread(target=drain, daemon=True)
        job["reader"].start()
        s.jobs[name] = job
        self.reply(dict(command_id=name, state="running", user=job["user"]))

    def execute(self, payload, op, args, script, root):
        s, (flags, dash), raw = self.server, payload["command"][1:3], payload["command"][5]
        if s.fault == "refused":
            return self.reply(dict(code="not_supported"), 422)
        if s.fault == "gone":
            return self.reply(dict(code="not_found"), 404)
        if s.fault == "limit":
            return self.reply(dict(code="running_limit"), 409)
        def answer(output, code=0, stderr=""):
            self.reply(dict(stdout=output, exit_code=code, stderr=stderr, user="root" if root else "gaara"))
        if s.fault == "missing_python":
            return answer("", 127)
        if root and s.fault == "ignored_root":
            script = script.replace("os.geteuid() != 0", "True")
        elif root:
            script = self.simulate_root(script)
        def change(old, new):
            assert script.count(old) == 1, old
            return script.replace(old, new)
        script = s.on_guest(op, args, s.space(script))
        if script is None:
            return
        if s.fault == "space" and op == "put":
            script = change("out.write(data)\n                        require(", "raise OSError(errno.ENOSPC, 'test')\n                        require(")
        if s.fault == "owner" and op == "put":
            # Make the just-created temporary file appear to have a different uid/gid.
            script = change("current = os.fstat(out.fileno())", """
                        from types import SimpleNamespace
                        current = SimpleNamespace(st_uid=-1, st_gid=-1)
                        def chown(fd, uid, gid):
                            assert fd == out.fileno()
                            with open("owner-call", "w") as log:
                                log.write(str(uid) + ":" + str(gid))
                        os.fchown = chown""")
        if s.fault == "swap" and op == "put":
            script = change("dest = os.path.basename(name)\n            flags", """dest = os.path.basename(name)
            os.rename("parent", "original")
            os.symlink("../outside", "parent")
            flags""")
        if s.fault == "stage_swap" and op == "put":
            stage = s.cwd / args["stage"]
            stage.rename(s.cwd / "original")
            stage.symlink_to("../outside")
        if s.fault == "changed" and op == "read" and args["offset"]:
            (s.cwd / args["path"]).write_bytes(b"A" * len(DATA))
        if s.fault == "lost_read" and op == "read" and args["offset"]:
            return
        proc = s.guest(["python3", flags, dash, script, op, raw], root)
        output, problem = proc.communicate(timeout=30)
        assert proc.returncode == 0, problem[-900:]
        if s.fault == "lost" and op == "put":
            return
        if s.fault == "checksum" and op == "read":
            result = json.loads(output)
            result.get("result", {})["digest"] = "0" * 64
            return answer(json.dumps(result))
        output, stderr = s.on_answer(op, args, output.decode(), problem.decode())
        return answer(output, stderr=stderr)


CLIENTS = {
    "python": """
import json, os, sys, threading
sys.path.insert(0, sys.argv[1] + "/python")
from gaara_sh import Gaara, GaaraError
files = Gaara().get("sbx_1").files
def run(method, args, opts):
    try:
        print(json.dumps(getattr(files, method)(*args, **opts)), flush=True)
    except GaaraError as error:
        print(json.dumps(dict(error=error.code)), flush=True)
steps = json.loads(sys.argv[2])
others = [threading.Thread(target=run, args=step) for step in steps[1:]]
for thread in others: thread.start()
run(*steps[0])
for thread in others: thread.join()
""",
    "javascript": """
const { Gaara } = await import(process.argv[1] + "/typescript/index.js");
const { files } = await new Gaara().get("sbx_1");
await Promise.all(JSON.parse(process.argv[2]).map(async ([method, args, opts]) => {
  try { console.log(JSON.stringify(await files[method](...args, opts))); }
  catch (error) { console.log(JSON.stringify({ error: error.code })); }
}));
""",
}


class FileCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        url = "http://127.0.0.1:" + str(cls.server.server_port)
        if NODE:
            cls.child = subprocess.Popen([NODE, str(ROOT / "tests/files-fixture.mjs")], env={
                "PATH": os.environ["PATH"], "GAARA_URL": url, "GAARA_API_KEY": KEY,
                "TMPDIR": tempfile.gettempdir(), "HOME": tempfile.gettempdir()},
                text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        else:
            cls.files = Gaara(url=url, api_key=KEY).get("sbx_1").files

    @classmethod
    def tearDownClass(cls):
        if NODE:
            cls.child.stdin.close()
            cls.child.wait(timeout=5)
            cls.child.stdout.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.local = Path(temp.name)
        self.remote = self.local / "box"
        self.remote.mkdir()
        self.server.reset(self.remote)
        self.src = self.local / "input"
        self.src.write_bytes(DATA)
        self.server.refused = 0
        self.ordinary = True

    def tearDown(self):
        # Only another copy or the rest of a failed one may be in the way of a request.
        if self.ordinary:
            self.assertEqual(self.server.refused, 0)

    def call(self, method, *args, error=None, input=None, **opts):
        args = [str(x) if isinstance(x, Path) else x for x in args]
        if NODE:
            self.child.stdin.write(json.dumps(dict(method=method, args=args, input=input, opts=opts)) + "\n")
            self.child.stdin.flush()
            line = self.child.stdout.readline()
            self.assertTrue(line, "JavaScript adapter exited")
            reply = json.loads(line)
        else:
            def snake(name):
                return re.sub("[A-Z]", lambda m: "_" + m.group().lower(), name)
            if input:
                args[0] = io.BytesIO(Path(args[0]).read_bytes())
            try:
                result = getattr(self.files, snake(method))(*args, **{snake(k): v for k, v in opts.items()})
                reply = dict(result=fingerprint(result) if method == "readBytes" else result)
            except GaaraError as exc:
                reply = dict(error=exc.code, message=str(exc))
        self.assertEqual(reply.get("error"), error, str(reply)[:500])
        return reply.get("message" if error else "result")

    def content(self, size):
        return random.Random(size).randbytes(size)

    def client(self, *steps):
        """Start a separate program that runs these copies together."""
        code = CLIENTS["javascript" if NODE else "python"]
        command = [NODE, "--input-type=module", "-e", code] if NODE else [sys.executable, "-c", code]
        return subprocess.Popen(command + [str(ROOT), json.dumps(steps)], text=True, stdout=subprocess.PIPE,
                                # A shell can start this suite with Ctrl-C ignored.
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                                stderr=subprocess.PIPE, env={
                                    "PATH": os.environ["PATH"], "HOME": str(self.local), "GAARA_API_KEY": KEY,
                                    "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": tempfile.gettempdir(),
                                    "GAARA_URL": "http://127.0.0.1:" + str(self.server.server_port)})

    def settle(self, local=("box", "input")):
        """No stage folder, hidden file, temporary file or command may stay on either side."""
        end = time.monotonic() + 4
        while True:
            left = [str(p.relative_to(self.local)) for p in self.remote.rglob("*") if ".gaara-" in p.name]
            left += sorted({p.name for p in self.local.iterdir()} - {"stages", *local})
            left += [name for name, job in self.server.jobs.items() if job["reader"].is_alive()]
            left += ["running command"] * self.server.commands  # Of a copy that ended early.
            if not left or time.monotonic() > end:
                break
            time.sleep(0.05)
        self.assertEqual(left, [])
        self.assertEqual([job["error"] for job in self.server.jobs.values() if job["error"]], [])

    def limit_space(self, total):
        """Let the sandbox report this much room, less what its files use now."""
        used = "sum(os.lstat(os.path.join(d, f)).st_size for d, _, names in os.walk('.') for f in names)"
        code = f"def space(fd):\n    return max(0, {total} - {used})\n"
        self.used = 0

        def watch(script):
            now = 0
            for path in self.remote.rglob("*"):
                try:
                    now += path.stat().st_size if path.is_file() else 0
                except FileNotFoundError:
                    pass
            self.used = max(self.used, now)
            return script.replace("def space(fd):\n", code)
        self.server.space = watch

    def tight(self, size):
        """Leave no room for all pieces next to the finished file. An upload goes in windows then."""
        self.limit_space(2 * size - 1)

    def test_copy_sizes(self):
        for size in (0, 1, PIECE - 1, PIECE, PIECE + 1, WINDOW, WINDOW + 1):
            with self.subTest(size=size):
                data, saved, s = self.content(size), self.local / "copy", self.server
                self.src.write_bytes(data)
                self.assertEqual(self.call("upload", self.src, "sent", overwrite=True), dict(path="sent", **fingerprint(data)))
                self.assertEqual((self.remote / "sent").read_bytes(), data)
                self.assertEqual([op for op, _ in s.calls], ["prepare", "put", "clean"])
                self.assertEqual(s.raws, [("PUT", i) for i in range(-(-size // PIECE))])
                s.calls, s.raws = [], []
                self.assertEqual(self.call("download", "sent", saved, overwrite=True), dict(path=str(saved), **fingerprint(data)))
                self.assertEqual(saved.read_bytes(), data)
                if size <= PIECE:
                    self.assertLessEqual(len(s.calls) + len(s.raws), max(1, -(-size // (512 * 1024))))
                self.assertLessEqual(s.most, 1)
                self.assertEqual(sum(op == "check" for op, _ in s.calls), size > WINDOW)
                self.settle(("box", "input", "copy"))
                s.reset(self.remote)

    def test_short_download_takes_no_more_steps(self):
        block = 512 * 1024
        for size in (block, block + 1, 2 * block, 3 * block, 3 * block + 1, 4 * block):
            data = self.content(size)
            (self.remote / "data").write_bytes(data)
            self.server.reset(self.remote)
            self.assertEqual(self.call("readBytes", "data"), fingerprint(data))
            self.assertLessEqual(len(self.server.calls) + len(self.server.raws), -(-size // block))

    def test_200mb_each_way(self):
        data = self.content(200_000_000)
        self.src.write_bytes(data)
        counts = []

        def count(method, index, data):
            counts.append(sum(len(list(stage.iterdir())) for stage in self.remote.glob(".gaara-*") if stage.is_dir()))
            return data
        self.assertEqual(self.call("upload", self.src, "new/folder/sent"), dict(path="new/folder/sent", **fingerprint(data)))
        self.assertEqual([op for op, _ in self.server.calls], ["prepare", "put", "clean"])
        self.src.unlink()
        self.server.on_raw = count
        self.call("download", "new/folder/sent", self.src)
        self.assertEqual(self.src.read_bytes(), data)
        self.assertEqual(self.server.most, 1)
        self.assertLessEqual(max(counts), 16)  # Two windows.
        self.settle()

    def together(self, *steps, features=("commands", "parallel_files"), fault=""):
        """Copy in a new program, which asks for the settings of its account again."""
        self.server.features, self.server.fault = list(features), fault
        out, problem = self.client(*steps).communicate(timeout=40)
        self.assertNotIn("error", out + problem)
        self.assertEqual(len(out.splitlines()), len(steps))

    def test_pieces_in_the_wrong_order(self):
        data = self.content(WINDOW + 3 * PIECE + 5)
        self.src.write_bytes(data)

        def late(method, index, data):
            time.sleep({0: 0.5, 5: 0.3, 8: 0.4}.get(index, 0))
            return data
        for tight in (False, True):
            self.server.reset(self.remote)
            self.server.on_raw = late
            if tight:
                self.tight(len(data))
            self.together(["upload", [str(self.src), "sent"], dict(overwrite=True)])
            self.assertEqual((self.remote / "sent").read_bytes(), data)
            self.assertIn(self.server.most, (2, 3, 4), self.server.asked)
            self.settle()
            if not tight:
                (self.remote / "sent").unlink()
        self.server.space = lambda script: script
        self.server.most = 0
        self.together(["download", ["sent", str(self.src)], dict(overwrite=True)])
        self.assertEqual(self.src.read_bytes(), data)
        self.assertIn(self.server.most, (2, 3, 4))
        self.settle()

    def test_no_request_of_an_ordinary_copy_is_refused(self):
        self.server.slow_command = self.server.slow_raw = 0.04
        self.addCleanup(setattr, self.server, "slow_command", 0)
        self.addCleanup(setattr, self.server, "slow_raw", 0)
        for size in (100, 2 * PIECE + 1, 2 * WINDOW + 3):
            data = self.content(size)
            for root in (False, True):
                for tight in (False, True):
                    with self.subTest(size=size, root=root, tight=tight):
                        self.src.write_bytes(data)
                        self.server.reset(self.remote)
                        if tight:
                            self.tight(size)
                        self.call("upload", self.src, "file", root=root, overwrite=True)
                        self.assertEqual((self.remote / "file").read_bytes(), data)
                        # Nobody else can read the second one, so root gets it through commands.
                        for mode in (0o644, 0o600):
                            (self.remote / "file").chmod(mode)
                            self.call("download", "file", self.src, root=root, overwrite=True)
                            self.assertEqual(self.src.read_bytes(), data)
                        self.assertEqual((self.server.refused, self.server.most), (0, 1))
                        (self.remote / "file").unlink()
                        self.settle()

    def test_several_at_once_only_if_the_server_says_so(self):
        data = self.content(4 * PIECE)
        self.src.write_bytes(data)
        (self.remote / "file").write_bytes(data)
        (self.remote / "small").write_bytes(data[:PIECE])
        self.server.slow_raw = 0.1
        self.addCleanup(setattr, self.server, "slow_raw", 0)
        copy = str(self.local / "copy")
        for way in (["upload", [str(self.src), "sent"], {}], ["download", ["file", copy], {}]):
            for features, fault, most in ((("commands",), "", 1), (("commands", "parallel_files"), "", 4),
                                          (("commands", "parallel_files"), "settings", 1)):
                with self.subTest(way=way[0], features=features, fault=fault):
                    self.server.reset(self.remote)
                    self.together(way, features=features, fault=fault)
                    (self.assertEqual if most == 1 else self.assertLessEqual)(self.server.most, most)
                    self.assertGreaterEqual(self.server.most, min(most, 2))
                    self.assertEqual(self.server.asked or 1, 1) if not fault else self.assertGreaterEqual(self.server.asked, 1)
                    done = self.remote / "sent" if way[0] == "upload" else Path(copy)
                    self.assertEqual(done.read_bytes(), data)
                    done.unlink()
        self.server.reset(self.remote)
        self.together(["download", ["small", copy], {}])
        self.assertEqual(self.server.asked, 0)

    def test_a_client_asks_once(self):
        self.src.write_bytes(self.content(PIECE + 1))
        self.call("upload", self.src, "one")
        self.server.asked = 0
        self.call("upload", self.src, "two")
        self.call("download", "two", self.local / "copy")
        self.assertEqual(self.server.asked, 0)

    def test_bad_piece_leaves_everything_as_it_was(self):
        self.ordinary = False
        for size, bad in ((3 * PIECE + 7, 1), (WINDOW + 3 * PIECE, 9)):
            data = self.content(size)
            for fault, code in dict(wrong="invalid_request", short="invalid_request", failed="server_error",
                                    lost="server_unreachable").items():
                for way in ("GET", "PUT"):
                    with self.subTest(size=size, fault=fault, way=way):
                        def spoil(method, index, data):
                            if index != bad:
                                return data
                            return dict(wrong=bytes([data[0] ^ 1]) + data[1:], short=data[:-1], lost=None,
                                        failed=(dict(code="server_error"), 500))[fault]
                        self.server.reset(self.remote)
                        self.server.on_raw = spoil
                        if way == "PUT" and size > WINDOW:
                            self.tight(size)
                        source, dest = (self.remote / "file", self.src) if way == "GET" else (self.src, self.remote / "file")
                        source.write_bytes(data)
                        dest.write_bytes(b"keep")
                        if way == "GET":
                            self.call("download", "file", self.src, overwrite=True, error=code)
                        else:
                            self.call("upload", self.src, "file", overwrite=True, error=code)
                        self.assertEqual(dest.read_bytes(), b"keep")
                        self.settle()

    def test_busy_waits_then_sends_fewer(self):
        data = self.content(WINDOW + 4 * PIECE)
        self.src.write_bytes(data)
        for way, reply in (("PUT", (dict(code="too_many_requests"), 429)), ("GET", (dict(code="server_busy"), 503)),
                           ("GET", (dict(), 429))):
            self.server.reset(self.remote)
            seen, after = [], []

            def refuse(method, index, data, way=way, reply=reply):
                if method == way and index == 2 and not seen:
                    seen.append(time.monotonic())
                    return (*reply, [("Retry-After", "0.6")])
                if index == 2:
                    after.append(time.monotonic())
                if index == 6:
                    self.server.most = 0
                time.sleep(0.05)
                return data
            self.server.on_raw = refuse
            if way == "PUT":
                self.together(["upload", [str(self.src), "sent"], dict(overwrite=True)])
                self.assertEqual((self.remote / "sent").read_bytes(), data)
            else:
                self.together(["download", ["sent", str(self.src)], dict(overwrite=True)])
                self.assertEqual(self.src.read_bytes(), data)
            self.assertGreaterEqual(after[0] - seen[0], 0.6)
            self.assertLessEqual(self.server.most, 2)
            self.settle()

    def test_first_error_ends_the_copy(self):
        def stuck(method, index, data):
            if index != 3:
                time.sleep(wait)
                return data
            time.sleep(0.1)
            return dict(code="permission_denied"), 403
        self.src.write_bytes(self.content(5 * PIECE))
        (self.remote / "file").write_bytes(self.src.read_bytes())
        for wait, features in ((0, ["commands"]), (6, ["commands", "parallel_files"])):
            self.server.reset(self.remote)
            self.server.on_raw, self.server.features = stuck, features
            start = time.monotonic()
            for way in (["download", ["file", str(self.local / "copy")], {}], ["upload", [str(self.src), "other"], {}]):
                out, problem = self.client(way).communicate(timeout=20)
                self.assertEqual(json.loads(out), dict(error="permission_denied"), problem)
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual(self.server.raws[8:], [])
            self.assertEqual([p.name for p in self.remote.iterdir()], ["file"])

    def interrupt(self, sig, after=10, hold=0.2):
        data = self.content(2 * WINDOW + 5)
        self.ordinary = False
        for way in ("download", "upload"):
            self.server.reset(self.remote)
            if way == "upload" and after == 10:
                self.tight(len(data))
            self.server.on_guest = lambda op, args, script: script.replace("IDLE = 1800", "IDLE = 1.5")
            source, dest = (self.remote / "file", self.src) if way == "download" else (self.src, self.remote / "file")
            source.write_bytes(data)
            dest.write_bytes(b"keep")
            args = ["file", str(self.src)] if way == "download" else [str(self.src), "file"]

            def stop(method, index, data):
                if index == after:
                    child.send_signal(sig)
                    time.sleep(hold)
                return data
            self.server.on_raw = stop
            child = self.client([way, args, dict(overwrite=True)])
            out, problem = child.communicate(timeout=20)
            self.assertEqual(child.returncode, -sig, out + problem)
            self.assertEqual(dest.read_bytes(), b"keep")
            yield

    def test_ctrl_c_leaves_nothing(self):
        # The last one is still on its way in the server while the copy tidies up.
        for after, hold in ((1, 0.2), (10, 0.2), (1, 1.5), (10, 1.5)):
            with self.subTest(after=after, hold=hold):
                for _ in self.interrupt(signal.SIGINT, after, hold):
                    self.settle()

    def test_sandbox_tidies_up_after_a_killed_program(self):
        for _ in self.interrupt(signal.SIGKILL):
            self.settle({p.name for p in self.local.iterdir()})  # Nobody is left to tidy up on this side.

    def test_changed_during_the_copy(self):
        self.ordinary = False
        data = self.content(2 * WINDOW + 5)

        def rewrite(op, args, script):
            if op == "read" and args["offset"] == 2 * WINDOW:
                with (self.remote / "file").open("r+b") as f:
                    f.write(b"new")
            return script
        self.server.on_guest = rewrite
        (self.remote / "file").write_bytes(data)
        self.src.write_bytes(b"keep")
        self.call("download", "file", self.src, overwrite=True, error="invalid_request")
        self.assertEqual(self.src.read_bytes(), b"keep")
        self.settle()
        self.server.reset(self.remote)
        self.src.write_bytes(data)
        (self.remote / "file").write_bytes(b"keep")

        def edit(method, index, data):
            if index == 9:
                with self.src.open("r+b") as f:
                    f.write(b"new")
            return data
        self.server.on_raw = edit
        self.call("upload", self.src, "file", overwrite=True, error="invalid_request")
        self.assertEqual((self.remote / "file").read_bytes(), b"keep")
        self.settle()

    def stages(self):
        log = self.local / "stages"
        return log.read_text().split() if log.exists() else []

    def test_root_download_of_a_readable_file(self):
        for gaara in (True, False):
            for size in (5 * PIECE + 3, 2 * WINDOW + 1):
                data = self.content(size)
                self.server.reset(self.remote)
                self.server.gaara = gaara
                (self.remote / "file").write_bytes(data)
                (self.remote / "file").chmod(0o644 if gaara else 0o600)  # Without gaara, pieces are for root too.
                self.call("download", "file", self.src, root=True, overwrite=True)
                self.assertEqual(self.src.read_bytes(), data)
                self.assertEqual(sorted(i for _, i in self.server.raws), list(range(-(-size // PIECE))))
                self.assertTrue(all(root for op, root in self.server.calls))
                self.settle()
        self.assertEqual(len(self.stages()), 2)

    def test_root_download_of_a_private_file(self):
        (self.remote / "private").mkdir()
        for name, size, mode, folder in (("secret", WINDOW + 1, 0o600, 0o755), ("private/file", 5 * PIECE + 3, 0o644, 0o700)):
            data = self.content(size)
            self.server.reset(self.remote)
            (self.remote / name).write_bytes(data)
            (self.remote / name).chmod(mode)
            (self.remote / "private").chmod(folder)
            self.call("download", name, self.src, root=True, overwrite=True)
            self.assertEqual(self.src.read_bytes(), data)
            self.assertEqual((self.stages(), self.server.raws), ([], []))
            self.assertGreaterEqual(self.server.most_commands, 5)
            self.assertLessEqual(self.server.most_commands, 7)  # Six and the check of a long file.
            self.settle()
            (self.remote / name).unlink()

    def test_root_download_loses_the_right_to_read(self):
        data = self.content(WINDOW + 2 * PIECE + 7)
        (self.remote / "folder").mkdir()
        (self.remote / "folder/file").write_bytes(data)

        def close(op, args, script):
            if op == "read" and args["offset"] == WINDOW:
                (self.remote / "folder").chmod(0o700)
            return script
        self.server.on_guest = close
        self.call("download", "folder/file", self.src, root=True, overwrite=True)
        self.assertEqual(self.src.read_bytes(), data)
        self.assertEqual(sorted(i for _, i in self.server.raws), list(range(8)))
        self.settle()

    def test_slow_line_gets_one_short_reply_at_a_time(self):
        data, wide = self.content(1200000), []
        (self.remote / "secret").write_bytes(data)
        (self.remote / "secret").chmod(0o600)

        def look(op, args, script):
            wide.append(args.get("wide", False))
            return script
        self.server.on_guest = look
        self.server.rate = 300000
        self.call("download", "secret", self.src, root=True, overwrite=True)
        self.assertEqual(self.src.read_bytes(), data)
        self.assertEqual((self.server.most_commands, wide), (1, [False] * 3))

    def test_broken_second_half_of_a_reply(self):
        data = self.content(4 * PIECE)
        (self.remote / "secret").write_bytes(data)
        (self.remote / "secret").chmod(0o600)
        for spoil, good in ((lambda text: text[:-5] + "!" + text[-4:], False), (lambda text: "warning\n" + text, False),
                            (lambda text: text[:-3], False), (lambda text: text[:8], True)):
            self.server.reset(self.remote)
            done = []

            def answer(op, args, output, stderr):
                if args.get("wide") and args["offset"] > PIECE and not done:
                    done.append(1)
                    stderr = spoil(stderr)
                return output, stderr
            self.server.on_answer = answer
            self.src.write_bytes(b"keep")
            self.call("download", "secret", self.src, root=True, overwrite=True, error=None if good else "invalid_request")
            # A valid but short half is fetched again from where it ends.
            self.assertEqual(self.src.read_bytes(), data if good else b"keep")
            self.assertEqual(done, [1])
            self.settle()

    def test_root_upload_of_a_long_file(self):
        data = self.content(WINDOW + PIECE)
        self.src.write_bytes(data)
        self.tight(len(data))
        self.call("upload", self.src, "folder/file", root=True)
        self.assertEqual((self.remote / "folder/file").read_bytes(), data)
        self.assertTrue(all(root for op, root in self.server.calls))
        self.settle()

    def test_little_space(self):
        size = WINDOW + 2 * PIECE + 9
        data = self.content(size)
        self.src.write_bytes(data)
        for spare, raws in ((5 * PIECE, True), (PIECE + 100, True), (PIECE - 1, None)):
            with self.subTest(upload=spare):
                self.server.reset(self.remote)
                self.limit_space(size + spare)
                if raws is None:
                    self.assertIn("space", self.call("upload", self.src, "sent", error="invalid_request"))
                    self.assertEqual(self.server.raws, [])
                else:
                    self.call("upload", self.src, "sent")
                    self.assertEqual((self.remote / "sent").read_bytes(), data)
                    self.assertLessEqual(self.used, size + spare)
                    (self.remote / "sent").unlink()
                self.settle()
        (self.remote / "file").write_bytes(data)
        for spare, raws in ((5 * PIECE, True), (2 * PIECE + 100, True), (PIECE, False), (0, False)):
            with self.subTest(download=spare):
                self.server.reset(self.remote)
                self.limit_space(size + spare)
                self.call("download", "file", self.src, overwrite=True)
                self.assertEqual(self.src.read_bytes(), data)
                self.assertEqual(bool(self.server.raws), raws)
                self.assertLessEqual(self.used, size + spare)
                self.settle()

    def test_full_disk_during_a_download(self):
        data = self.content(WINDOW + 2 * PIECE)
        (self.remote / "file").write_bytes(data)

        def full(op, args, script):
            line = "handle = os.open(leaf,"
            return script.replace(line, "if int(leaf) > 5: raise OSError(errno.ENOSPC, 'test')\n                " + line)
        self.server.on_guest = full
        self.call("download", "file", self.src, overwrite=True)
        self.assertEqual(self.src.read_bytes(), data)
        self.assertEqual({index for _, index in self.server.raws}, set(range(6)))
        self.settle()

    def test_read_only_workspace(self):
        data = self.content(PIECE)
        (self.remote / "file").write_bytes(data)
        self.remote.chmod(0o500)
        self.addCleanup(self.remote.chmod, 0o700)
        self.call("download", "file", self.src, overwrite=True)
        self.assertEqual((self.src.read_bytes(), self.server.raws), (data, []))

    def test_server_without_long_commands(self):
        self.server.features = []
        data = self.content(WINDOW + 1)
        self.src.write_bytes(data)
        self.tight(len(data))
        self.call("upload", self.src, "sent")
        self.assertEqual((self.remote / "sent").read_bytes(), data)
        self.server.space = lambda script: script
        self.call("download", "sent", self.src, overwrite=True)
        self.assertEqual(self.src.read_bytes(), data)
        self.assertEqual(self.server.jobs, {})
        self.settle()

    def copies_at_the_same_time(self, programs):
        data = self.content(WINDOW + PIECE + 1)
        self.src.write_bytes(data)
        for name, mode in (("file", 0o644), ("secret", 0o600)):
            (self.remote / name).write_bytes(data)
            (self.remote / name).chmod(mode)
        steps = [["upload", [str(self.src), "first"], {}], ["upload", [str(self.src), "second"], {}],
                 ["download", ["file", str(self.local / "copy")], {}],
                 ["download", ["secret", str(self.local / "private")], dict(root=True)]]
        children = [self.client(*steps[i::programs]) for i in range(programs)]
        for child in children:
            out, problem = child.communicate(timeout=40)
            self.assertEqual((child.returncode, out.count(fingerprint(data)["sha256"])), (0, 4 // programs), out + problem)
        for path in (self.remote / "first", self.remote / "second", self.local / "copy", self.local / "private"):
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.server.most, 1)
        self.settle(("box", "input", "copy", "private"))

    def test_copies_of_one_program_take_turns(self):
        self.copies_at_the_same_time(1)

    def test_copies_of_two_programs_wait_for_each_other(self):
        self.ordinary = False
        self.copies_at_the_same_time(2)

    def test_lost_and_late_commands_leave_nothing(self):
        self.ordinary = False
        data = self.content(WINDOW + PIECE)
        for op, way in (("prepare", "upload"), ("append", "upload"), ("read", "download"), ("next", "download")):
            for late in (False, True):
                with self.subTest(op=op, late=late):
                    self.server.reset(self.remote)
                    source, dest = (self.remote / "file", self.src) if way == "download" else (self.src, self.remote / "file")
                    source.write_bytes(data)
                    dest.write_bytes(b"keep")
                    threads = []

                    def lose(name, args, script):
                        if name != ("read" if op == "next" else op) or op == "next" and not args["offset"]:
                            return script

                        def run():
                            time.sleep(0.15 if late else 0)
                            self.server.guest(["", "-ISB", "-c", script, name, json.dumps(args)], False).communicate()
                        threads.append(threading.Thread(target=run))
                        threads[-1].start()
                        if not late:
                            threads[-1].join()
                        return None
                    self.server.on_guest = lose
                    if op == "append":
                        self.tight(len(data))
                    args = ["file", self.src] if way == "download" else [self.src, "file"]
                    self.call(way, *args, overwrite=True, error="server_unreachable")
                    for thread in threads:
                        thread.join()
                    self.assertEqual(dest.read_bytes(), b"keep")
                    self.settle()

    def test_refused_destination_sends_nothing(self):
        (self.remote / "old").write_bytes(b"keep")
        self.call("upload", self.src, "old", error="already_exists")
        self.assertEqual(([op for op, _ in self.server.calls], self.server.raws), (["prepare"], []))

    def test_same_copy_guest(self):
        self.assertEqual(COPY, (ROOT / "typescript/copy-guest.py").read_text())

    def test_metadata_and_odd_names(self):
        (self.remote / ODD).write_bytes(DATA)
        (self.remote / "broken").symlink_to("missing")
        (self.remote / "sub").mkdir()
        rows = self.call("list", ".")
        self.assertEqual([r["type"] for r in rows], ["file", "link", "dir"])
        self.assertEqual(rows[0], self.call("stat", ODD))
        self.assertEqual(rows[1]["target"], "missing")
        if not NODE:
            self.assertEqual((rows[0].name, rows[1].target), (ODD, "missing"))
        self.assertEqual(rows[0]["size"], len(DATA))
        self.assertTrue(rows[0]["owner"] and rows[0]["group"] and rows[0]["modified"].endswith("Z"))
        self.assertTrue(self.call("exists", "broken"))
        self.assertFalse(self.call("exists", "missing"))
        self.call("stat", "missing", error="not_found")
        self.call("list", ODD, error="not_directory")
        self.call("remove", "broken")
        self.assertFalse(self.call("exists", "broken"))

    def test_missing_sandbox_is_not_a_missing_file(self):
        self.server.fault = "gone"
        self.call("exists", "missing", error="not_found")

    def test_refusal_is_not_a_lost_reply(self):
        self.server.fault = "limit"
        self.call("mkdir", "denied", error="running_limit")
        self.assertEqual(self.server.calls, [("mkdir", False)])

    def test_empty_and_recursive_remove(self):
        self.call("mkdir", "a/b", error="not_found")
        self.call("mkdir", "a/b", parents=True)
        self.call("mkdir", "a/b", parents=True)
        self.call("mkdir", "a/b", error="already_exists")
        self.call("remove", "a", error="not_empty")
        self.call("remove", "a/b")
        (self.remote / "a/link").symlink_to(self.src)
        self.call("remove", "a", recursive=True)
        self.assertTrue(self.src.exists())
        self.assertFalse((self.remote / "a").exists())

    def test_move_chmod(self):
        (self.remote / "old").write_bytes(DATA)
        (self.remote / ODD).write_bytes(b"keep")
        self.call("move", "old", ODD, error="already_exists")
        self.assertEqual((self.remote / ODD).read_bytes(), b"keep")
        self.call("move", "old", ODD, overwrite=True)
        self.call("chmod", ODD, 0o640)
        self.assertEqual(self.call("stat", ODD)["mode"], 0o640)
        self.assertFalse(self.call("exists", "old"))
        self.assertEqual((self.remote / ODD).read_bytes(), DATA)

    def test_invalid_arguments_are_local(self):
        self.call("chmod", "file", -1, error="invalid_request")
        self.call("upload", self.src, "file", mode=4096, error="invalid_request")
        self.call("remove", "dir", recursive=1, error="invalid_request")
        self.call("list", "../outside", error="invalid_request")
        for name in ("/", ".", "/workspace", "/home/gaara", "/root"):
            self.call("remove", name, recursive=True, root=True, error="permission_denied")
        self.assertFalse(self.server.calls)

    def test_21mb_each_way(self):
        self.src.write_bytes(BIG)
        target = "dir/missing/" + ODD
        saved = self.local / "copy"
        self.assertEqual(self.call("upload", self.src, target), dict(path=target, **fingerprint(BIG)))
        self.assertEqual(self.call("stat", target)["mode"], 0o644)
        self.assertEqual(self.call("download", target, saved), dict(path=str(saved), **fingerprint(BIG)))
        self.assertEqual(saved.read_bytes(), BIG)
        self.assertEqual(self.call("readBytes", target), fingerprint(BIG))

    def test_upload_stream_bytes_mode_and_existing(self):
        self.call("upload", self.remote, "folder", error="is_directory")
        for source in ("stream", "bytes", "buffer"):
            self.call("upload", self.src, source, input=source, mode=0o640)
            self.assertEqual(self.call("readBytes", source), fingerprint(DATA))
        self.src.write_bytes(b"new")
        self.assertNotIn("--force", self.call("upload", self.src, "stream", error="already_exists"))
        self.assertEqual((self.remote / "stream").read_bytes(), DATA)
        self.call("upload", self.src, "stream", overwrite=True)
        self.assertEqual(self.call("stat", "stream")["mode"], 0o640)
        self.assertEqual((self.remote / "stream").read_bytes(), b"new")
        self.call("download", "stream", self.src, error="already_exists")

    def test_empty_file(self):
        self.src.write_bytes(b"")
        self.call("upload", self.src, "empty")
        self.assertEqual(self.call("readBytes", "empty"), fingerprint(b""))

    def test_limits_before_transfer(self):
        with (self.remote / "large").open("wb") as f:
            f.truncate(100000001)
        self.call("readBytes", "large", error="too_large")
        with self.src.open("wb") as f:
            f.truncate(500000001)
        # The limit for one file is the room in the sandbox. Nothing is sent without it.
        self.limit_space(500000000)
        message = self.call("upload", self.src, "large", overwrite=True, error="invalid_request")
        self.assertEqual(message, "There is not enough space in the sandbox.")
        self.assertEqual((self.remote / "large").stat().st_size, 100000001)
        self.assertEqual(self.server.raws, [])
        self.settle()

    def test_no_python(self):
        self.server.fault = "missing_python"
        msg = self.call("mkdir", "test", error="not_supported")
        self.assertEqual(msg, "This sandbox has no Python 3, so file commands can't run in it.")

    def test_failed_download_keeps_local(self):
        for fault in ("changed", "checksum", "lost_read"):
            self.server.fault = fault
            (self.remote / "data").write_bytes(DATA)
            self.src.write_bytes(b"keep")
            self.call("download", "data", self.src, overwrite=True,
                      error="server_unreachable" if fault == "lost_read" else "invalid_request")
            self.assertEqual(self.src.read_bytes(), b"keep")
            self.assertEqual(sorted(x.name for x in self.local.iterdir()), ["box", "input"])

    def test_failed_upload_preserves_old(self):
        for fault in ("space", "corrupt", "lost_part"):
            self.server.fault = fault
            (self.remote / "old").write_bytes(b"keep")
            self.call("upload", self.src, "old", overwrite=True,
                      error="server_unreachable" if fault == "lost_part" else "invalid_request")
            self.assertEqual((self.remote / "old").read_bytes(), b"keep")
            self.assertEqual(list(self.remote.iterdir()), [self.remote / "old"])

    def test_lost_confirmation_does_not_repeat(self):
        self.server.fault = "lost"
        self.assertIn("may have changed", self.call("upload", self.src, "new", error="server_unreachable"))
        self.assertEqual(self.server.calls.count(("put", False)), 1)
        self.assertEqual((self.remote / "new").read_bytes(), DATA)

    def test_root_refusal(self):
        for reason in ("refused", "ignored_root"):
            self.server.fault = reason
            self.assertIn("root", self.call("mkdir", "denied", root=True, error="not_supported"))
            self.assertFalse((self.remote / "denied").exists())

    def test_root_forwarding(self):
        folder = self.local / "source"
        folder.mkdir()
        (folder / "note").write_bytes(b"note")
        self.call("mkdir", "dest", root=True)
        self.call("push", folder, path="dest", root=True)
        self.call("upload", self.src, "dest/file", root=True)
        self.assertEqual(len(self.call("list", "dest", root=True)), 2)
        self.call("move", "dest/file", "dest/moved", root=True)
        self.assertTrue(self.call("exists", "dest/moved", root=True))
        self.call("chmod", "dest/moved", 0o644, root=True)
        self.assertEqual(self.call("stat", "dest/moved", root=True)["mode"], 0o644)
        self.assertEqual(self.call("readBytes", "dest/moved", root=True), fingerprint(DATA))
        self.call("download", "dest/note", self.local / "copy", root=True)
        self.assertEqual((self.local / "copy").read_bytes(), b"note")
        self.call("remove", "dest", recursive=True, root=True)
        self.assertTrue(all(root for op, root in self.server.calls))

    def test_root_ownership(self):
        self.server.fault = "owner"
        target = self.remote / "old"
        target.write_bytes(b"old")
        target.chmod(0o640)
        original = target.stat()
        self.call("upload", self.src, "old", overwrite=True, root=True)
        self.assertEqual((self.remote / "owner-call").read_text(), f"{original.st_uid}:{original.st_gid}")
        self.assertEqual(self.call("stat", "old", root=True)["mode"], 0o640)
        self.assertTrue(all(root for op, root in self.server.calls))

    def test_root_parent_swap(self):
        self.server.fault = "swap"
        (self.remote / "parent").mkdir()
        outside = self.local / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"safe")
        self.call("upload", self.src, "parent/file", overwrite=True, root=True)
        self.assertEqual((outside / "file").read_bytes(), b"safe")
        self.assertEqual((self.remote / "original/file").read_bytes(), DATA)

    def test_root_stage_swap(self):
        self.server.fault = "stage_swap"
        outside = self.local / "outside"
        outside.mkdir()
        (outside / "0").write_bytes(DATA)
        self.call("upload", self.src, "file", root=True, error="not_directory")
        self.assertFalse((self.remote / "file").exists())
        self.assertTrue((outside / "0").exists())

    def test_root_links(self):
        (self.remote / "link").symlink_to(self.src)
        (self.remote / "folder").symlink_to(self.local)
        self.assertEqual(self.call("stat", "link", root=True)["type"], "link")
        self.call("chmod", "link", 0o777, root=True, error="permission_denied")
        self.call("upload", self.src, "link", root=True, overwrite=True, error="permission_denied")
        self.call("mkdir", "folder/new", root=True, error="not_directory")
        self.call("readBytes", "link", root=True, error="permission_denied")
        self.call("remove", "folder", root=True, recursive=True)
        self.assertEqual(self.src.read_bytes(), DATA)
        self.assertFalse((self.local / "new").exists())

    def test_push(self):
        folder = self.local / "source"
        folder.mkdir()
        def git(*args):
            subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)
        git("init", "-q")
        (folder / "tracked").write_bytes(b"old")
        git("add", "tracked")
        (folder / ".gitignore").write_text("tracked\nignored\n")
        (folder / "ignored").write_bytes(b"ignore")
        (folder / "tracked").write_bytes(b"new")
        (folder / "public").write_bytes(DATA)
        (folder / ".env").write_text("private")
        (folder / "key").write_text("(sk-" + "a"*24 + ")")
        (folder / "secrets.py").write_text("password = get_password()")
        (folder / "link").symlink_to(self.src)
        report = self.call("push", folder, dryRun=True)
        self.assertFalse(self.server.calls)
        self.assertEqual(report["files"], [".gitignore", "public", "secrets.py", "tracked"])
        self.assertEqual([e["name"] for e in report["skipped"]], [".env", "key", "link"])
        self.assertEqual(self.call("push", folder), report)
        self.assertEqual((self.remote / "tracked").read_bytes(), b"new")
        self.assertIn("overwrite", self.call("push", folder, error="already_exists"))
        result = self.call("push", folder, overwrite=True, includeSecrets=True)
        self.assertEqual(result["secrets"], [".env", "key"])
        self.assertFalse((self.remote / "link").exists())


if __name__ == "__main__":
    # Remove the temporary folders also when somebody ends this program.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    unittest.main()
