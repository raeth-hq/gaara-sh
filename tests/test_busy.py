"""Exercise VM creation retries against a loopback server in both SDKs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh import Gaara, GaaraError, client
from gaara_sh.cpu import Client, CreateSandboxFromSnapshotParams

KEY = "fake-busy-key"
SIZE = dict(size="small", vcpu=2, memory_mb=4096, disk_gb=40)
SOURCE = dict(SIZE, id="sbx_source", name="source", internet=False, state="running", mode="standby", idle_minutes=15)
SNAPSHOT = dict(id="snap_1", name="base", source_id=SOURCE["id"], source_name=SOURCE["name"],
                size="small", disk_gb=40, created_at="2026-12-28T12:00:00Z", bytes_used=5, internet=False)
OPS = ("create", "restore", "fork", "cpu-create", "cpu-restore", "cpu-fork")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, status=200, delay=None):
        content = json.dumps(value).encode()
        self.send_response(status)
        if delay is not None:
            self.send_header("Retry-After", delay)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.path == "/api/config":
            return self.reply(dict(sizes=[SIZE], features=["modes", "snapshot", "fork"], engine=False))
        if self.path == "/v1/sandboxes/sbx_source":
            return self.reply(SOURCE)
        if self.path in ("/v1/snapshots/base", "/v1/snapshots/snap_1"):
            return self.reply(SNAPSHOT)
        self.reply({}, 404)

    def do_POST(self):
        server = self.server
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        server.posts.append((self.path, raw, self.headers.get("Idempotency-Key")))
        server.times.append(time.monotonic())
        attempt = len(server.posts)
        if server.scenario == "cut" and attempt == 2:
            return  # A lost reply after a busy refusal must not enable unguarded replay.
        if attempt <= 2 or server.scenario == "budget" and attempt <= 4:
            delay = {"absent": None, "long": "60", "invalid": "later", "short": "10", "abort": "20",
                     "config": "10", "budget": "20"}.get(server.scenario, "0.05")
            status = 409 if server.scenario == "wrong-status" else 429 if attempt == 1 else 503
            code = "capacity" if server.scenario == "other" else "server_busy"
            return self.reply(dict(code=code, retry_after=1), status, delay)
        row = dict(SOURCE, id="sbx_copy", name="copy")
        if self.path.endswith("/fork"):
            row.update(forked_from=SOURCE["id"])
        if "from_snapshot" in json.loads(raw):
            row.update(from_snapshot_id=SNAPSHOT["id"])
        self.reply(row, 201)


def python_case(operation, scenario):
    cpu = operation.startswith("cpu")
    api = Client() if cpu else Gaara()
    timeout = 1 if scenario == "short" else 60
    elapsed = 0

    def sleep(delay):
        nonlocal elapsed
        if scenario == "budget":
            elapsed += delay
        else:
            time.sleep(delay)

    clock = SimpleNamespace(sleep=sleep, monotonic=lambda: time.monotonic() + elapsed)
    with patch.object(client, "time", clock), patch.object(client.random, "random", return_value=0.01):
        try:
            if operation.endswith("fork"):
                source = api.get("sbx_source")
                box = source.fork(timeout=timeout) if cpu else source.fork()
            elif operation == "snapshot":
                box = api.get("sbx_source").snapshot("before")
            elif cpu:
                params = CreateSandboxFromSnapshotParams(snapshot="base") if operation == "cpu-restore" else None
                box = api.create(params, timeout=timeout)
            else:
                box = api.create(from_snapshot="base") if operation == "restore" else api.create()
            return dict(id=box.id)
        except GaaraError as error:
            return dict(error=error.code, delay=error.retry_after)


class Busy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, args=(0.01,), daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def exercise(self, operation, scenario, expected, attempts):
        server = self.server
        server.posts, server.times, server.scenario = [], [], scenario
        url = f"http://127.0.0.1:{server.server_port}"
        node = os.getenv("GAARA_TEST_NODE")
        start = time.monotonic()
        with patch.dict(os.environ, GAARA_URL=url, GAARA_API_KEY=KEY):
            if node:
                result = subprocess.run([node, ROOT / "tests/busy-fixture.mjs", operation, scenario],
                                        capture_output=True, text=True, check=True, timeout=5)
                self.assertEqual(result.stderr, "")
                actual = json.loads(result.stdout)
            else:
                actual = python_case(operation, scenario)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(actual, expected)
        self.assertEqual(len(server.posts), attempts)
        self.assertEqual(len(set(server.posts)), 1)
        path, payload, key = server.posts[0]
        self.assertTrue(key)
        self.assertNotIn("signal", json.loads(payload))
        self.assertNotIn("timeout", json.loads(payload))
        if operation.endswith("restore"):
            self.assertEqual(json.loads(payload)["from_snapshot"], SNAPSHOT["id"])
        if operation.endswith("fork"):
            self.assertEqual(path, "/v1/sandboxes/sbx_source/fork")
        if scenario != "budget":
            for a, b in zip(server.times, server.times[1:]):
                self.assertGreaterEqual(b - a, 0.05)

    def test_two_refusals_then_success(self):
        for op in OPS:
            with self.subTest(op=op):
                self.exercise(op, "twice", dict(id="sbx_copy"), 3)

    def test_budget(self):
        for op in OPS:
            with self.subTest(op=op):
                self.exercise(op, "budget", dict(error="server_busy", delay=20), 3)

    def test_large_delay(self):
        for op in OPS:
            with self.subTest(op=op):
                self.exercise(op, "long", dict(error="server_busy", delay=60), 1)

    def test_short_caller_timeout(self):
        for op in OPS[3:]:
            with self.subTest(op=op):
                self.exercise(op, "short", dict(error="server_busy", delay=10), 1)
                if os.getenv("GAARA_TEST_NODE"):
                    self.exercise(op, "config", dict(error="server_busy", delay=10), 1)

    def test_no_replay(self):
        for op, scenario, delay in (("create", "absent", 1), ("create", "invalid", None),
                                    ("create", "wrong-status", 0.05), ("snapshot", "twice", 0.05)):
            with self.subTest(op=op, scenario=scenario):
                self.exercise(op, scenario, dict(error="server_busy", delay=delay), 1)
        self.exercise("create", "cut", dict(error="server_unreachable", delay=None), 2)
        self.exercise("create", "other", dict(error="capacity", delay=0.05), 1)

    @unittest.skipUnless(os.getenv("GAARA_TEST_NODE"), "AbortSignal is JavaScript only")
    def test_abort(self):
        for op in OPS:
            with self.subTest(op=op):
                self.exercise(op, "abort", dict(error="aborted", delay=None), 1)


if __name__ == "__main__":
    unittest.main()
