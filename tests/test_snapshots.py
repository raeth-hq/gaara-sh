"""Run the same snapshot cases against either package, using a loopback account."""
import json
import os
import re
import subprocess
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh.client import Gaara, GaaraError, Sandbox, Snapshot

NODE = os.environ.get("GAARA_TEST_NODE")
KEY = "test-" + uuid.uuid4().hex
BOX = dict(id="sbx_source", name="abcdefghijklmnopqrstuvwxyz1234567890", state="paused")
SAVED = dict(id="snap_saved", name="before", source_id=BOX["id"], source_name=BOX["name"],
             created_at="2026-12-28T10:10:10Z", size="default", disk_gb=50, bytes_used=12123)
OLD = dict(SAVED, id="snap_old", name="old", created_at="2026-12-27T10:10:10Z")
OPS = ("snapshot", "create", "fork")
ARGS = dict(snapshot=dict(name="saved"), create=dict(fromSnapshot="before", name="copy"), fork=dict(name="copy"))


def snake(name):
    return re.sub("[A-Z]", lambda m: "_" + m[0].lower(), name)


def normalize(value):
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, dict):
        return {snake(k): normalize(v) for k, v in value.items()}
    return value


def source_fields(op, wrong):
    if op == "create":
        return {"from_snapshot_id": "snap_other" if wrong else "snap_saved"}
    return {"forked_from": "sbx_other" if wrong else "sbx_source"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        content = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def handle_call(self):
        s = self.server
        assert self.headers.get("Authorization") == "Bearer " + KEY
        path = unquote(self.path)
        if path == "/v1/sandboxes/sbx_source" and self.command == "GET":
            return self.reply(BOX)
        if path == "/api/config":
            assert self.command == "GET"
            s.configs += 1
            if s.fault == "unreadable":
                return self.reply(dict(code="server_error"), 503)
            return self.reply(dict(features=s.features))
        s.calls.append((self.command, path))
        if path == "/v1/snapshots":
            assert self.command == "GET"
            return self.reply(dict(snapshots=[s.saved, OLD], max_snapshots=10, used_bytes=24246, max_bytes=50000000000))
        if path.startswith("/v1/snapshots/"):
            if s.fault == "pending" and len(s.calls) == 1:
                return self.reply(dict(code="snapshot_not_ready", retry_after_ms=100), 409)
            ref = path.split("/")[-1]
            if ref not in ("snap_saved", "before", "snap_new"):
                return self.reply(dict(code="not_found"), 404)
            if self.command == "DELETE":
                return self.reply(dict(ok=True))
            assert self.command == "GET"
            return self.reply(s.saved)
        if self.command == "DELETE":
            s.deleted.append(path)
            if s.fault == "cleanup_failed":
                return self.reply(dict(code="server_busy"), 503)
            return self.reply(dict(ok=True))
        if self.command == "GET":
            assert path == "/v1/sandboxes/sbx_new"
            ready = dict(s.latest, state="running", expires_at=None)
            if s.fault == "ready_missing":
                del ready["internet"]
            if s.fault == "ready_source":
                ready.update(forked_from="sbx_other", internet=True)
            if s.fault == "ready_id":
                ready.update(id="sbx_other", internet=True)
            return self.reply(ready)
        assert self.command == "POST"
        op = {"/v1/sandboxes": "create", "/v1/sandboxes/sbx_source/fork": "fork",
              "/v1/sandboxes/sbx_source/snapshots": "snapshot"}[path]
        key = self.headers["Idempotency-Key"]
        assert key and KEY not in key
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.posts.append((op, key, body))
        if s.fault == "refused":
            return self.reply(dict(code="timeout", error="Choose another region."), 409)
        if s.fault == "limit":
            return self.reply(dict(code="snapshot_limit", limit="max_snapshots", max=10,
                                   error="Delete a snapshot first."), 429)
        if s.fault in ("snapshot_no_space", "server_busy", "not_supported", "invalid_state"):
            return self.reply(dict(code=s.fault, retryable=True), 503 if s.fault in ("snapshot_no_space", "server_busy") else 409)
        if s.fault == "not_ready" and len(s.posts) == 1:
            return self.reply(dict(code="snapshot_not_ready", retry_after_ms=50), 409)
        if s.fault == "backoff":
            return self.reply(dict(code="snapshot_not_ready", retry_after=15), 409)
        if key not in s.made:
            if op == "snapshot":
                if any(obj["name"] == body["name"] for obj in s.made.values()):
                    return self.reply(dict(code="name_in_use"), 409)
                result = dict(s.saved, id="snap_new", name=body["name"])
            else:
                result = dict(id="sbx_new", state="running", name=body.get("name", "auto"))
                if s.fault != "no_source":
                    wrong = s.fault == "wrong_source" or (s.fault == "cleanup_failed" and op == "create")
                    result.update(source_fields(op, wrong))
                if s.fault == "null_source":
                    result.update(dict.fromkeys(source_fields(op, False)))
                for field in ("mode", "idle_minutes", "idle_timeout", "internet", "labels"):
                    if field in body and field != s.fault:
                        result[field] = body[field]
                if s.fault == "inherit":
                    result["internet"] = True
                if s.fault in ("opposite", "cleanup_failed", "original", "wrong_source", "no_source", "null_source"):
                    result["internet"] = not body.get("internet")
                if s.fault == "numeric":
                    result["internet"] = int(body["internet"])
                if s.fault.startswith("ready_"):
                    result["state"] = "starting"
                if "timeout" in body and s.fault != "timeout":
                    result["expires_at"] = "2026-12-28T12:01:01Z"
                if "env" in body:
                    result["env_names"] = ["INHERITED"] + ([] if s.fault == "env" else list(body["env"]))
                if s.fault == "starting":
                    result.update(state="starting", expires_at=None)
                if s.fault == "original":
                    result["id"] = BOX["id"]
            s.made[key] = result
            s.latest = result
        if s.fault == "lost_all" or (s.fault == "lost" and len(s.posts) == 1):
            return
        return self.reply(s.made[key], 201)

    do_GET = do_POST = do_DELETE = handle_call


class Copies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        url = "http://127.0.0.1:" + str(cls.server.server_port)
        if NODE:
            cls.child = subprocess.Popen([NODE, str(ROOT / "tests/snapshots-fixture.mjs")],
                                         env={"GAARA_URL": url, "GAARA_API_KEY": KEY, "PATH": os.environ["PATH"]},
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        else:
            cls.client = Gaara(url=url, api_key=KEY)
            cls.box = cls.client.get(BOX["id"])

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
        self.reset()

    def reset(self, fault=""):
        s = self.server
        s.features = ["snapshot", "fork", "lifetime", "modes"]
        s.saved = SAVED.copy()
        s.fault, s.configs = fault, 0
        s.calls, s.posts, s.deleted, s.made = [], [], [], {}

    def invoke(self, op, args, twice=False):
        if NODE:
            self.child.stdin.write(json.dumps(dict(op=op, args=args, twice=twice)) + "\n")
            self.child.stdin.flush()
            return normalize(json.loads(self.child.stdout.readline()))
        if twice:
            with ThreadPoolExecutor(2) as pool:
                return list(pool.map(lambda _: self.invoke(op, args), range(2)))
        try:
            if op == "snapshot":
                result = self.saved = self.box.snapshot(**args)
            elif op == "remove":
                result = self.saved.delete()
            elif op in ("create", "fork"):
                call = self.client.create if op == "create" else self.box.fork
                result = call(**normalize(args))
                self.assertIsInstance(result, Sandbox)
                result = result.info
            else:
                call = getattr(self.client.snapshots, op)
                result = call(*args.values())
            if op in ("snapshot", "get", "list"):
                def fields(row):
                    self.assertIsInstance(row, Snapshot)
                    metadata = {k: getattr(row, k) for k in SAVED}
                    if row.internet is not None:
                        metadata["internet"] = row.internet
                    return metadata
                result = [fields(row) for row in result] if isinstance(result, list) else fields(result)
            return dict(result=result)
        except GaaraError as error:
            return dict(error=error.code, message=str(error), limit=error.limit, max=error.max, sandbox_id=error.sandbox_id)

    def call(self, op, error=None, **args):
        response = self.invoke(op, args)
        self.assertEqual(response.get("error"), error, response)
        return response if error else response["result"]

    def test_metadata_and_usage(self):
        self.assertEqual(self.call("list"), [SAVED, OLD])
        for ref in ("snap_saved", "before"):
            self.assertEqual(self.call("get", reference=ref), SAVED)
        self.assertEqual(self.call("usage"), dict(count=2, max_snapshots=10, used_bytes=24246, max_bytes=50000000000))
        self.assertEqual(self.server.configs, 4)

    def test_snapshot_internet(self):
        for extra in ({}, {"internet": True}, {"internet": False}, {"internet": 1},
                      {"internet": 0}, {"internet": "false"}, {"internet": None}):
            with self.subTest(extra=extra):
                self.reset()
                self.server.saved.update(extra)
                value = extra.get("internet")
                for row in (self.call("snapshot"), self.call("list")[0], self.call("get", reference="before")):
                    if isinstance(value, bool):
                        self.assertIs(row["internet"], value)
                    else:
                        self.assertNotIn("internet", row)

    def test_auto_name_and_deletion(self):
        row = self.call("snapshot")
        self.assertRegex(row["name"], "^" + BOX["name"][:28] + r"-\d{4}-\d{6}$")
        self.assertEqual(len(row["name"]), 40)
        self.assertIsNone(self.call("remove"))
        self.assertEqual(self.server.calls[-1], ("DELETE", "/v1/snapshots/snap_new"))
        for ref in ("before", "snap_saved", "snap_saved"):
            self.assertIsNone(self.call("delete", reference=ref))
        self.assertEqual(self.server.calls[-1], ("DELETE", "/v1/snapshots/snap_saved"))

    def test_forbidden_account(self):
        for ref in ("snap_other", "other"):
            self.call("get", "not_found", reference=ref)
            self.call("delete", "not_found", reference=ref)
            self.call("create", "not_found", fromSnapshot=ref)
        self.assertFalse(self.server.posts)

    def test_two_calls_same_name(self):
        replies = self.invoke("snapshot", {"name": "race"}, twice=True)
        self.assertCountEqual([r.get("error") for r in replies], [None, "name_in_use"])
        self.assertEqual(len(self.server.made), 1)
        self.assertEqual(len({row[1] for row in self.server.posts}), 2)

    def test_pending_snapshot_lookup(self):
        for op in ("get", "delete"):
            self.reset("pending")
            self.call(op, reference="before")
            self.assertEqual(self.server.calls, [(op.upper(), "/v1/snapshots/before")]*2)

    def test_trimmed_name(self):
        self.assertEqual(self.call("snapshot", name="  one - two.1  ")["name"], "one - two.1")

    def test_limit(self):
        self.reset("limit")
        error = self.call("snapshot", "snapshot_limit")
        self.assertEqual((error["limit"], error["max"], error["message"]), ("max_snapshots", 10, "Delete a snapshot first."))
        self.assertEqual(len(self.server.posts), 1)

    def test_known_refusals(self):
        for code in ("snapshot_no_space", "invalid_state", "server_busy", "not_supported"):
            self.reset(code)
            self.call("snapshot", code)
            self.assertEqual(len(self.server.posts), 1)

    def test_feature_required(self):
        for fault in ("missing", "unreadable"):
            for op in (*OPS, "get", "list", "usage", "delete"):
                self.reset(fault)
                self.server.features.remove("fork" if op == "fork" else "snapshot")
                self.call(op, "not_supported", **ARGS.get(op, {"reference": "before"} if op in ("get", "delete") else {}))
                self.assertFalse(self.server.calls)
                self.assertEqual(self.server.configs, 1)

    def test_invalid_before_network(self):
        for value in (None, 0, 1, "false", [], {}):
            self.call("fork", "invalid_request", internet=value)
        for op, opts in (("snapshot", {"name": "x"*41}), ("create", {"fromSnapshot": ""}),
                         ("get", {"reference": ".."}), ("delete", {"reference": "a/b"}),
                         ("fork", {"timeout": 29}), ("fork", {"idleTimeout": 59}),
                         ("fork", {"timeout": 86401}), ("fork", {"idleTimeout": True})):
            self.call(op, "invalid_request", **opts)
        self.assertFalse(self.server.calls or self.server.configs)

    def test_one_result_after_lost_reply(self):
        for op in OPS:
            self.reset("lost")
            self.call(op, **ARGS[op], **({"internet": False} if op == "fork" else {}))
            self.assertEqual(len(self.server.posts), 2)
            self.assertEqual(self.server.posts[0], self.server.posts[1])
            if op == "fork":
                self.assertIs(self.server.posts[0][2]["internet"], False)
            self.assertEqual(len(self.server.made), 1)

    def test_uncertain_result(self):
        for op in OPS:
            self.reset("lost_all")
            options = {} if op == "snapshot" else dict(timeout=60)
            error = self.call(op, "server_unreachable", **ARGS[op], **options)
            self.assertIn("may exist", error["message"])
            self.assertIn("client.snapshots.list()" if op == "snapshot" else "client.list()", error["message"])
            self.assertEqual(len(self.server.made), 1)
            self.assertEqual(len(self.server.posts), 3)
            self.assertFalse(self.server.deleted)

    def test_not_ready(self):
        for op in OPS:
            self.reset("not_ready")
            self.call(op, **ARGS[op])
            self.assertEqual(len(self.server.posts), 2)
            self.assertEqual(self.server.posts[0], self.server.posts[1])
        self.reset("backoff")
        self.call("snapshot", "snapshot_not_ready")
        self.assertEqual(len(self.server.posts), 1)

    def test_copy_options(self):
        result = self.call("create", fromSnapshot="before", name="copy", size="default", timeout=30, idleTimeout=60,
                           internet=False, mode="standby", idleMinutes=7)
        self.assertEqual(result["id"], "sbx_new")
        self.assertEqual(self.server.posts[-1][2], dict(from_snapshot="snap_saved", name="copy", size="default",
                         timeout=30, idle_timeout=60, internet=False, mode="standby", idle_minutes=7, auto_stop="default"))
        self.assertEqual(self.server.configs, 1)
        self.call("fork", name="copy2", timeout=86400, idleTimeout=86400)
        self.assertEqual(self.server.posts[-1][2], dict(name="copy2", timeout=86400, idle_timeout=86400, auto_stop="default"))
        self.call("fork")
        self.assertEqual(self.server.posts[-1][2], dict(auto_stop="default"))
        self.call("create", fromSnapshot="before", name="copy3", mode="instant")  # It is gone and means standby now.
        self.assertEqual(self.server.posts[-1][2], dict(from_snapshot="snap_saved", name="copy3", mode="standby", idle_minutes=5,
                         auto_stop="default"))

    def test_explicit_refusal(self):
        self.reset("refused")
        self.call("create", "timeout", **ARGS["create"])
        self.assertEqual(len(self.server.posts), 1)

    def test_fork_internet(self):
        for value in (True, False):
            result = self.call("fork", internet=value, name="copy", timeout=90)
            self.assertIs(result["internet"], value)
            self.assertEqual(self.server.posts[-1][2], dict(name="copy", timeout=90, internet=value, auto_stop="default"))
            self.assertIs(self.server.posts[-1][2]["internet"], value)
        self.reset("inherit")
        self.assertIs(self.call("fork")["internet"], True)
        self.assertEqual(self.server.posts[-1][2], dict(auto_stop="default"))
        self.assertFalse(self.server.deleted)

    def test_fork_requires_exact_internet_confirmation(self):
        for value in (True, False):
            for fault in ("internet", "opposite", "numeric"):
                self.reset(fault)
                error = self.call("fork", "server_error", internet=value)
                self.assertEqual(error["sandbox_id"], "sbx_new")
                self.assertIn("internet", error["message"])
                self.assertIn("deleted", error["message"])
                self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])
        self.reset("internet")
        self.call("create", fromSnapshot="before", internet=False)
        self.assertFalse(self.server.deleted)

    def test_fork_rechecks_internet_after_start(self):
        self.reset("ready_ok")
        result = self.call("fork", internet=False)
        self.assertEqual(result["state"], "running")
        self.assertIs(result["internet"], False)
        self.assertFalse(self.server.deleted)
        self.reset("ready_missing")
        error = self.call("fork", "server_error", internet=False)
        self.assertIn("internet", error["message"])
        self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])

    def test_fork_keeps_unverified_target(self):
        for fault in ("original", "wrong_source", "no_source", "null_source", "ready_source", "ready_id"):
            self.reset(fault)
            error = self.call("fork", "server_error", internet=False)
            expected = BOX["id"] if fault == "original" else "sbx_new"
            self.assertEqual(error["sandbox_id"], expected)
            self.assertIn(expected, error["message"])
            self.assertIn("may cost money", error["message"])
            self.assertFalse(self.server.deleted)

    def test_restore_environment(self):
        options = dict(ARGS["create"], env={"added": "value"})
        self.call("create", "not_supported", **options)
        self.assertFalse(self.server.calls)
        self.server.features.append("env")
        result = self.call("create", **options)
        self.assertEqual(result["env_names"], ["INHERITED", "added"])
        self.assertNotIn("env", result)
        self.reset("env")
        self.server.features.append("env")
        self.call("create", "server_error", **options)
        self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])

    def test_restore_labels(self):
        options = dict(ARGS["create"], labels={"team": "a"})
        self.call("create", "not_supported", **options)
        self.assertFalse(self.server.calls)
        self.server.features.append("labels")
        self.assertEqual(self.call("create", **options)["labels"], options["labels"])
        self.reset("labels")
        self.server.features.append("labels")
        self.call("create", "server_error", **options)
        self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])

    def test_missing_lifetime(self):
        for op in ("create", "fork"):
            self.reset()
            self.server.features.remove("lifetime")
            self.call(op, "not_supported", **ARGS[op], timeout=60)
            self.assertFalse(self.server.calls)

    def test_unconfirmed_source_keeps_new_sandbox(self):
        for op in ("create", "fork"):
            for fault in ("no_source", "null_source"):
                self.reset(fault)
                error = self.call(op, "server_error", **ARGS[op])
                self.assertEqual(error["sandbox_id"], "sbx_new")
                self.assertIn("sbx_new", error["message"])
                self.assertIn("confirm the copy", error["message"])
                self.assertIn("may cost money", error["message"])
                self.assertFalse(self.server.deleted)
                self.assertEqual(len(self.server.posts), 1)

    def test_mismatch_cleanup(self):
        for op in ("create", "fork"):
            for fault in ("timeout", "idle_timeout", "starting"):
                self.reset(fault)
                error = self.call(op, "server_error", **ARGS[op], timeout=30, idleTimeout=60)
                self.assertEqual(error["sandbox_id"], "sbx_new")
                self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])
                self.assertEqual(len(self.server.posts), 1)
                self.assertIn("deleted", error["message"])
        self.reset("wrong_source")
        self.call("create", "server_error", **ARGS["create"])
        self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])

    def test_unconfirmed_cleanup(self):
        for op in ("create", "fork"):
            self.reset("cleanup_failed")
            error = self.call(op, "server_error", **ARGS[op], **({"internet": False} if op == "fork" else {}))
            self.assertEqual(error["sandbox_id"], "sbx_new")
            if op == "fork":
                self.assertIn("sbx_new", error["message"])
            self.assertIn("may cost money", error["message"])
            self.assertIn("client.list()", error["message"])
            self.assertEqual(self.server.deleted, ["/v1/sandboxes/sbx_new"])

    def test_never_delete_original(self):
        for op in ("create", "fork"):
            self.reset("original")
            self.call(op, "server_error", **ARGS[op], timeout=60)
            self.assertFalse(self.server.deleted)


if __name__ == "__main__":
    unittest.main()
