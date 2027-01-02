"""How long a request waits for a sandbox that has to wake first. The clock runs SPEED times as fast, the code is the real one."""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh import Gaara, GaaraError, client, commands, desktop, snapshots
from gaara_sh import cpu

KEY = "fake-waiting-key"
SPEED = 25
BOX = dict(id="sbx_1", name="box", state="running", size="small", vcpu=2, memory_mb=4096, disk_gb=40, internet=False)
CONFIG = dict(engine=True, sizes=[dict(size="small", vcpu=2, memory_mb=4096, disk_gb=40)], size="small",
              features=["commands", "env", "lifetime", "auto-stop", "desktop", "modes", "snapshot", "fork"])
SNAPSHOT = dict(id="snap_1", name="base", source_id="sbx_1", source_name="box", size="small", disk_gb=40,
                created_at="2026-12-28T12:00:00Z", bytes_used=5, internet=False)
KEYED = ("start", "extend", "snapshot", "fork", "restore")  # These send one key with every try.
TIMEOUT = "The Gaara request timed out."
LOST = "The sandbox may have been created. Check with client.list() before trying again."


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, data, status=200, kind="application/json", pause=0):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw[:2])
            self.wfile.flush()
            time.sleep(pause / SPEED)
            self.wfile.write(raw[2:])
        except OSError:
            pass  # The client gave up.

    def act(self):
        server = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.removeprefix("/v1/sandboxes")
        post = self.command == "POST"
        name = {"/sbx_get": "get", "/sbx_1/wake": "wake", "/sbx_1/start": "start", "/sbx_1/exec": "run", "/sbx_1/commands": "background",
                "/sbx_1/commands/job.1/stop": "stop", "/sbx_1/files/raw?path=read": "read", "/sbx_1/files/raw?path=write": "write",
                "/sbx_1/files/raw?path=slow": "slow", "/sbx_1/desktop/actions": "desktop", "/api/config": "settings", "/sbx_1/extend": "extend",
                "/sbx_1/snapshots": "snapshot", "/sbx_1/fork": "fork", "/v1/snapshots/base": "lookup"}.get(path)
        if not path:
            name = "create" if post else "list"
        if name == "create" and json.loads(raw).get("name") != "create":
            name = "restore" if "from_snapshot" in json.loads(raw) else "cpu"
        with server.lock:
            server.sent.setdefault(name, []).append((self.headers.get("Idempotency-Key"), raw))
        if name == "lookup":
            return self.reply(SNAPSHOT)
        if server.keyed and name in KEYED:
            return self.once(name, raw)
        if name == "start":
            server.woken = time.monotonic() + server.wait / SPEED
            return self.reply(dict(BOX, state="waking"))
        if name == "settings" and not server.settings:
            return self.reply(CONFIG)
        if name is None:
            return self.reply(dict(BOX, state="waking" if time.monotonic() < server.woken else "running"))
        if name != "slow":
            time.sleep((60 if name in ("read", "write") and server.wait == 70 else server.wait) / SPEED)
        if server.wait > 100:
            self.close_connection = True
            return
        if name in ("read", "slow"):
            return self.reply(b"data", kind="application/octet-stream", pause=60 if name == "slow" else 0)
        self.reply({"list": dict(sandboxes=[BOX]), "get": dict(BOX, id="sbx_get"), "write": dict(written=True, bytes=4), "desktop": dict(windows=[]), "stop": {},
                    "run": dict(exit_code=0, stdout="", stderr=""), "settings": CONFIG,
                    "background": dict(command_id=json.loads(raw)["command_id"], state="running") if name == "background" else {},
                    }.get(name, BOX), 201 if name in ("create", "cpu") else 200)

    def once(self, name, raw):
        """The first try of a key does the work, and every other one waits for its result."""
        server, key = self.server, self.headers.get("Idempotency-Key")
        if server.keyed == "closed":
            self.close_connection = True
            return
        with server.lock:
            ready = server.made.setdefault((name, key), time.monotonic() + server.wait / SPEED)
        time.sleep(max(0, ready - time.monotonic()))
        if server.wait > 100:
            self.close_connection = True
            return
        self.reply({"start": BOX, "extend": dict(BOX, extended_by=600, cut_to_end=False, started=False, repeated=False),
                    "snapshot": dict(SNAPSHOT, id="snap_2", name="kept"), "fork": dict(BOX, id="sbx_2", name="copy", forked_from="sbx_1"),
                    "restore": dict(BOX, id="sbx_2", name="copy", from_snapshot_id="snap_1")}[name], 200 if name in ("start", "extend") else 201)

    do_GET = do_POST = do_PUT = act


def python_cases(names):
    began, limit, sleep = time.monotonic(), socket.socket.settimeout, time.sleep
    clock = SimpleNamespace(monotonic=lambda: (time.monotonic() - began) * SPEED, sleep=lambda seconds: sleep(seconds / SPEED))

    def faster(self, seconds):
        limit(self, seconds if seconds is None else seconds / SPEED)

    with patch.object(client, "time", clock), patch.object(commands, "time", clock), patch.object(desktop, "time", clock), \
            patch.object(snapshots, "time", clock), patch.object(cpu, "time", SimpleNamespace(**{**vars(time), **vars(clock)})), \
            patch.object(socket.socket, "settimeout", faster):
        gaara = Gaara()
        box = gaara.get("sbx_1")
        acts = dict(
            get=lambda: gaara.get("sbx_get"), list=gaara.list, create=lambda: gaara.create("create"), wake=box.wake, start=box.start,
            run=lambda: box.run("true"), background=lambda: box.commands.start("true"), stop=lambda: box.commands.attach("job.1").stop(),
            read=lambda: box.files.read("read"), write=lambda: box.files.write("write", "data"), slow=lambda: box.files.read("slow"),
            extend=lambda: box.extend(600), snapshot=lambda: box.snapshot("kept"), fork=lambda: box.fork("copy"),
            restore=lambda: gaara.create("copy", from_snapshot="base"),
            desktop=box.desktop.windows, settings=lambda: gaara.supports("env"), cpu=lambda: cpu.Client().create(timeout=30))

        def one(name):
            start, error = clock.monotonic(), None
            try:
                acts[name]()
            except GaaraError as cause:
                error = [cause.code, cause.message]
            except cpu.GaaraError as cause:
                error = [type(cause).__name__, str(cause)]
            return name, [error, clock.monotonic() - start]

        with ThreadPoolExecutor(len(names)) as pool:
            return dict(pool.map(one, names))


class Server(ThreadingHTTPServer):
    daemon_threads, block_on_close, request_queue_size = True, False, 50


class Waiting(unittest.TestCase):
    def setUp(self):
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.lock, self.server.woken, self.server.settings = threading.Lock(), 0, False
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def both(self, wait, names, check, settings=False, keyed=False):
        """wait: the seconds until the service answers, on the fast clock."""
        for language in ("python", "javascript"):
            with self.subTest(language):
                self.server.wait, self.server.settings, self.server.sent, self.server.woken = wait, settings, {}, 0
                self.server.keyed, self.server.made = keyed, {}
                env = dict(GAARA_URL=f"http://127.0.0.1:{self.server.server_port}", GAARA_API_KEY=KEY, SPEED=str(SPEED))
                if language == "python":
                    with patch.dict(os.environ, env):
                        found = python_cases(names)
                else:
                    shown = subprocess.run([shutil.which("node"), ROOT / "tests/waiting-fixture.mjs", *names],
                                           env={**os.environ, **env}, capture_output=True, text=True, timeout=60)
                    self.assertEqual((shown.returncode, shown.stderr), (0, ""))
                    found = json.loads(shown.stdout)
                self.assertEqual(list(found), list(names))
                for name, (error, seconds) in found.items():
                    with self.subTest(name):
                        check(name, error, seconds, self.server.sent[name])

    def test_late_answers_arrive_and_nothing_is_sent_twice(self):
        """70 seconds for a request and 60 for a file, or 60 in the middle of one."""
        def check(name, error, seconds, sent):
            self.assertIsNone(error)
            self.assertGreater(seconds, 59)
            self.assertEqual(len(sent), 1)
        self.both(70, ("get", "list", "create", "wake", "start", "run", "background", "stop", "read", "write", "slow", "desktop"), check)

    def test_no_answer(self):
        def check(name, error, seconds, sent):
            self.assertEqual(error, ["timeout", LOST if name == "create" else TIMEOUT])
            self.assertTrue(94 < seconds < 115, seconds)
            self.assertEqual(len(sent), 1)
        self.both(150, ("get", "list", "create", "wake", "run", "read", "write"), check)

    def test_settings_wake_nothing(self):
        def check(name, error, seconds, sent):
            self.assertEqual(error, ["timeout", TIMEOUT])
            self.assertTrue(59 < seconds < 80, seconds)
        self.both(150, ("settings",), check, settings=True)

    def test_a_shorter_time_of_the_caller_stays(self):
        """A longer one: test_still_starting in test_busy.py."""
        def check(name, error, seconds, sent):
            self.assertEqual(error[0], "timeout")
            self.assertTrue(29 < seconds < 50, seconds)
            self.assertEqual(len(sent), 1)
        self.both(150, ("cpu",), check)

    def test_a_silent_try_goes_on_with_its_key(self):
        """The sandbox is awake after 70 seconds. The work is done once, and a later try brings its result."""
        def check(name, error, seconds, sent):
            self.assertIsNone(error)
            self.assertTrue(69 < seconds < 95, seconds)
            self.assertEqual(len(set(sent)), 1)
            self.assertTrue(sent[0][0])
            self.assertEqual([key for key in self.server.made if key[0] == name], [(name, sent[0][0])])
            self.assertIn(len(sent), (3, 4))
        self.both(70, KEYED, check, keyed="silent")

    def test_every_try_stays_silent(self):
        def check(name, error, seconds, sent):
            self.assertEqual(error[0], "timeout")
            self.assertRegex(error[1], r"^The (time may have been added|sandbox may be running|snapshot may exist|new sandbox may exist)")
            self.assertTrue(94 < seconds < 115, seconds)
            self.assertEqual(len(set(sent)), 1)
            self.assertIn(len(sent), (4, 5))
        self.both(150, KEYED, check, keyed="silent")

    def test_a_closed_connection_of_an_order_ends_after_three_tries(self):
        def check(name, error, seconds, sent):
            self.assertEqual(error[0], "server_unreachable")
            self.assertLess(seconds, 30)
            self.assertEqual((len(sent), len(set(sent))), (3, 1))
        self.both(0, KEYED, check, keyed="closed")

    def test_a_closed_connection_fails_at_once(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{free.getsockname()[1]}"
        start = time.monotonic()
        with self.assertRaises(GaaraError) as caught:
            Gaara(KEY, url).list()
        self.assertEqual(caught.exception.code, "server_unreachable")
        code = f'import {{ Gaara }} from "./index.js"; new Gaara({{ apiKey: "{KEY}", url: "{url}" }}).list().catch(e => console.log(e.code));'
        shown = subprocess.run([shutil.which("node"), "--input-type=module", "-e", code], cwd=ROOT / "typescript", capture_output=True, text=True, timeout=30)
        self.assertEqual(shown.stdout.strip(), "server_unreachable")
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
