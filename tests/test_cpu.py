"""Tests of gaara_sh.cpu. Only SmallDiskTests opens a socket, to its own stand-in on this machine."""
import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from gaara_sh.cpu import (
    Client as Example,
    Config as Settings,
    GaaraNotFoundError as Missing,
    GaaraSandboxError as Failure,
)

sdk = sys.modules[Example.__module__]


class Transport:
    def __init__(self):
        self.features = ["commands", "modes"]
        self.sizes = [
            dict(size="default", vcpu=4, memory_mb=8192),
            dict(size="small", vcpu=2, memory_mb=4096),
        ]
        self.default = "small"  # What the account gets without a size.
        self.calls = []
        self.configs = []
        self.boxes = {}
        self.files = {}
        self.snapshots = {}
        self.copy_internet = False
        self.output = (b"Hello\n", b"", 0, "exited")
        self.on_create = lambda row: row
        self.command = None

    def request(self, method, path, body=None, **options):
        self.calls.append((method, path, body))
        if options.get("config"):
            self.configs.append(options["config"])
            return dict(features=self.features, sizes=self.sizes, size=self.default)
        if options.get("snapshots"):
            if not path:
                return dict(snapshots=list(self.snapshots.values()))
            for item in self.snapshots.values():
                if unquote(path[1:]) in (item["name"], item["id"]):
                    if method == "DELETE":
                        del self.snapshots[item["id"]]
                        return dict(ok=True)
                    return item.copy()
            raise sdk.GaaraError("not_found", "Missing snapshot")
        if not path and method == "POST":
            identifier = f"sbx_{len(self.boxes) + 1}"
            row = dict(dict(size=self.default), **body, id=identifier, state="running")
            if "from_snapshot" in row:
                row.update(from_snapshot_id=body["from_snapshot"], internet=self.copy_internet)
            if "timeout" in row:
                row["expires_at"] = "2030-04-05T10:05:10Z"
            row = self.on_create(row)
            if "env" in row:
                row["env_names"] = list(row.pop("env"))
            self.boxes[identifier] = row
            return row.copy()
        if not path and method == "GET":
            return dict(sandboxes=[row.copy() for row in self.boxes.values()])
        _, identifier, rest = (path + "/").split("/", 2)
        if identifier not in self.boxes:
            raise sdk.GaaraError("not_found", "Missing sandbox")
        row = self.boxes[identifier]
        rest = rest[:-1]
        if rest == "snapshots" and method == "POST":
            ref = "snap_" + str(len(self.snapshots))
            self.snapshots[ref] = dict(id=ref, source_id=identifier, source_name=row.get("name") or identifier,
                                       name=body["name"], size=row["size"], disk_gb=50 if row["size"] == "default" else 40,
                                       bytes_used=1, created_at="2026-12-28T12:00:00Z")
            return self.snapshots[ref].copy()
        if rest == "fork" and method == "POST":
            ref = "copy_" + str(len(self.boxes))
            data = dict(body, id=ref, forked_from=identifier, size=row["size"], mode=row["mode"],
                        idle_minutes=row.get("idle_minutes"), state="running", internet=self.copy_internet)
            if "timeout" in body:
                data["expires_at"] = row["expires_at"]
            self.boxes[ref] = data
            return data.copy()
        if rest == "labels" and method == "PUT":
            row.update(labels=body["labels"])
        elif rest in ("freeze", "wake"):
            row["state"] = "frozen" if rest == "freeze" else "running"
        elif not rest and method == "DELETE":
            del self.boxes[identifier]
            return dict(ok=True)
        elif not rest and method == "PATCH":
            if body.get("mode") == "always-on":
                row.pop("idle_minutes", None)
            row.update(body)
        elif rest == "commands" and method == "POST":
            self.command = body
            return dict(command_id=body["command_id"], state="running", user="gaara")
        elif rest.startswith("commands/") and method == "GET":
            out, err, code, reason = self.output
            return dict(state="finished", user="gaara", exit_code=code, end_reason=reason,
                        stdout=base64.b64encode(out).decode(), stderr=base64.b64encode(err).decode(),
                        next_stdout=len(out), next_stderr=len(err))
        elif rest == "exec" and method == "POST":
            argv = body["command"]
            assert argv[:3] == ["python3", "-ISB", "-c"]
            if argv[4] == "send":
                assert argv[5:] == [self.command["command_id"], "open"]
                return dict(exit_code=0, stdout="0", stderr="")
            args = json.loads(argv[5])
            if argv[4] in ("prepare", "put", "clean"):
                if argv[4] == "put":
                    assert args["force"]
                    chunks = [v for (box_id, key), v in self.files.items()
                              if box_id == identifier and key.startswith(args["stage"] + "/")]
                    blob = b"".join(chunks)
                    assert hashlib.sha256(blob).hexdigest() == args["digest"]
                    self.files[identifier, args["path"].removeprefix("/workspace/")] = blob
                return dict(exit_code=0, stdout='{"result":true}', stderr="")
            assert argv[4] == "read"
            data = self.files.get((identifier, args["path"].removeprefix("/workspace/")))
            if data is None:
                return dict(exit_code=0, stdout='{"error":"missing"}', stderr="")
            chunk = data[args["offset"]:args["offset"] + 512 * 1024]
            result = dict(size=len(data), version="1", digest=hashlib.sha256(data).hexdigest(),
                          data=base64.b64encode(chunk).decode())
            return dict(exit_code=0, stdout=json.dumps(dict(result=result)), stderr="")
        elif rest == "env" and method == "PUT":
            row["env_names"] = sorted(set(row.get("env_names", [])).difference(body["unset"]).union(body["set"]))
            return dict(names=row["env_names"])
        elif rest.startswith("files/raw?path="):
            key = (identifier, unquote(rest.split("=", 1)[1]))
            if method == "PUT":
                self.files[key] = body
                return dict(written=True, bytes=len(body))
            if key not in self.files:
                raise sdk.GaaraError("file_not_found", "Missing file")
            return self.files[key]
        elif rest or method != "GET":
            raise AssertionError((method, path))
        return row.copy()


class Examples(unittest.TestCase):
    def setUp(self):
        self.api = Transport()
        for p in (patch.dict(os.environ, GAARA_API_KEY="fake-test-key", GAARA_URL="http://127.0.0.1:1"),
                  patch.object(sdk.Gaara, "_request", self.api.request)):
            p.start()
            self.addCleanup(p.stop)
        self.client = sdk.Client()

    def test_alias_imports(self):
        client = Example(Settings())
        sandbox = client.v0.create()
        self.assertEqual(sandbox.state, "started")
        self.assertTrue(issubclass(Failure, sdk.GaaraError))
        with self.assertRaises(Missing) as caught:
            client.get("missing")
        self.assertIsInstance(caught.exception, Failure)

    def test_foreign_key_only(self):
        with patch.dict(os.environ, {"OTHER_API_KEY": "not-a-credential"}, clear=True):
            with self.assertRaisesRegex(sdk.GaaraAuthenticationError, "GAARA_API_KEY"):
                sdk.Client()

    def test_create(self):
        sandbox = self.client.create()
        self.assertEqual((sandbox.cpu, sandbox.memory, sandbox.disk), (2, 4, 25))
        self.assertEqual(self.api.boxes[sandbox.id]["mode"], "standby")
        self.assertEqual(self.api.boxes[sandbox.id]["idle_minutes"], 15)

    def test_v0_create(self):
        self.assertEqual(self.client.v0.create().state, "started")

    def test_context_config(self):
        config = sdk.Config(api_key="an-opaque-value")
        self.assertNotIn(config.api_key, repr(config))
        with sdk.Client(config) as client:
            self.assertEqual(client.create().language, "python")

    def test_regions(self):
        import warnings
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            client = Example(Settings(target="us"))
            client.create()
            client.v0.create(sdk.CreateSandboxFromSnapshotParams(target="us"))
            Example(Settings(target=None)).create(sdk.CreateSandboxBaseParams(target=None))
        self.assertEqual([item.filename for item in caught], [__file__] * 2)
        self.assertEqual([str(item.message) for item in caught], [
            "target has no effect. Sandboxes run in Gaara's own location."] * 2)
        self.assertTrue(all("target" not in row for row in self.api.boxes.values()))

    def test_get_by_name_and_id(self):
        sandbox = self.client.create(sdk.CreateSandboxFromSnapshotParams(name="my-sandbox"))
        self.assertEqual(self.client.v0.get("my-sandbox").id, sandbox.id)
        self.assertEqual(self.client.get(sandbox.id).name, "my-sandbox")

    def test_list(self):
        box = self.client.create()
        self.assertEqual([s.id for s in self.client.v0.list()], [box.id])

    def test_refresh_data(self):
        box = self.client.create()
        self.api.boxes[box.id]["state"] = "frozen"
        box.refresh_data()
        self.assertEqual(box.state, "stopped")

    def test_pause_resume(self):
        box = self.client.create()
        box.pause()
        self.assertEqual(box.state, "stopped")
        box.start()
        self.assertEqual(box.state, "started")

    def test_stop_start(self):
        box = self.client.create()
        self.client.stop(box)
        box.wait_for_sandbox_stop()
        self.client.start(box)
        box.wait_for_sandbox_start()
        self.assertEqual([path for _, path, _ in self.api.calls if path.endswith(("/freeze", "/wake"))],
                         ["/sbx_1/freeze", "/sbx_1/wake"])

    def test_delete(self):
        box = self.client.create()
        box.delete()
        self.assertFalse(self.api.boxes)

    def test_delete_wait(self):
        self.client.delete(self.client.create(), timeout=60, wait=True)
        self.assertFalse(self.api.boxes)

    def test_auto_stop(self):
        params = sdk.CreateSandboxFromSnapshotParams(auto_stop_interval=0)
        sandbox = self.client.v0.create(params)
        self.assertEqual(self.api.boxes[sandbox.id]["mode"], "always-on")
        self.assertNotIn("idle_minutes", self.api.boxes[sandbox.id])
        sandbox.set_autostop_interval(60)
        self.assertEqual(sandbox.auto_stop_interval, 60)

    def test_auto_stop_invalid(self):
        for value in (-1, 0.5, False, 1441):
            with self.subTest(value=value), self.assertRaises(sdk.GaaraSandboxError):
                self.client.create(sdk.CreateSandboxBaseParams(auto_stop_interval=value))
        self.assertFalse(self.api.boxes)

    def test_refuse_without_modes(self):
        self.api.features.remove("modes")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "pause mode"):
            self.client.create()
        self.assertFalse(self.api.boxes)

    def test_wrong_mode_recovers_id(self):
        self.api.on_create = lambda row: dict(row, mode="instant")
        with self.assertRaises(sdk.GaaraSandboxError) as caught:
            self.client.create()
        self.assertEqual(caught.exception.sandbox_id, "sbx_1")

    def test_resources(self):
        for args, size in [((2, 4, 8), "small"), ((3, 1, 1), "default"),
                           ((1, 5, 1), "default"), ((1, 1, 41), "default")]:
            params = sdk.CreateSandboxFromImageParams(resources=sdk.Resources(*args))
            self.assertEqual(self.api.boxes[self.client.create(params).id]["size"], size)

    def test_over_capacity(self):
        for args in [(5, 1, 1), (1, 9, 1), (1, 1, 51), (True, 1, 1), (1, -1, 1)]:
            with self.assertRaises(sdk.GaaraSandboxError):
                self.client.create(sdk.CreateSandboxBaseParams(resources=sdk.Resources(*args)))
        self.assertFalse(self.api.boxes)

    def test_offered_sizes_only(self):
        self.api.sizes, self.api.default = [dict(size="new", vcpu=8, memory_mb=16384)], "new"
        with self.assertRaises(sdk.GaaraSandboxError):
            self.client.create(sdk.CreateSandboxBaseParams(resources=sdk.Resources(disk=1)))
        self.api.sizes[0]["disk_gb"] = 100
        self.assertEqual(self.client.create().disk, 100)

    def test_limits_refused_without_lifetime(self):
        for key, value in [("ttl_minutes", 5), ("ephemeral", True), ("auto_delete_interval", 0)]:
            with self.subTest(key=key), self.assertRaisesRegex(sdk.GaaraSandboxError, key):
                self.client.create(sdk.CreateSandboxBaseParams(**{key: value}))
        self.assertFalse(any(method == "POST" for method, _, _ in self.api.calls))

    def test_snapshot(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "snapshot"):
            self.client.v0.create(sdk.CreateSandboxFromSnapshotParams(snapshot="my-snapshot"))
        self.assertFalse(self.api.boxes)

    def test_image(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "image"):
            self.client.v0.create(sdk.CreateSandboxFromImageParams(image="ubuntu:22.04"))
        self.assertFalse(self.api.boxes)

    def test_exec(self):
        response = self.client.create().process.exec("echo Hello")
        self.assertEqual((response.exit_code, response.result, response.artifacts.stdout),
                         (0, "Hello\n", "Hello\n"))

    def test_cwd_env_and_command(self):
        self.api.features.append("command_env")
        box = self.client.create()
        response = box.process.exec("ls", cwd="a;echo", env={"A": "$(echo)", "B": "kept"}, timeout=45)
        self.assertEqual(response.exit_code, 0)
        self.assertEqual(self.api.command["timeout"], 45)
        self.assertIn("./a;echo", self.api.command["command"])
        self.assertNotIn("A=$(echo)", self.api.command["command"])
        self.assertEqual(self.api.command["env"], {"A": "$(echo)", "B": "kept"})
        self.assertEqual(self.api.command["command"][-1], "ls")

    def test_timeout(self):
        self.api.output = (b"", b"", 1, "time_limit")
        with self.assertRaises(sdk.GaaraProcessExecutionTimeoutError):
            self.client.create().process.exec("sleep 10", timeout=5)

    def test_nonzero(self):
        self.api.output = (b"out", b"err", 7, "exited")
        resp = self.client.create().process.exec("exit 7")
        self.assertEqual((resp.exit_code, resp.result, resp.stderr), (7, "out", "err"))

    def test_languages(self):
        for lang, binary in [("python", "python3"), ("typescript", "node"), ("javascript", "node")]:
            sandbox = self.client.v0.create(sdk.CreateSandboxFromSnapshotParams(language=lang))
            sandbox.process.code_run("print(42)" if lang == "python" else "console.log(42)")
            self.assertEqual(self.api.command["command"][0], binary)

    def test_upload_download(self):
        fs = self.client.create().fs
        fs.upload_file(b"hello\x00", "test")
        self.assertEqual(fs.download_file("/workspace/test"), b"hello\x00")

    def test_local_paths(self):
        fs = self.client.create().fs
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "local")
            path.write_bytes(b"content")
            fs.upload_file(local_path=str(path), remote_path="remote")
            self.assertIsNone(fs.download_file("remote", str(path)))
            self.assertEqual(path.read_bytes(), b"content")

    def test_batch_files(self):
        fs = self.client.create().fs
        fs.upload_files([sdk.FileUpload(b"x", "one")])
        out = fs.download_files([sdk.FileDownloadRequest("one"), sdk.FileDownloadRequest("other")])
        self.assertEqual(out[0].result, b"x")
        self.assertTrue(out[1].error)

    def test_denied_endpoint(self):
        with patch.dict(os.environ, GAARA_URL="https://other.invalid"):
            with self.assertRaisesRegex(sdk.GaaraValidationError, "GAARA_URL"):
                sdk.Client()
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "api_url"):
            sdk.Client(sdk.Config(api_url="https://other.invalid"))
        self.assertFalse(self.api.calls)

    def test_missing_key(self):
        with patch.dict(os.environ, GAARA_API_KEY=""):
            with self.assertRaises(sdk.GaaraAuthenticationError):
                sdk.Client()

    def test_get_missing(self):
        with self.assertRaises(sdk.GaaraNotFoundError) as caught:
            self.client.get("absent")
        self.assertEqual(caught.exception.status_code, 404)
        self.assertEqual(caught.exception.code, "not_found")

    def test_mode_refusal_keeps_sentence(self):
        message = "This server does not support this duration."
        def reject(_row):
            raise sdk.GaaraError("invalid_request", message)
        self.api.on_create = reject
        with self.assertRaises(sdk.GaaraBadRequestError) as caught:
            self.client.create()
        self.assertEqual(str(caught.exception), message)

    def test_size_mismatch(self):
        self.api.on_create = lambda row: dict(row, vcpu=1)
        with self.assertRaises(sdk.GaaraSandboxError) as caught:
            self.client.create()
        self.assertEqual(caught.exception.sandbox_id, "sbx_1")
        self.assertFalse(self.api.boxes)
        self.assertEqual(self.api.calls[-1][:2], ("DELETE", "/sbx_1"))

    def made(self, resources=None, **answer):
        """What was ordered and what came, or the error."""
        self.api.on_create = lambda row: dict(row, **answer)
        self.api.calls.clear()
        try:
            box = self.client.create(sdk.CreateSandboxBaseParams(resources=resources))
        except sdk.GaaraSandboxError as error:
            box = error
        orders = [body for method, path, body in self.api.calls if method == "POST" and not path]
        return orders[0] if orders else None, box

    def test_a_bigger_disk_is_kept_and_a_smaller_one_is_not(self):
        for stated in (None, 100):
            for row in self.api.sizes:
                row.pop("disk_gb", None)
                row.update({} if stated is None else {"disk_gb": stated})
            for have, fine in ((500, True), (100, True), (40, stated is None), (10, stated is None), ("100", stated is None), (100.0, stated is None), (None, True)):
                for resources in (None, sdk.Resources(cpu=4)):
                    with self.subTest(stated=stated, have=have, resources=resources):
                        _, box = self.made(resources, disk_gb=have)
                        self.assertEqual(isinstance(box, sdk.Sandbox), fine, box)
                        self.assertEqual(self.api.calls[-1][0] == "DELETE", not fine)
        # Whoever asks for a disk gets at least that, also where the service states none.
        for row in self.api.sizes:
            del row["disk_gb"]
        for have, fine in ((45, True), (100, True), (44, False)):
            order, box = self.made(sdk.Resources(disk=45), disk_gb=have)
            self.assertEqual((order["size"], isinstance(box, sdk.Sandbox)), ("default", fine))

    def test_without_resources_the_account_gets_its_own_size(self):
        self.api.sizes = [dict(size=size, vcpu=cpu, memory_mb=2048 * cpu, disk_gb=disk) for size, cpu, disk in
                          (("small", 2, 100), ("default", 4, 100), ("large", 8, 200), ("larger", 16, 400))]
        self.api.default = "default"
        for resources in (None, sdk.Resources(), {}, sdk.CreateSandboxResources()):
            order, box = self.made(resources)
            self.assertNotIn("size", order)
            self.assertEqual((box.cpu, box.memory, box.disk), (4, 8, 100))
        # It is compared with the size that came.
        for wrong in (dict(vcpu=2), dict(memory_mb=4096), dict(disk_gb=99), dict(size="huge"), dict(size=None)):
            with self.subTest(wrong):
                self.assertIsInstance(self.made(**wrong)[1], sdk.GaaraSandboxError)
                self.assertEqual(self.api.calls[-1][0], "DELETE")
        # Whoever asks for something gets the smallest that fits.
        for resources, size in ((dict(cpu=1), "small"), (dict(memory=9), "large"), (dict(disk=101), "large"), (dict(cpu=9), "larger"), (dict(disk=300), "larger")):
            self.assertEqual(self.made(resources)[0]["size"], size)
        # Also a size that came back must be the one asked for.
        self.assertIsInstance(self.made(dict(cpu=1), size="default")[1], sdk.GaaraSandboxError)

    def test_the_sizes_come_from_the_answer_for_this_key(self):
        self.client.create()
        self.assertEqual(self.api.configs[0], "create")

    def test_size_cleanup_unconfirmed(self):
        self.api.on_create = lambda row: dict(row, vcpu=1)
        original = self.api.request

        def request(method, *args, **kwargs):
            if method == "DELETE":
                return {"ok": False}
            return original(method, *args, **kwargs)

        with patch.object(sdk.Gaara, "_request", staticmethod(request)):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "sbx_1.*Deletion was not confirmed"):
                self.client.create()

    def test_size_cleanup_failure(self):
        self.api.on_create = lambda row: dict(row, size=None)
        with patch.object(sdk.Gaara, "_request", wraps=self.api.request) as request:
            def fail_delete(method, *args, **kwargs):
                if method == "DELETE":
                    raise sdk.GaaraError("server_error", "delete failed")
                return self.api.request(method, *args, **kwargs)
            request.side_effect = fail_delete
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "sbx_1.*Deletion was not confirmed") as caught:
                self.client.create()
        self.assertEqual(caught.exception.sandbox_id, "sbx_1")
        self.assertEqual(len(self.api.boxes), 1)

    def test_inconsistent_always_on(self):
        self.api.on_create = lambda row: dict(row, idle_minutes=15)
        with self.assertRaises(sdk.GaaraInternalServerError):
            self.client.create(sdk.CreateSandboxBaseParams(auto_stop_interval=0))

    def test_mode_change_to_always(self):
        box = self.client.create()
        box.set_autostop_interval(0)
        self.assertEqual(box.auto_stop_interval, 0)
        self.assertEqual(self.api.calls[-1], ("PATCH", "/sbx_1", {"mode": "always-on"}))

    def test_directories(self):
        self.api.output = (b"/home/gaara", b"", 0, "exited")
        box = self.client.create()
        self.assertEqual(box.get_user_home_dir(), "/home/gaara")
        self.assertEqual(box.get_work_dir(), "/workspace")

    def test_update_environment(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "update_env"):
            self.client.create().update_env({"LOG_LEVEL": "debug"}, unset=["OLD_VAR"])

    def test_update_env_supported(self):
        self.api.features.append("env")
        box = self.client.create(sdk.CreateSandboxBaseParams(env_vars={"OLD": "value"}))
        box.update_env({"NEW": "value"}, unset=["OLD", "NEW"])
        self.assertEqual(self.api.boxes[box.id]["env_names"], ["NEW"])
        with self.assertRaises(sdk.GaaraValidationError):
            box.update_env({}, unset=["HOME"])
        with patch.object(box._box, "set_env", side_effect=sdk.GaaraError("invalid_request", "hidden")):
            with self.assertRaises(sdk.GaaraSandboxError) as caught:
                box.update_env({"A": "hidden"})
            self.assertNotIn("hidden", str(caught.exception))

    def test_environment_variables(self):
        params = sdk.CreateSandboxBaseParams(env_vars={"DEBUG": "hidden"})
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "env_vars"):
            self.client.create(params)
        self.assertNotIn("hidden", repr(params))
        self.assertFalse(self.api.boxes)
        self.api.features.append("env")
        sandbox = self.client.create(params)
        self.assertEqual(self.api.boxes[sandbox.id]["env_names"], ["DEBUG"])
        self.assertNotIn("hidden", repr(self.api.boxes))
        for box in [sandbox, self.client.get(sandbox.id), next(self.client.list())]:
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "read them inside the VM"):
                _ = box.env
        self.api.features.append("command_env")
        sandbox.process.code_run("print(42)", sdk.CodeRunParams(env={"DEBUG": "false"}))
        self.assertNotIn("DEBUG=false", self.api.command["command"])
        self.assertEqual(self.api.command["env"], {"DEBUG": "false"})
        sandbox.process.exec("true")
        self.assertNotIn("DEBUG=false", self.api.command["command"])

    def test_metadata_capabilities(self):
        client = self.client._client
        create = client.create

        def provision(*, env=None, labels=None, **kwargs):
            self.assertTrue(env == {"A": "example"})
            box = create(**kwargs)
            self.api.boxes[box.id].update(labels=labels or {}, env_names=sorted(env))
            return box

        params = sdk.CreateSandboxBaseParams(env_vars={"A": "example"}, language="javascript")
        with patch.object(client, "create", provision):
            self.api.features.append("labels")
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "env_vars"):
                self.client.create(params)
            self.assertFalse(self.api.boxes)
            self.api.features.append("env")
            box = self.client.create(params)
        other = sdk.Client()
        for remote in [other.get(box.id), next(other.list())]:
            remote.process.code_run("console.log(1)")
            self.assertEqual(self.api.command["command"][0], "node")
        self.api.boxes[box.id]["labels"] = {}
        self.assertEqual(other.get(box.id).language, "python")

    def test_vm_environment_separate_from_command(self):
        client = self.client._client
        self.api.features.append("env")
        create = client.create

        def provision(*, env, **kwargs):
            self.assertEqual(len(env["A"]), 32000)
            box = create(**kwargs)
            self.api.boxes[box.id]["env_names"] = sorted(env)
            return box

        params = sdk.CreateSandboxBaseParams(env_vars={"A": "x" * 32000})
        with patch.object(client, "create", provision):
            box = self.client.create(params)
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "command_env"):
            box.process.exec("true", env=params.env_vars)
        self.assertIsNone(self.api.command)
        self.api.features.append("command_env")
        box.process.exec("true", env=params.env_vars)
        self.assertEqual(len(self.api.command["env"]["A"]), 32000)
        self.assertNotIn("env", self.api.command["command"])

    def test_unknown_language(self):
        box = self.client.create(sdk.CreateSandboxBaseParams(language="typescript"))
        other = sdk.Client()
        for remote in [other.get(box.id), next(other.list())]:
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "language"):
                remote.process.code_run("const a = 1")
        self.assertIsNone(self.api.command)
        self.client.get(box.id).process.code_run("const a = 1")
        self.assertEqual(self.api.command["command"][0], "node")

    def test_charts_unavailable(self):
        response = self.client.create().process.exec("echo Hello")
        self.assertIn("Hello", repr(response))
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "charts"):
            _ = response.artifacts.charts

    def test_image_factories(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "from_dockerfile"):
            sdk.Image.from_dockerfile("file")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "3.12"):
            sdk.Image.debian_slim("3.11")
        self.assertFalse(self.api.boxes)

    def test_standard_images(self):
        for image in ("ubuntu:24.04", "python:3.12", sdk.Image.base("python:3.12-slim"),
                      sdk.Image.debian_slim("3.12")):
            box = self.client.create(sdk.CreateSandboxFromImageParams(image=image, resources=sdk.Resources(4)))
            self.assertEqual(box.cpu, 4)
            self.assertNotIn("image", self.api.boxes[box.id])
        for image in ("python:3.12-custom", "python:3.11", "ubuntu:latest"):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "24.04.*3.12"):
                self.client.create(sdk.CreateSandboxFromImageParams(image=image))

    def test_snapshot_logs(self):
        self.client.create(sdk.CreateSandboxFromImageParams(image="ubuntu:24.04"),
                           on_snapshot_create_logs=lambda _: self.fail("Unexpected image build"))

    def test_network_block_all(self):
        self.assertNotIn("internet", self.api.boxes[self.client.create().id])
        for block in (True, False):
            box = self.client.create(sdk.CreateSandboxBaseParams(network_block_all=block))
            self.assertIs(self.api.boxes[box.id]["internet"], not block)
        self.api.on_create = lambda row: {k: v for k, v in row.items() if k != "internet"}
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "internet"):
            self.client.create(sdk.CreateSandboxBaseParams(network_block_all=False))
        self.assertEqual(len(self.api.boxes), 3)
        self.client.create(sdk.CreateSandboxBaseParams(network_block_all=True))
        with self.assertRaisesRegex(sdk.GaaraValidationError, "boolean"):
            self.client.create(sdk.CreateSandboxBaseParams(network_block_all=0))

    def test_unfinished_services(self):
        box = self.client.create()
        for feature in ("create_ssh_access", "get_preview_link"):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, feature):
                getattr(box, feature)

    def test_no_secret_on_command_refusal(self):
        self.api.features.append("command_env")
        box = self.client.create()
        with patch.object(box._box.commands, "start", side_effect=sdk.GaaraError("invalid_request", "secret")):
            with self.assertRaises(sdk.GaaraSandboxError) as caught:
                box.process.exec("true", env={"A": "secret"})
        self.assertNotIn("secret", repr(caught.exception))

    def test_background(self):
        self.client.create().process.exec("sleep 1 >log 2>&1 &")
        self.assertTrue(self.api.command["keep_background"])

    def test_shell_preserves_data(self):
        self.api.features.append("command_env")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "space; printf unsafe")
            folder.mkdir()
            self.client.create().process.exec('printf "%s" "$A"', str(folder), {"A": "$(echo unsafe)"})
            self.assertEqual(self.run_fixed_argv(tmp), "$(echo unsafe)")

    def run_fixed_argv(self, tmp):
        # Only predefined offline programs from these tests, never arbitrary fixture requests.
        result = subprocess.run(self.api.command["command"], cwd=tmp, capture_output=True, timeout=10,
                                env={"PATH": os.environ["PATH"], "HOME": tmp, **self.api.command.get("env", {})}, check=True)
        return result.stdout.decode()

    def test_python_example(self):
        sandbox = self.client.v0.create(sdk.CreateSandboxFromSnapshotParams(language="python"))
        sandbox.process.code_run('import sys; print("Hello", sys.argv[1])', sdk.CodeRunParams(argv=["from Python"]))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.run_fixed_argv(tmp), "Hello from Python\n")

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline JavaScript example")
    def test_javascript_example(self):
        sandbox = self.client.v0.create(sdk.CreateSandboxFromSnapshotParams(language="javascript"))
        sandbox.process.code_run('console.log(process.argv[2])', sdk.CodeRunParams(argv=["--literal"]))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.run_fixed_argv(tmp), "--literal\n")

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the offline TypeScript example")
    def test_typescript_example(self):
        sandbox = self.client.v0.create(sdk.CreateSandboxFromSnapshotParams(language="typescript"))
        sandbox.process.code_run('const msg: string = "Hello from TypeScript"; console.log(msg)')
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.run_fixed_argv(tmp), "Hello from TypeScript\n")

    def test_overwrite(self):
        fs = self.client.create().fs
        fs.upload_file(b"first", "x")
        fs.upload_file(b"second", "x")
        self.assertEqual(fs.download_file("x"), b"second")

    def test_download_missing(self):
        with self.assertRaises(sdk.GaaraFileNotFoundError):
            self.client.create().fs.download_file("missing")

    def test_download_missing_sandbox(self):
        box = self.client.create()
        self.api.boxes.clear()
        with self.assertRaises(sdk.GaaraNotFoundError) as caught:
            box.fs.download_file("missing")
        self.assertNotIsInstance(caught.exception, sdk.GaaraFileNotFoundError)

    def test_invalid_environment(self):
        with self.assertRaises(sdk.GaaraValidationError):
            self.client.create(sdk.CreateSandboxBaseParams(env_vars={"A": "b\x00c"}))
        self.assertFalse(self.api.boxes)

    def test_list_filters(self):
        self.client.create(sdk.CreateSandboxBaseParams(name="Alpha"))
        self.client.create(sdk.CreateSandboxBaseParams(name="Alpine", resources=sdk.Resources(cpu=4)))
        self.client.create(sdk.CreateSandboxBaseParams(name="Beta"))
        query = sdk.ListSandboxesQuery(name="AL", id="SBX", states=["started"], limit=1)
        self.assertEqual([b.name for b in self.client.list(query)], ["Alpha", "Alpine"])
        query.min_cpu, query.min_memory_gib, query.max_disk_gib = 3, 8, 50
        self.assertEqual([b.name for b in self.client.list(query)], ["Alpine"])

    def test_list_legacy(self):
        for kwargs in (dict(labels={"tag": "dev"}), dict(page=2, limit=3), dict(limit=2)):
            with self.assertRaisesRegex(sdk.GaaraValidationError, "ListSandboxesQuery"):
                self.client.list(**kwargs)
        with self.assertRaisesRegex(sdk.GaaraValidationError, "ListSandboxesQuery"):
            self.client.list({"tag": "dev"}, 1, 5)
        with self.assertRaisesRegex(sdk.GaaraValidationError, "ListSandboxesQuery"):
            self.client.list({"tag": "dev"})
        self.assertFalse(self.api.calls)

    def test_list_bad_filter(self):
        for options in (dict(min_cpu="2"), dict(states=3), dict(id=42)):
            with self.assertRaises(sdk.GaaraValidationError):
                self.client.list(sdk.ListSandboxesQuery(**options))
        self.assertFalse(self.api.calls)

    def test_async_list_legacy(self):
        async def check():
            async with sdk.AsyncClient() as client:
                with self.assertRaisesRegex(sdk.GaaraValidationError, "ListSandboxesQuery"):
                    await client.list(labels={"env": "dev"}, page=1).__anext__()
        asyncio.run(check())
        self.assertFalse(self.api.calls)

    def test_oversized_program(self):
        box = self.client.create()
        for code in ("a" * 131073, "x" * 30000, "é" * 15000, "\n" * 15000):
            with self.assertRaisesRegex(sdk.GaaraValidationError, "30,000"):
                box.process.code_run(code)
        with self.assertRaisesRegex(sdk.GaaraValidationError, "30,000"):
            box.process.exec("x" * 30000)
        self.assertIsNone(self.api.command)

    def test_client_exception_types(self):
        for failure in (ValueError, TypeError):
            with patch.object(self.client._client, "get", side_effect=failure("private")):
                with self.assertRaises(sdk.GaaraValidationError) as caught:
                    self.client.get("abc")
                self.assertIsInstance(caught.exception, sdk.GaaraError)
                self.assertNotIn("private", repr(caught.exception))
        with self.assertRaises(sdk.GaaraValidationError):
            self.client.create(sdk.CreateSandboxBaseParams(resources={"unknown": 1}))
        box = self.client.create()
        with self.assertRaises(sdk.GaaraValidationError):
            box.process.code_run("1", params={"x": 1})
        with self.assertRaises(sdk.GaaraSandboxError):
            box.fs.upload_file(local_path="bad\0path", remote_path="out")
        with self.assertRaises(sdk.GaaraValidationError):
            box.fs.upload_files([None])
        with self.assertRaises(sdk.GaaraValidationError):
            box.fs.download_files(None)

    def test_plan_sizes(self):
        self.assertEqual(self.made(dict(disk=26))[0]["size"], "default")
        self.api.sizes[1]["disk_gb"] = 40
        self.assertEqual(self.made(dict(disk=26))[0]["size"], "small")
        self.api.sizes[1]["fits"] = False
        self.assertEqual(self.made(dict(cpu=1))[0]["size"], "default")

    def test_advertised_disk_size(self):
        for row in self.api.sizes:
            row["disk_gb"] = 10 if row["size"] == "small" else 25
        box = self.client.create(sdk.CreateSandboxBaseParams(resources=sdk.Resources(disk=11)))
        self.assertEqual(box.disk, 25)
        with self.assertRaises(sdk.GaaraValidationError):
            self.client.create(sdk.CreateSandboxBaseParams(resources=sdk.Resources(disk=26)))

    def test_shell_order(self):
        box = self.client.create()
        box.process.exec("true")
        self.assertIn("zsh bash sh", self.api.command["command"][2])

    def test_list_labels(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "labels"):
            list(self.client.list(sdk.ListSandboxesQuery(labels={"env": "dev"})))

    def test_lifetime_not_a_creation_timeout(self):
        box = self.client.create(timeout=60)
        self.assertNotIn("timeout", self.api.boxes[box.id])
        self.assertNotIn("idle_timeout", self.api.boxes[box.id])

    def test_dropped_output(self):
        box = self.client.create()
        with patch.object(sdk, "_drain", return_value={"skipped": 1}):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "truncated"):
                box.process.exec("echo hello")

    def test_declared_image(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "image"):
            sdk.Image.base("alpine:3.18").pip_install(["numpy"])

    def test_auto_delete_disabled(self):
        self.client.create(sdk.CreateSandboxFromSnapshotParams(auto_delete_interval=-1))
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "auto_delete_interval"):
            self.client.create(sdk.CreateSandboxFromSnapshotParams(auto_delete_interval=-2))

    def test_custom_create_timeout(self):
        for timeout in (40, 0, 0.5, 3600):
            box = self.client.create(sdk.CreateSandboxBaseParams(timeout=timeout), timeout=timeout)
            self.assertNotIn("timeout", self.api.boxes[box.id])
            box.stop(timeout=timeout)
            box.start(timeout=timeout)
            box.refresh_data(request_timeout=timeout)
            self.assertEqual(next(self.client.list(request_timeout=timeout)).id, box.id)
            box.fs.upload_file(b"content", "folder/file", timeout=timeout)
            self.assertEqual(box.fs.download_file("/workspace/folder/file", timeout=timeout), b"content")
            self.client.delete(box, wait=True, timeout=timeout)

    def test_invalid_deadlines(self):
        box = self.client.create()
        count = len(self.api.calls)
        for invalid in (-0.1, float("nan"), float("inf"), True, "2"):
            for action in (self.client.create, box.start, box.stop, box.delete, box.wait_for_sandbox_start):
                with self.assertRaises(sdk.GaaraValidationError):
                    action(timeout=invalid)
            with self.assertRaises(sdk.GaaraValidationError):
                self.client.get(box.id, request_timeout=invalid)
            with self.assertRaises(sdk.GaaraValidationError):
                box.fs.upload_files([], timeout=invalid)
            with self.assertRaises(sdk.GaaraValidationError):
                box.fs.download_file("missing", timeout=invalid)
        self.assertEqual(len(self.api.calls), count)

    def test_wait_terminal(self):
        for terminal in ("error", "deleted", "failed", "damaged"):
            box = self.client.create()
            self.api.boxes[box.id]["state"] = terminal
            with patch.object(sdk.time, "sleep", side_effect=AssertionError("unexpected wait")):
                with self.assertRaisesRegex(sdk.GaaraSandboxError, "error|deleted"):
                    box.wait_for_sandbox_start(timeout=0)
                with self.assertRaisesRegex(sdk.GaaraSandboxError, "error|deleted"):
                    box.wait_for_sandbox_stop(timeout=0)

    def test_wait_budget(self):
        box = self.client.create()
        with patch.object(sdk.time, "monotonic", side_effect=[1, 1, 1.05, 1.11]), \
                patch.object(sdk.time, "sleep") as sleep, patch.object(box, "refresh_data"):
            with self.assertRaises(sdk.GaaraTimeoutError):
                box.wait_for_sandbox_stop(timeout=0.1)
            self.assertAlmostEqual(sleep.call_args.args[0], 0.05)

    def test_lost_create(self):
        for identifier in ("sbx_44", None):
            error = sdk.GaaraError("timeout", "timeout")
            error.sandbox_id = identifier
            with patch.object(self.client._client, "create", side_effect=error):
                with self.assertRaisesRegex(sdk.GaaraTimeoutError, "project.*client.list") as caught:
                    self.client.create(sdk.CreateSandboxBaseParams(name="project"))
            self.assertIn(identifier or "no ID", str(caught.exception))
            self.assertEqual(caught.exception.sandbox_id, identifier)

    def test_config_timeout(self):
        with patch.object(sdk.Gaara, "_request", side_effect=TimeoutError()):
            with self.assertRaisesRegex(sdk.GaaraTimeoutError, "No sandbox was requested"):
                self.client.create()
        self.assertFalse(self.api.boxes)

    def test_idle_limit_guard(self):
        self.api.on_create = lambda row: dict(row, idle_timeout=1800)
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "idle_timeout"):
            self.client.create().set_autostop_interval(20)

    def test_snapshot_service(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "snapshot"):
            self.client.v0.snapshot.create(name="my-vm-snapshot")

    def test_network_settings(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "update_network_settings"):
            self.client.create().update_network_settings(network_block_all=True)

    def test_error_mapping(self):
        for code, cls in [("rate_limited", sdk.GaaraRateLimitError),
                          ("timeout", sdk.GaaraTimeoutError),
                          ("server_unreachable", sdk.GaaraConnectionError),
                          ("account_suspended", sdk.GaaraForbiddenError),
                          ("server_error", sdk.GaaraInternalServerError)]:
            with self.subTest(code=code), patch.object(self.client._client, "get",
                                                       side_effect=sdk.GaaraError(code, "message")):
                with self.assertRaises(cls) as caught:
                    self.client.get("abc")
                self.assertEqual(caught.exception.error_code, code)

    def test_all_sdk_errors(self):
        groups = {
            sdk.GaaraConflictError: "name_taken already_exists not_empty sandbox_busy desktop_busy "
                                    "sandbox_stopped sandbox_queued queue_abandoned",
            sdk.GaaraForbiddenError: "no_credit low_credit vm_paused_no_credit spending_limit account_suspended "
                                      "not_open payments_closed size_restricted network_blocked "
                                      "running_limit key_limit stored_limit key_no_right",
            sdk.GaaraServiceUnavailableError: "capacity no_room no_capacity small_available not_ready "
                                               "desktop_starting server_busy creates_paused network_unverified",
            sdk.GaaraPlanRequiredError: "plan_required",
            sdk.GaaraRateLimitError: "start_limit traffic_limit command_record_limit too_many_requests rate_limited state_change_limit",
            sdk.GaaraBadRequestError: "picture_too_large too_large invalid_request cannot_pause not_supported "
                                      "environment_not_found",
            sdk.GaaraTimeoutError: "queue_timeout timeout",
            sdk.GaaraNotFoundError: "not_found",
            sdk.GaaraAuthenticationError: "not_logged_in",
            sdk.GaaraProcessNotFoundError: "command_not_found",
            sdk.GaaraFileNotFoundError: "file_not_found",
            sdk.GaaraFileAccessDeniedError: "permission_denied",
            sdk.GaaraInvalidFilePathError: "is_directory not_directory",
            sdk.GaaraInternalServerError: "sandbox_failed server_error",
            sdk.GaaraConnectionError: "server_unreachable",
            sdk.GaaraGoneError: "output_expired",
            sdk.GaaraCommandAlreadyCompletedError: "input_closed",
        }
        for cls, codes in groups.items():
            for code in codes.split():
                error = sdk.GaaraError(code, "Server detail.")
                with self.subTest(code=code), patch.object(self.client._client, "get", side_effect=error):
                    with self.assertRaises(cls) as caught:
                        self.client.get("box")
                    self.assertEqual(str(caught.exception), "Server detail.")
                    self.assertEqual(caught.exception.code, code)

    def test_safe_command_errors(self):
        self.api.features.append("command_env")
        box = self.client.create()
        for code, hint in (("not_found", "not found"), ("no_credit", "credit"),
                           ("stored_limit", "storage"), ("spending_limit", "spending"),
                           ("key_no_right", "more permissions"), ("environment_not_found", "environment doesn't exist")):
            with patch.object(box._box.commands, "start", side_effect=sdk.GaaraError(code, "private")):
                with self.assertRaisesRegex(sdk.GaaraSandboxError, hint) as caught:
                    box.process.exec("true", env={"A": "private"})
            self.assertNotIn("private", str(caught.exception))

        # The package has checked this sentence of the service.
        error = sdk.GaaraError("no_credit", "Choose a plan before running another command.")
        error._told = True
        with patch.object(box._box.commands, "start", side_effect=error):
            with self.assertRaises(sdk.GaaraForbiddenError) as caught:
                box.process.exec("true", env={"A": "private"})
        self.assertEqual(str(caught.exception), "Choose a plan before running another command.")

    def test_a_missing_environment_is_no_finished_deletion(self):
        box = self.client.create()
        gone = sdk.GaaraError("environment_not_found", "This environment doesn't exist.")
        with patch.object(self.client._client, "get", side_effect=gone):
            with self.assertRaisesRegex(sdk.GaaraBadRequestError, "environment"):
                box._wait_for("deleted", 1)
        self.assertNotEqual(box.state, "deleted")
        with patch.object(self.client._client, "get", side_effect=sdk.GaaraError("not_found", "Sandbox not found.")):
            box._wait_for("deleted", 1)

    def test_archive_warning(self):
        with self.assertWarnsRegex(UserWarning, "no effect"):
            box = self.client.create(sdk.CreateSandboxBaseParams(auto_archive_interval=60))
        self.assertNotIn("auto_archive_interval", self.api.boxes[box.id])
        count = len(self.api.calls)
        with self.assertWarnsRegex(UserWarning, "no effect"):
            box.set_auto_archive_interval(0)
        self.assertEqual(count, len(self.api.calls))
        with self.assertRaises(sdk.GaaraValidationError):
            self.client.create(sdk.CreateSandboxBaseParams(auto_archive_interval=-1))

    def test_pool_compatibility(self):
        for size in (0, 1, 200, 5000):
            sdk.Client(sdk.Config(connection_pool_maxsize=size))
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "otel_enabled"):
            sdk.Client(sdk.Config(otel_enabled=True))

    def test_async_load(self):
        async def exercise():
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=6))
            client = sdk.AsyncClient()
            box = await client.create()
            ready, release = asyncio.Event(), threading.Event()
            count, lock = 0, threading.Lock()

            def command(text):
                nonlocal count
                if text == "quick":
                    return "ok"
                with lock:
                    count += 1
                    if count == 200:
                        loop.call_soon_threadsafe(ready.set)
                if not release.wait(10):
                    raise AssertionError("Command was left waiting")

            with patch.object(box.process._sync, "exec", command):
                pending = [asyncio.create_task(box.process.exec("slow")) for _ in range(200)]
                try:
                    await asyncio.wait_for(ready.wait(), 5)
                    self.assertEqual(await asyncio.wait_for(box.process.exec("quick"), 1), "ok")
                    self.assertEqual((await asyncio.wait_for(client.get(box.id), 1)).id, box.id)
                finally:
                    release.set()
                    await asyncio.gather(*pending)
        asyncio.run(exercise())

    def _cancel(self, by_timeout):
        release, started, deleted = threading.Event(), threading.Event(), threading.Event()
        original = self.api.request

        def request(method, *args, **kwargs):
            if method == "POST":
                started.set()
                if not release.wait(5):
                    raise AssertionError("Create stayed blocked")
            data = original(method, *args, **kwargs)
            if method == "DELETE":
                deleted.set()
            return data

        async def exercise():
            task = asyncio.create_task(sdk.AsyncClient().create())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            if by_timeout:
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(task, 0.01)
            else:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        with patch.object(sdk.Gaara, "_request", staticmethod(request)):
            try:
                asyncio.run(exercise())
            finally:
                release.set()
            self.assertTrue(deleted.wait(2))
        self.assertFalse(self.api.boxes)
        self.assertEqual(sum(method == "DELETE" for method, _, _ in self.api.calls), 1)

    def test_async_cancel_create(self):
        self._cancel(False)

    def test_async_timeout_create(self):
        self._cancel(True)

    def test_async(self):
        async def exercise():
            async with sdk.AsyncClient() as client:
                box = await client.v0.create()
                self.assertEqual((await box.process.exec("echo Hello")).result, "Hello\n")
                await box.fs.upload_file(b"hello", "file")
                self.assertEqual(await box.fs.download_file("file"), b"hello")
                self.assertEqual([item.id async for item in client.list()], [box.id])
                await client.stop(box)
                await client.start(box)
                await client.delete(await client.get(box.id))
        asyncio.run(exercise())


# A separate test name for every unsupported lifecycle example. Check rejection
# before provisioning, including on an otherwise fully capable stand-in.
def rejected_create(feature, value):
    def check(self):
        params = sdk.CreateSandboxFromSnapshotParams(**{feature: value})
        with self.assertRaisesRegex(sdk.GaaraSandboxError, feature):
            self.client.v0.create(params)
        self.assertFalse(self.api.boxes)
    return check


for feature, value in {
    "labels": {"project": "demo"}, "public": True,
    "network_allow_list": "10.0.0.0/8", "domain_allow_list": "example.org",
    "outbound_proxy_url": "https://proxy.invalid", "kvm": True, "ephemeral": True,
    "linked_sandbox": "parent", "spot": True, "os_user": "root",
    "auto_delete_interval": 60, "auto_pause_interval": 60, "ttl_minutes": 120, "queue_timeout": 2,
    "volumes": [sdk.VolumeMount("data", "/data")], "secrets": {"TOKEN": "key"},
}.items():
    setattr(Examples, "test_create_" + feature, rejected_create(feature, value))


def rejected_operation(name, args):
    def check(self):
        box = self.client.create()
        count = len(self.api.calls)
        with self.assertRaisesRegex(sdk.GaaraSandboxError, name):
            getattr(box, name)(*args)
        self.assertTrue(all(method == "GET" and path == "/api/config" for method, path, _ in self.api.calls[count:]))
    return check


for operation, args in {
    "get_metrics_latest": (), "set_labels": ({"name": "example"},), "resize": (sdk.Resources(2, 4),),
    "archive": (), "recover": (), "fork": ("clone",), "create_snapshot": ("snap",),
    "get_preview_link": (8000,), "set_auto_pause_interval": (60,),
    "set_auto_delete_interval": (0,), "set_ttl": (60,), "refresh_activity": (), "set_public": (True,),
}.items():
    setattr(Examples, "test_" + operation, rejected_operation(operation, args))


class SmallDiskTests(unittest.TestCase):
    """A Small with 25 GB, asked over HTTP. The app says 25 only to this key and a package that knows two modes."""

    def setUp(self):
        self.stated = True
        self.orders, self.deleted = [], []
        case = self

        class App(BaseHTTPRequestHandler):
            def answer(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def rows(self):
                known = (self.headers.get("Authorization") == "Bearer fake-test-key"
                         and "two-modes" in self.headers.get("Gaara-Knows", ""))
                return [dict(size="small", vcpu=2, memory_mb=4096, disk_gb=25 if known else 40),
                        dict(size="default", vcpu=4, memory_mb=8192, disk_gb=50)]

            def do_GET(self):
                if self.path != "/api/config":
                    return self.send_error(404)
                rows = self.rows()
                if not case.stated:
                    for row in rows:
                        del row["disk_gb"]
                self.answer(dict(features=["commands", "modes"], size="small", sizes=rows))

            def do_POST(self):
                order = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.orders.append(order.get("size"))
                row = next(row for row in self.rows() if row["size"] == (order.get("size") or "small"))
                self.answer(dict(dict(order, **row), id="sbx_1", name="notes", state="running"))

            def do_DELETE(self):
                case.deleted.append(self.path)
                self.answer(dict(ok=True))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), App)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        address = patch.dict(os.environ, GAARA_URL="http://127.0.0.1:%d" % server.server_port)
        address.start()
        self.addCleanup(address.stop)

    def made(self, resources=None):
        """The disk of the new sandbox, the sizes ordered and what was deleted."""
        try:
            box = Example(Settings(api_key="fake-test-key")).create(sdk.CreateSandboxBaseParams(resources=resources))
        except Failure as error:
            return str(error), self.orders, self.deleted
        return box.disk, self.orders, self.deleted

    def test_a_small_with_25_gb_is_kept(self):
        self.assertEqual(self.made(), (25, [None], []))

    def test_a_small_with_25_gb_is_kept_when_the_config_names_no_disk(self):
        self.stated = False
        self.assertEqual(self.made(), (25, [None], []))

    def test_30_gb_is_a_medium(self):
        self.assertEqual(self.made(sdk.Resources(disk=30)), (50, ["default"], []))

    def test_30_gb_is_a_medium_when_the_config_names_no_disk(self):
        self.stated = False
        self.assertEqual(self.made(sdk.Resources(disk=30)), (50, ["default"], []))


class CopyTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.api.features.extend(["snapshot", "fork", "labels", "lifetime"])
        self.box = self.client.create(sdk.CreateSandboxBaseParams(
            name="source", language="javascript", network_block_all=False, resources=sdk.Resources(cpu=4)))

    def test_snapshots(self):
        self.assertIsNone(self.box.create_snapshot("base"))
        item = self.client.snapshot.get("base")
        page = self.client.snapshot.list(limit=1, source_sandbox_id=self.box.id)
        self.assertEqual((page.items, page.total_pages), ([item], 1))
        self.assertEqual(self.client.snapshot.list(source_sandbox_id="other").total, 0)
        self.client.snapshot.delete(item)
        self.assertFalse(self.api.snapshots)
        with self.assertRaisesRegex(Failure, "activation"):
            self.client.snapshot.activate(item)
        with self.assertRaisesRegex(Failure, "memory"):
            self.box.create_snapshot("ram", include_memory=True)

    def restore(self, **kwargs):
        return self.client.create(sdk.CreateSandboxFromSnapshotParams(snapshot="base", **kwargs))

    def test_restore_omits_internet(self):
        self.box.create_snapshot("base")
        for online in (False, True):
            self.api.copy_internet = online
            result = self.restore(resources=sdk.Resources(cpu=1))
            body = next(b for m, path, b in reversed(self.api.calls) if m == "POST" and not path)
            self.assertNotIn("internet", body)
            self.assertEqual(body["from_snapshot"], "snap_0")
            self.assertEqual((result.cpu, result.network_block_all), (4, not online))
            self.assertIn(result.id, self.api.boxes)

    def test_async_restore_omits_internet(self):
        async def run():
            client = sdk.AsyncClient()
            box = await client.get(self.box.id)
            await box.create_snapshot("base")
            self.assertEqual((await client.snapshot.list()).total, 1)
            for online in (True, False):
                self.api.copy_internet = online
                result = await client.create(sdk.CreateSandboxFromSnapshotParams(snapshot="base"))
                body = next(b for m, path, b in reversed(self.api.calls) if m == "POST" and not path)
                self.assertNotIn("internet", body)
                self.assertEqual(result.network_block_all, not online)
                await result.delete()
            self.api.copy_internet = True
            child = await box.fork()
            self.assertEqual(child.language, "javascript")
            await child.delete()
        asyncio.run(run())

    def test_offline_snapshot_requires_explicit_confirmation(self):
        self.box.create_snapshot("base")
        def omit(row):
            row.pop("internet", None)
            return row
        self.api.on_create = omit
        with self.assertRaisesRegex(Failure, "internet") as caught:
            self.restore(network_block_all=True)
        self.assertIn(caught.exception.sandbox_id, str(caught.exception))
        self.assertEqual(list(self.api.boxes), [self.box.id])
        ordinary = self.client.create(sdk.CreateSandboxBaseParams(network_block_all=True))
        self.assertIsNone(ordinary.network_block_all)
        self.api.on_create = lambda row: row
        confirmed = self.restore(network_block_all=True)
        self.assertIs(confirmed.network_block_all, True)
        self.assertIn(confirmed.id, self.api.boxes)
        self.assertEqual(sum(m == "DELETE" for m, _, _ in self.api.calls), 1)

    def test_restore_policy_mismatch(self):
        self.box.create_snapshot("base")
        for online in (False, True):
            self.api.copy_internet = online
            with self.assertRaisesRegex(Failure, "internet") as caught:
                self.restore(network_block_all=online)
            self.assertIn(caught.exception.sandbox_id, str(caught.exception))
            self.assertNotIn("may still exist", str(caught.exception))
            self.assertEqual(list(self.api.boxes), [self.box.id])
        self.assertEqual(sum(m == "DELETE" for m, _, _ in self.api.calls), 2)

    def test_restore_too_large(self):
        self.box.create_snapshot("base")
        with self.assertRaises(sdk.GaaraValidationError):
            self.restore(resources=sdk.Resources(cpu=5))
        self.assertEqual(len(self.api.boxes), 1)

    def test_fork_reads_source_and_never_enables_internet(self):
        for online in (False, None):
            self.api.boxes[self.box.id]["internet"] = online
            self.api.copy_internet = True
            with self.assertRaisesRegex(Failure, "internet") as caught:
                self.box.fork()
            self.assertNotIn("may still exist", str(caught.exception))
            self.assertNotIn("internet", next(b for m, p, b in reversed(self.api.calls) if p.endswith("/fork")))
            self.assertEqual(list(self.api.boxes), [self.box.id])
            self.api.copy_internet = False
            result = self.box.fork(name="child")
            self.assertTrue(result.network_block_all)
            self.assertEqual(result.language, "javascript")
            self.assertEqual(result.labels, {})
            self.assertEqual(self.api.boxes[result.id]["labels"]["gaara.sh/module"], "cpu")
            result.delete()

    def test_restore_disk_is_a_minimum_and_does_not_change_other_sizes(self):
        self.box.create_snapshot("base")
        self.api.snapshots["snap_0"]["disk_gb"] = 45
        self.api.on_create = lambda row: dict(row, disk_gb=55)
        self.assertEqual(self.restore().disk, 55)
        self.assertEqual(self.box.disk, 50)
        for wrong in (dict(disk_gb=44), dict(vcpu=6), dict(memory_mb=16384)):
            self.api.on_create = lambda row: dict(row, **wrong)
            with self.assertRaisesRegex(Failure, "CPU size"):
                self.restore()

    def test_unknown_internet_and_language(self):
        source = self.api.boxes[self.box.id]
        source.pop("labels")
        source.pop("internet")
        client = sdk.Client()
        box = client.get(self.box.id)
        self.assertIsNone(box.network_block_all)
        with self.assertRaisesRegex(Failure, "no internet"):
            box.git.clone("https://example.invalid/repo", "repo")
        child = box.fork()
        self.assertEqual(child._box.info["labels"], {"gaara.sh/module": "cpu"})
        for item in (child, client.get(child.id)):
            self.assertIsNone(item.language)
            with self.assertRaisesRegex(Failure, "language"):
                item.process.code_run("1")

    def test_copy_unconfirmed_source_or_failed_delete(self):
        self.box.create_snapshot("base")
        original = self.api.request
        def request(method, path, body=None, **kwargs):
            if method == "DELETE":
                raise sdk.GaaraError("server_error", "Could not delete")
            result = original(method, path, body, **kwargs)
            if method == "POST" and path.endswith("/fork"):
                result.pop("forked_from")
            return result
        with patch.object(self.client._client, "_request", request):
            for action in (self.box.fork, lambda: self.restore(network_block_all=False)):
                with self.assertRaises(Failure) as caught:
                    action()
                error = caught.exception
                self.assertIn(error.sandbox_id, str(error))
                self.assertIn(error.sandbox_id, self.api.boxes)
                self.assertNotEqual(error.sandbox_id, self.box.id)

    def test_copy_timeout_shows_id(self):
        self.box.create_snapshot("base")
        self.api.copy_internet = True
        api = self.client._client
        ready = api._ready
        def wait(data, *args, **kwargs):
            if data.get("forked_from") or data.get("from_snapshot_id"):
                raise sdk.GaaraError("timeout", "Timed out starting")
            return ready(data, *args, **kwargs)
        with patch.object(api, "_ready", wait):
            for action in (self.box.fork, self.restore):
                with self.assertRaises(sdk.GaaraTimeoutError) as caught:
                    action()
                self.assertIn(f"Sandbox {caught.exception.sandbox_id} may still exist", str(caught.exception))
                self.assertIn(caught.exception.sandbox_id, self.api.boxes)

    def test_fork_inherits_exact_network_rules(self):
        entries = ["*.example.org", "203.0.113.0/24"]
        self.api.boxes[self.box.id]["network"] = dict(mode="allow", allow=entries)
        self.api.copy_internet = True
        original = self.api.request
        def request(method, path, body=None, **kwargs):
            result = original(method, path, body, **kwargs)
            if method == "POST" and path.endswith("/fork"):
                self.assertNotIn("internet", body)
                self.assertNotIn("network", body)
                if policy is not None:
                    self.api.boxes[result["id"]]["network"] = result["network"] = policy
            return result
        with patch.object(self.client._client, "_request", request):
            for policy in (None, dict(mode="open", allow=[]), dict(mode="allow", allow=entries[:1]),
                           dict(mode="allow", allow=entries + ["extra.example.org"]), dict(mode="allow")):
                with self.assertRaisesRegex(Failure, "network rules") as caught:
                    self.box.fork()
                self.assertIn(caught.exception.sandbox_id, str(caught.exception))
                self.assertEqual(list(self.api.boxes), [self.box.id])
            self.assertEqual(sum(m == "DELETE" for m, _, _ in self.api.calls), 5)
            policy = dict(mode="allow", allow=entries[::-1])
            copy = self.box.fork()
            self.assertIn(copy.id, self.api.boxes)

    def test_fork_without_settings(self):
        original = self.api.request

        def request(method, path, body=None, **kwargs):
            if path == "/api/config":
                raise sdk.GaaraError("server_error", "Unreadable")
            return original(method, path, body, **kwargs)
        with patch.object(self.client._client, "_request", request), self.assertRaises(Failure) as caught:
            self.box.fork()
        self.assertEqual(caught.exception.code, "server_error")
        self.assertFalse(any(p.endswith("/fork") for _, p, _ in self.api.calls))

    def test_fork_source_missing(self):
        self.api.boxes.clear()
        with self.assertRaises(Missing):
            self.box.fork()
        self.assertFalse(any(p.endswith("/fork") for _, p, _ in self.api.calls))

    def test_fork_limits(self):
        from datetime import timedelta
        expires = sdk.datetime.now(sdk.timezone.utc) + timedelta(minutes=5)
        self.api.boxes[self.box.id].update(expires_at=expires.isoformat(), idle_timeout=1200)
        self.api.copy_internet = True
        result = self.box.fork()
        self.assertFalse(result.network_block_all)
        request = next(b for m, p, b in self.api.calls if p.endswith("/fork"))
        self.assertNotIn("internet", request)
        self.assertEqual(request["idle_timeout"], 1200)
        self.assertTrue(290 <= request["timeout"] <= 300)
        self.api.features.remove("lifetime")
        with self.assertRaises(Failure):
            self.box.fork()
        self.assertEqual(sum(p.endswith("/fork") for _, p, _ in self.api.calls), 1)


class MetadataTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        client = self.client._client
        create = client.create
        self.filters = []
        self.updates = []

        def provision(*, env=None, labels=None, **kwargs):
            box = create(**kwargs)
            box.info.update(labels=dict(labels or {}), env_names=sorted(env or {}))
            self.api.boxes[box.id] = box.info.copy()
            return box

        def replace_labels(box, labels):
            self.updates.append(box.id)
            self.api.boxes[box.id]["labels"] = labels
            return self.api.boxes[box.id].copy()

        def listing(*, labels=None):
            self.filters.append(labels)
            return [client.get(row["id"]) for row in self.api.boxes.values()
                    if all(row["labels"].get(k) == v for k, v in (labels or {}).items())]

        for stub in (
            patch.object(client, "create", provision),
            patch.object(client, "list", listing),
            patch.object(client, "supports", lambda word: word in self.api.features, create=True),
            patch.object(sys.modules[sdk.Gaara.__module__].Sandbox, "set_labels", replace_labels, create=True),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def create(self, **settings):
        return self.client.create(sdk.CreateSandboxBaseParams(**settings))

    def test_delete_loop(self):
        for supported in (False, True):
            if supported:
                self.api.features.append("labels")
            own = self.create()
            foreign = sdk.Gaara().create(name="outside", size="small")
            for box in self.client.list():
                if box.id == own.id:
                    box.delete()
                else:
                    box.refresh_data()
                    for delete in (box.delete, lambda: self.client.delete(box)):
                        with self.assertRaisesRegex(sdk.GaaraForbiddenError, "client.get"):
                            delete()
            self.assertEqual(list(self.api.boxes), [foreign.id])
            self.client.get("outside").delete()

    def test_async_delete_loop(self):
        async def run():
            for supported in (False, True):
                if supported:
                    self.api.features.append("labels")
                client = sdk.AsyncClient()
                client._sync = self.client
                own = await client.create()
                foreign = sdk.Gaara().create(size="small")
                async for box in client.list():
                    if box.id == own.id:
                        await client.delete(box)
                    else:
                        with self.assertRaises(sdk.GaaraForbiddenError):
                            await box.delete()
                        with self.assertRaises(sdk.GaaraForbiddenError):
                            await client.delete(box)
                self.assertEqual(list(self.api.boxes), [foreign.id])
                await (await client.get(foreign.id)).delete()
        asyncio.run(run())

    def test_module_label(self):
        self.api.features.append("labels")
        box = self.create()
        self.assertEqual(box.labels, {})
        self.assertEqual(self.api.boxes[box.id]["labels"], {"gaara.sh/module": "cpu"})
        box.set_labels({"user": "value"})
        for key in ("gaara.sh/module", "gaara.sh/other"):
            with self.assertRaises(sdk.GaaraValidationError):
                box.set_labels({key: "cpu"})
            with self.assertRaises(sdk.GaaraValidationError):
                self.create(labels={key: "cpu"})
        listed = next(sdk.Client().list())
        self.assertEqual(listed.labels, {"user": "value"})
        listed.delete()
        self.assertFalse(self.api.boxes)

    def test_stop_foreign(self):
        for enabled in (False, True):
            if enabled:
                self.api.features.append("labels")
            foreign = self.client._client.create(size="small", mode="standby", idle_minutes=15)
            self.api.boxes[foreign.id].update(idle_timeout=900, labels={"gaara.sh/other": "x"})
            box = next(self.client.list())
            if enabled:
                box.set_labels({"public": "yes"})
                self.assertEqual(box.labels, {"public": "yes"})
                self.assertEqual(self.api.boxes[box.id]["labels"], {"public": "yes", "gaara.sh/other": "x"})
            box.stop()
            self.assertEqual(box.state, "stopped")
            with self.assertRaises(sdk.GaaraForbiddenError):
                box.delete()
            direct = self.client.get(box.id)
            direct.stop()
            direct.delete()

    def test_missing_create_metadata(self):
        self.api.features.extend(["env", "labels"])
        get = self.client._client.get

        def missing(identifier):
            box = get(identifier)
            box.info.update(labels={}, env_names=[])
            return box

        with patch.object(self.client._client, "get", missing):
            for fields in (dict(labels={"name": "ci"}), dict(env_vars={"A": "private"}),
                           dict(language="typescript")):
                with self.assertRaisesRegex(sdk.GaaraSandboxError, "deleted") as exc:
                    self.create(**fields)
                self.assertNotIn("private", str(exc.exception))
                self.assertFalse(self.api.boxes)

    def test_label_filter_requires_value(self):
        self.api.features.append("labels")
        with self.assertRaises(sdk.GaaraValidationError):
            list(self.client.list(sdk.ListSandboxesQuery(labels={"team": None})))
        self.assertEqual(self.filters, [])

    def test_labels_without_env(self):
        self.api.features.append("labels")
        labels = {"team": "test", "app": "shell"}
        box = self.create(language="typescript", labels=labels)
        self.assertEqual(box.labels, labels)
        self.assertNotIn(sdk._LANGUAGE_LABEL, labels)
        self.assertEqual(box.set_labels({"owner": "test"}), {"owner": "test"})
        other = sdk.Client().get(box.id)
        self.assertEqual(other.labels, {"owner": "test"})
        self.assertEqual(other.language, "typescript")
        self.assertEqual(box.set_labels({}), {})
        self.assertEqual(sdk.Client().get(box.id).language, "typescript")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "env_vars"):
            self.create(env_vars={"A": "value"})
        self.assertEqual(len(self.api.boxes), 1)

    def test_filters(self):
        self.api.features.append("labels")
        first = self.create(labels={"group": "x", "key": ""})
        self.create(labels={"group": "x"})
        self.create(labels={"group": "y", "key": ""})
        query = sdk.ListSandboxesQuery(labels={"group": "x", "key": ""})
        self.assertEqual([item.id for item in self.client.list(query)], [first.id])
        self.assertEqual(self.filters, [query.labels])
        self.api.features.remove("labels")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "labels"):
            list(self.client.list(query))
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "set_labels"):
            first.set_labels({})
        self.assertEqual(len(self.filters), 1)
        self.assertFalse(self.updates)

    def test_filter_ignored(self):
        self.api.features.append("labels")
        box = self.create(labels={"zone": "a"})
        with patch.object(self.client._client, "list", lambda labels: [box._box]):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "filters"):
                list(self.client.list(sdk.ListSandboxesQuery(labels={"zone": "b"})))

    def test_label_limits(self):
        self.api.features.append("labels")
        many = {str(k): "" for k in range(18)}
        for labels in ({"x" * 64: ""}, {"a": "x" * 256}, {"": ""}, {"!": ""}, {"x": 1},
                       {sdk._LANGUAGE_LABEL: "python"}, dict(many, another="")):
            with self.assertRaises(sdk.GaaraValidationError):
                self.create(labels=labels)
        self.assertFalse(self.api.boxes)
        box = self.create(language="javascript", labels=many)
        self.assertEqual(box.labels, many)
        labels = {"a-/._" + "x" * 58: "x" * 255}
        self.assertEqual(box.set_labels(labels), labels)

    def test_env_without_labels(self):
        self.api.features.append("env")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "labels"):
            self.create(labels={"x": "1"})
        self.assertFalse(self.api.boxes)
        box = self.create(env_vars={"CONTENT": "x" * 40000 + "\nnext"})
        self.assertEqual(self.api.boxes[box.id]["env_names"], ["CONTENT"])
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "read them inside the VM"):
            _ = self.client.get(box.id).env

    def test_reserved_names(self):
        self.api.features.append("env")
        for name in ("HOME", "USER", "SHELL", "LOGNAME", "GAARA_URL", "GAARA_ANY"):
            with self.assertRaises(sdk.GaaraValidationError) as caught:
                self.create(env_vars={name: "hidden"})
            self.assertIn(name, str(caught.exception))
            self.assertNotIn("hidden", str(caught.exception))
        self.assertFalse(self.api.boxes)
        self.create(env_vars={"PATH": "/bin"})

    def test_env_limits(self):
        self.api.features.append("env")
        for env in ({"0a": "hidden"}, {"A" * 129: "hidden"}, {"X": "hidden\\bad\0value"},
                    {"A": "ü" * 32768}, {"A": "x" * 32768, "B": "x" * 32767},
                    {f"A{k}": "hidden" for k in range(101)}):
            with self.assertRaises(sdk.GaaraValidationError) as caught:
                self.create(env_vars=env)
            self.assertNotIn("hidden", repr(caught.exception))
        self.assertFalse(self.api.boxes)
        self.create(env_vars={"A": "ü" * 32767 + "x"})
        self.create(env_vars={"A" * 128: "ok"})
        self.create(env_vars={f"A{k}": "ok" for k in range(100)})

    def test_command_env(self):
        box = self.create()
        commands = box._box.commands
        start = commands.start
        seen = []

        def dispatch(argv, *, env=None, **kwargs):
            seen.append((argv[0], env is not None, "A=value" in argv))
            return start(argv, **kwargs)

        with patch.object(commands, "start", dispatch):
            self.api.features.append("env")
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "command_env"):
                box.process.exec("true", env={"A": "value"})
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "command_env"):
                box.process.code_run("1", sdk.CodeRunParams(env={"A": "value"}))
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "command_env"):
                box.process.create_pty_session("term", envs={"A": "value"})
            self.assertEqual(seen, [])
            self.api.features.remove("env")
            self.api.features.append("command_env")
            box.process.exec("true", env={"A": "value"})
            box.process.code_run("print(1)", sdk.CodeRunParams(env={"A": "value"}))
        self.assertEqual(seen, [("sh", True, False), ("python3", True, False)])

    def test_env_refusal_safe(self):
        self.api.features.append("env")
        for message in (sdk._OLD_VM_ENV, "hidden"):
            def refuse(*, env, **kwargs):
                raise sdk.GaaraError("not_supported", message)
            with patch.object(self.client._client, "create", refuse):
                with self.assertRaises(sdk.GaaraSandboxError) as caught:
                    self.create(env_vars={"A": "hidden"})
            self.assertNotIn("hidden", str(caught.exception))
            if message == sdk._OLD_VM_ENV:
                self.assertEqual(str(caught.exception), message)
                self.assertEqual(caught.exception.status_code, 422)


class ShortLifetimeTests(unittest.TestCase):
    def test_slow_create(self):
        self.check_lifetime(busy=False)

    def test_busy_then_success(self):
        self.check_lifetime(busy=True)

    def check_lifetime(self, *, busy):
        with patch.dict(os.environ, GAARA_URL="http://127.0.0.1:1"):
            client = Example(Settings(api_key="fake-test-key"))
        transport = sys.modules[sdk.Gaara.__module__]
        now = 0
        posts, deletes = [], []
        pending = []
        row = dict(id="sbx_short", state="running", size="small", mode="standby",
                   idle_minutes=15, expires_at="2030-04-05T10:05:10Z")

        def advance(seconds):
            nonlocal now
            now += seconds
            if pending and pending[0][0] <= now:
                _, callback = pending.pop()
                callback()

        # Stub below the retry loop, including the Retry-After header.
        def request(method, path, body, headers):
            response.status = 200
            response.getheader.return_value = None
            if path == "/api/config":
                data = dict(features=["modes", "lifetime"], sizes=[dict(size="small", vcpu=2, memory_mb=4096)])
            elif method == "POST":
                posts.append(json.loads(body))
                if busy and len(posts) == 1:
                    response.status = 429
                    response.getheader.return_value = "10"
                    data = dict(code="server_busy")
                else:
                    if not busy:
                        advance(10)
                    data = row
            elif method == "DELETE":
                deletes.append((path, now))
                data = dict(ok=True)
            else:
                data = row
            payload = json.dumps(data).encode()
            response.length = len(payload)
            response.read1.side_effect = [payload, b""]

        with patch.object(client._client, "_connection") as connect, \
                patch.object(sdk.time, "monotonic", lambda: now), patch.object(transport.time, "sleep", advance), \
                patch.object(transport.random, "random", return_value=0), patch.object(sdk.threading, "Timer") as timer:
            conn = connect.return_value
            conn.sock = None
            conn.request.side_effect = request
            response = conn.getresponse.return_value.__enter__.return_value
            box = client.create(sdk.CreateSandboxBaseParams(ttl_minutes=0.1))
            self.assertEqual(now, 10)
            self.assertEqual([p["timeout"] for p in posts], [30, 30] if busy else [30])
            timer.assert_called_once()
            timer.return_value.start.assert_called_once()
            delay, expire = timer.call_args.args
            self.assertEqual(delay, 6)
            pending.append((now + delay, expire))
            advance(5.999)
            self.assertEqual(box.state, "started")
            self.assertFalse(deletes)
            advance(16 - now)
            self.assertFalse(client._short_timers)
            advance(30)
            self.assertEqual(deletes, [("/v1/sandboxes/sbx_short", 16)])


class LifetimeTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.api.features.append("lifetime")
        self.sdk_box = sys.modules[sdk.Gaara.__module__].Sandbox
        self.changes = []

    def enable_changes(self):
        def change(box, **settings):
            self.changes.append(settings)
            row = self.api.boxes[box.id]
            if "timeout" in settings:
                row["expires_at"] = "2030-04-05T10:05:10Z" if settings["timeout"] else None
            if "idle_timeout" in settings:
                row["idle_timeout"] = settings["idle_timeout"]
            box.info = row.copy()
            return box.info
        stub = patch.object(self.sdk_box, "set_lifetime", change, create=True)
        stub.start()
        self.addCleanup(stub.stop)

    def create(self, **fields):
        return self.client.create(sdk.CreateSandboxBaseParams(**fields))

    def test_ephemeral(self):
        for settings in ({"ephemeral": True}, {"auto_delete_interval": 0}):
            for access in ("create", "get", "list"):
                box = self.create(**settings)
                self.assertEqual(self.api.boxes[box.id]["idle_timeout"], 900)
                if access == "get":
                    box = self.client.get(box.id)
                if access == "list":
                    box = next(self.client.list())
                self.assertEqual(box.auto_delete_interval, 0)
                box.stop()
                self.assertEqual(box.state, "deleted")
                self.assertFalse(self.api.boxes)
        self.assertFalse(any(path.endswith("/freeze") for _, path, _ in self.api.calls))

    def test_immediate_stop_recheck(self):
        box = self.create(ephemeral=True)
        self.api.boxes[box.id]["idle_timeout"] = 1200
        box.stop()
        self.assertEqual(box.state, "stopped")

    def test_idle_mapping(self):
        for stop, delete in ((15, 5), (10, 1430)):
            box = self.create(auto_stop_interval=stop, auto_delete_interval=delete)
            self.assertEqual(self.api.boxes[box.id]["idle_timeout"], 60 * (stop + delete))
            self.assertEqual(sdk.Client().get(box.id).auto_delete_interval, delete)
            box.stop()
            self.assertEqual(box.state, "stopped")
            box.start()
            self.assertEqual(self.api.command["command"], ["true"])
        box = self.create(auto_stop_interval=0, auto_delete_interval=-1)
        self.assertNotIn("idle_timeout", self.api.boxes[box.id])

    def test_invalid_limits(self):
        for options in (dict(auto_stop_interval=0, ephemeral=True),
                        dict(auto_stop_interval=0, auto_delete_interval=1),
                        dict(auto_stop_interval=0, auto_delete_interval=0),
                        dict(ttl_minutes=-1), dict(ttl_minutes=True), dict(auto_delete_interval=1.5)):
            with self.assertRaises(sdk.GaaraValidationError):
                self.create(**options)
        for options in (dict(ttl_minutes=1441), dict(auto_delete_interval=1426)):
            with self.assertRaisesRegex(sdk.GaaraValidationError, "24 hours"):
                self.create(**options)
        self.assertFalse(any(method == "POST" for method, _, _ in self.api.calls))

    def test_ttl(self):
        for minutes in (0.5, 120, 1440):
            box = self.create(ttl_minutes=minutes, auto_delete_interval=1)
            row = self.api.boxes[box.id]
            self.assertEqual(row["timeout"], minutes * 60)
            self.assertEqual(row["idle_timeout"], 960)
        box = self.create(ttl_minutes=0)
        self.assertNotIn("timeout", self.api.boxes[box.id])

    def test_short(self):
        with patch.object(sdk.threading, "Timer") as timer:
            box = self.create(ttl_minutes=0.25)
            self.assertEqual(self.api.boxes[box.id]["timeout"], 30)
            delay, callback = timer.call_args.args
            self.assertTrue(14 <= delay <= 15)
            timer.return_value.start.assert_called_once()
            callback()
            self.assertFalse(self.api.boxes)
            self.assertFalse(self.client._short_timers)
            box = self.create(ttl_minutes=0.1)
            self.enable_changes()
            box.set_ttl(10)
            timer.call_args.args[1]()
            self.assertIn(box.id, self.api.boxes)
            timer.return_value.cancel.assert_called()

    def test_missing_confirmation(self):
        self.api.on_create = lambda row: dict(row, idle_timeout=None)
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "idle_timeout"):
            self.create(ephemeral=True)
        self.assertFalse(self.api.boxes)

    def test_changes(self):
        self.enable_changes()
        box = self.create()
        box.set_auto_delete_interval(5)
        self.assertEqual(self.changes[-1], {"idle_timeout": 1200})
        box.set_autostop_interval(20)
        self.assertEqual(self.changes[-1], {"idle_timeout": 1500})
        self.assertEqual(box.auto_delete_interval, 5)
        box.set_autostop_interval(2)
        self.assertEqual(self.changes[-1], {"idle_timeout": 420})
        self.assertEqual(box.auto_stop_interval, 2)
        with self.assertRaises(sdk.GaaraValidationError):
            box.set_autostop_interval(0)
        box.set_ttl(1)
        self.assertEqual(self.changes[-1], {"timeout": 60})
        box.set_ttl(0)
        self.assertEqual(self.changes[-1], {"timeout": None})
        box.set_auto_delete_interval(-1)
        self.assertEqual(self.changes[-1], {"idle_timeout": None})
        box.set_autostop_interval(0)
        self.assertEqual(box.auto_stop_interval, 0)
        self.assertFalse(any(path.endswith("/wake") for _, path, _ in self.api.calls))

    def test_change_disabled(self):
        self.enable_changes()
        box = self.create(auto_delete_interval=1)
        self.api.features.remove("lifetime")
        for call in (box.set_ttl, box.set_auto_delete_interval, box.set_autostop_interval):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "lifetime"):
                call(1)
        self.assertFalse(self.changes)

    def test_rollback(self):
        self.enable_changes()
        box = self.create(auto_delete_interval=5)
        with patch.object(self.sdk_box, "set_mode", side_effect=sdk.GaaraError("invalid_request", "Rejected")):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "Rejected"):
                box.set_autostop_interval(30)
        self.assertEqual(self.changes, [{"idle_timeout": 2100}, {"idle_timeout": 1200}])
        with patch.object(self.sdk_box, "set_lifetime", side_effect=sdk.GaaraError("invalid_request", "Rejected")):
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "Rejected"):
                box.set_autostop_interval(10)
        self.assertEqual(self.api.boxes[box.id]["idle_minutes"], 15)


class SessionTests(unittest.TestCase):
    setUp = Examples.setUp

    def session(self):
        box = self.client.create()
        box.process.create_session("job")
        return box

    def test_session_early_exit(self):
        for reason, hint in (("time_limit", "timed out"), ("vm_deleted", "deleted"),
                             ("stopped", "stopped"), ("vm_paused_no_credit", "credit")):
            self.api.output = (b"partial", b"warning", 1, reason)
            process = self.session().process
            with self.assertRaisesRegex(sdk.GaaraSandboxError, hint):
                process.execute_session_command("job", sdk.SessionExecuteRequest("true"))
            cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("true", run_async=True))
            logs = process.get_session_command_logs("job", cmd.cmd_id)
            self.assertEqual((logs.stdout, logs.stderr), ("partial", "warning"))

    def test_session_async_early_exit(self):
        self.api.output = (b"partial", b"warning", 1, "vm_paused_no_credit")
        process = self.session().process
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("true", run_async=True))
        received = []
        asyncio.run(process.get_session_command_logs_async("job", cmd.cmd_id, received.append, received.append))
        self.assertEqual(received, ["partial", "warning"])

    def test_running_log_snapshot(self):
        process = self.session().process
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("true", run_async=True))
        parts = [dict(stdout=b"x\xcf", stderr=b"", state="running"),
                 dict(stdout=b"\x80", stderr=b"!", state="running")]
        parts.append(dict(stdout=b"", stderr=b"", state="running"))
        with patch.object(process._commands, "attach") as attach:
            handle = attach.return_value
            handle.read.side_effect = parts
            logs = process.get_session_command_logs("job", cmd.cmd_id)
            self.assertEqual(logs.output, "xπ!")
            self.assertEqual([c.kwargs for c in handle.read.call_args_list], [{"wait": 0}] * 3)
            handle.wait.assert_not_called()
            tail = dict(stdout=b"y", stderr=b"!", state="finished", skipped=2)
            handle.wait.return_value = dict(skipped=2, exit_code=1)
            handle.read.side_effect = [tail, tail]
            with self.assertWarnsRegex(UserWarning, "Older command output"):
                self.assertEqual(process.get_session_command_logs("job", cmd.cmd_id).output, "y!")
            output = []
            with self.assertWarnsRegex(UserWarning, "Older command output"):
                asyncio.run(process.get_session_command_logs_async("job", cmd.cmd_id, output.append, output.append))
            self.assertEqual(output, ["y", "!"])

    def test_silent_and_continuous_logs(self):
        process = self.session().process
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("true", run_async=True))
        with patch.object(process._commands, "attach") as attach:
            read = attach.return_value.read
            read.return_value = dict(stdout=b"", stderr=b"", state="running")
            self.assertEqual(process.get_session_command_logs("job", cmd.cmd_id).output, "")
            read.assert_called_once_with(wait=0)
            read.reset_mock()
            self.assertEqual(sdk._LOG_WINDOW, 16 << 20)
            with patch.object(sdk, "_LOG_WINDOW", 16):
                read.side_effect = [dict(stdout=b"abc", stderr=b"d", state="running")] * 4
                self.assertEqual(process.get_session_command_logs("job", cmd.cmd_id).output, "abc" * 4 + "dddd")
                self.assertEqual(read.call_count, 4)
            attach.return_value.wait.assert_not_called()

    def test_session_operations(self):
        box = self.session()
        process = self.client.get(box.id).process
        self.assertEqual(process.get_session("job").session_id, "job")
        self.assertEqual(process.list_sessions()[0].commands, [])
        process.delete_session("job")
        self.assertFalse(box.process.list_sessions())
        with self.assertRaises(sdk.GaaraNotFoundError):
            box.process.get_session("job")

    def test_duplicate(self):
        with self.assertRaises(sdk.GaaraConflictError):
            self.session().process.create_session("job")

    def test_session_command(self):
        process = self.session().process
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("echo Hello"), 120)
        self.assertEqual((cmd.stdout, cmd.exit_code), ("Hello\n", 0))
        info = process.get_session_command("job", cmd.cmd_id)
        self.assertEqual((info.id, info.command, info.exit_code), (cmd.cmd_id, "echo Hello", 0))
        logs = process.get_session_command_logs("job", cmd.cmd_id)
        self.assertEqual(logs.output, "Hello\n")
        with self.assertRaises(sdk.GaaraCommandAlreadyCompletedError):
            process.send_session_command_input("job", cmd.cmd_id, "too late")
        process.delete_session("job")

    def test_session_cwd_and_exports(self):
        process = self.session().process
        with tempfile.TemporaryDirectory() as tmp:
            process._sessions["job"].path = str(Path(tmp) / "state")
            # Execute only this test's fixed shell requests in the temporary directory.
            def run(command):
                process.execute_session_command("job", sdk.SessionExecuteRequest(command))
                return subprocess.run(self.api.command["command"], cwd=tmp, capture_output=True, timeout=5,
                                      check=True, env={"HOME": tmp, "PATH": "/usr/bin:/bin"}).stdout
            run("mkdir sub && cd sub && export MESSAGE='Hello world'")
            run('printf %s "$MESSAGE" > test.txt')
            self.assertEqual(run("cat test.txt"), b"Hello world")
            self.assertEqual(Path(tmp, "state").stat().st_mode & 0o777, 0o700)
            process.delete_session("job")
            subprocess.run(self.api.command["command"], cwd=tmp, timeout=5, check=True)
            self.assertFalse(Path(tmp, "state").exists())

    def test_session_async_logs(self):
        async def run():
            client = sdk.AsyncClient()
            process = (await client.create()).process
            await process.create_session("job")
            cmd = await process.execute_session_command("job", sdk.SessionExecuteRequest("echo Hello", run_async=True))
            self.assertIsNone(cmd.exit_code)
            out, err = [], []
            async def stdout(chunk):
                out.append(chunk)
            await process.get_session_command_logs_async("job", cmd.cmd_id, stdout, err.append)
            self.assertEqual((out, err), (["Hello\n"], []))
            self.assertEqual((await process.get_session_command("job", cmd.cmd_id)).exit_code, 0)
        asyncio.run(run())

    def test_session_ownership(self):
        process = self.session().process
        process.create_session("separate")
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("sleep 1", var_async=True))
        with self.assertRaises(sdk.GaaraProcessNotFoundError):
            process.get_session_command_logs("separate", cmd.cmd_id)
        with self.assertRaises(sdk.GaaraNotFoundError):
            self.client.create().process.get_session("job")

    def test_session_without_input(self):
        process = self.session().process
        cmd = process.execute_session_command("job", sdk.SessionExecuteRequest("read x", run_async=True))
        self.api.features.remove("commands")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "stdin"):
            process.send_session_command_input("job", cmd.cmd_id, "y")

    def test_entrypoint(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "get_entrypoint_session"):
            self.session().process.get_entrypoint_session()


class InputHandle:
    def __init__(self, identifier):
        self.id = identifier
        self.writes = []
        self.stopped = False
        self.reads = 0

    def write(self, data):
        self.writes.append(data)

    def resize(self, cols, rows):
        self.size = (cols, rows)

    def stop(self):
        self.stopped = True

    def read(self):
        self.reads += 1
        if self.reads == 1:
            return dict(stdout=b"OK", stderr=b"", skipped=0, state="finished")

    def wait(self):
        return dict(exit_code=130 if self.stopped else 0, skipped=0)


class InputCommands:
    def __init__(self):
        self.handles = {}

    def start(self, command, timeout=None, *, stdin=False, pty=None, keep_background=None, env=None):
        self.env = env
        self.last = command, stdin, pty
        handle = InputHandle("c" + str(len(self.handles)))
        self.handles[handle.id] = handle
        return handle

    def attach(self, identifier):
        return self.handles[identifier]

    def list(self):
        return [dict(command_id=h.id, state="running") for h in self.handles.values() if not h.stopped]


class TerminalTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.box = self.client.create()
        self.commands = self.box._box.commands = InputCommands()
        self.process = self.box.process

    def test_input(self):
        self.process.create_session("s")
        req = sdk.SessionExecuteRequest("read answer", run_async=True, suppress_input_echo=True)
        job = self.process.execute_session_command("s", req)
        self.assertTrue(self.commands.last[1])
        self.process.send_session_command_input("s", job.cmd_id, "y")
        self.assertEqual(self.commands.handles[job.cmd_id].writes, ["y\n"])

    def test_no_pty_feature(self):
        self.api.features.remove("commands")
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "PTY"):
            self.process.create_pty_session("term")
        self.assertFalse(self.commands.handles)

    def test_create_pty(self):
        self.api.features.append("command_env")
        term = self.process.create_pty_session("term", cwd="/workspace", envs={"TERM": "xterm"},
                                               pty_size=sdk.PtySize(cols=120, rows=30))
        self.assertEqual(self.commands.last[2], (120, 30))
        self.assertNotIn("TERM=xterm", self.commands.last[0])
        self.assertEqual(self.commands.env, {"TERM": "xterm"})
        term.send_input("exit\n")
        data = []
        term.wait(data.append)
        self.assertEqual((data, term.exit_code), ([b"OK"], 0))

    def test_keyboard(self):
        term = self.process.create_pty_session("term")
        with patch.object(sdk.threading.Timer, "start"):
            for char in "abc\n":
                term.send_input(char)
        self.assertEqual(self.commands.handles["c0"].writes, [b"abc\n"])

    def test_session_info(self):
        self.process.create_pty_session("term")
        info = self.process.get_pty_session_info("term")
        self.assertEqual((info.id, info.active, info.cols, info.rows), ("term", True, 80, 24))
        self.assertEqual(self.process.list_pty_sessions(), [info])

    def test_resize(self):
        self.process.create_pty_session("term")
        info = self.process.resize_pty_session("term", sdk.PtySize(cols=210, rows=110))
        self.assertEqual((info.cols, info.rows), (210, 110))
        self.assertEqual(self.commands.handles["c0"].size, (210, 110))

    def test_kill(self):
        self.process.create_pty_session("first")
        self.process.create_pty_session("second")
        self.process.kill_pty_session("first")
        self.assertTrue(self.commands.handles["c0"].stopped)
        self.assertFalse(self.commands.handles["c1"].stopped)

    def test_reconnect(self):
        first = self.process.create_pty_session("term")
        first.disconnect()
        with self.assertRaises(sdk.GaaraSessionEndedError):
            first.send_input("pwd\n")
        other = self.process.connect_pty_session("term")
        other.send_input("pwd\n")
        self.assertEqual(list(other), [b"OK"])
        self.assertEqual(len(self.commands.handles), 1)

    def test_async_pty(self):
        async def run():
            process = sdk.AsyncSandbox(self.box).process
            term = await process.create_pty_session("interactive")
            await term.send_input(b"exit\n")
            data = []
            await term.wait(data.append)
            self.assertEqual((data, term.exit_code), ([b"OK"], 0))
        asyncio.run(run())


class FileTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.box = self.client.create()
        self.fs = self.box.fs
        self.files = self.box._box.files

    def test_entries(self):
        from types import SimpleNamespace
        row = dict(size=5, mode=0o755, owner="a", group="b", modified="2026-01-01")
        folder = SimpleNamespace(type="dir", name="lib", **row)
        file = SimpleNamespace(type="file", name="a.py", **row)
        link = SimpleNamespace(type="link", name="self", **row)
        with patch.object(self.files, "list", side_effect=[[folder, link], [file]]) as ls:
            items = self.fs.list_files(".", 2)
            self.assertEqual([e.name for e in items], ["lib", "self", "a.py"])
            self.assertEqual(ls.call_count, 2)
            self.assertTrue(items[0].is_dir)
            self.assertEqual(items[2].permissions, "755")
        with patch.object(self.files, "stat", return_value=file):
            self.assertEqual(self.fs.get_file_info("lib/a.py").path, "/workspace/lib/a.py")
        with self.assertRaises(sdk.GaaraValidationError):
            self.fs.list_files(".", 0)

    def test_folder(self):
        with patch.object(self.files, "mkdir") as mkdir, patch.object(self.files, "chmod") as chmod:
            self.fs.create_folder("lib", "0755")
            mkdir.assert_called_once_with("lib", parents=True)
            chmod.assert_called_once_with("lib", 0o755)
            with self.assertRaises(sdk.GaaraValidationError):
                self.fs.create_folder("bad", "899")
            self.assertEqual(mkdir.call_count, 1)

    def test_permissions(self):
        with patch.object(self.box._box.commands, "run", return_value={"exit_code": 0}) as run:
            self.fs.set_file_permissions("a; b", owner="user", group="group")
            run.assert_called_once_with(["chown", "-h", "--", "user:group", "a; b"], root=True)
            with self.assertRaises(sdk.GaaraValidationError):
                self.fs.set_file_permissions("file", owner="bad:owner")
        with patch.object(self.files, "chmod") as chmod:
            self.fs.set_file_permissions("file", mode="600")
            chmod.assert_called_once_with("file", 0o600, root=False)

    def test_move_and_delete(self):
        with patch.object(self.files, "move") as move, patch.object(self.files, "remove") as remove:
            self.fs.move_files("source", "destination")
            move.assert_called_once_with("source", "destination", overwrite=True)
            self.fs.delete_file("tree", recursive=True)
            remove.assert_called_once_with("tree", recursive=True)

    def test_query_timeout(self):
        with patch.object(self.box.process, "_run", return_value=sdk.ExecuteResponse(0, "[]", None)) as run:
            self.fs.find_files("src", "word")
            self.assertEqual(run.call_args.args[1], 300)
            self.fs.search_files("src", "*", request_timeout=2.2)
            self.assertEqual(run.call_args.args[1], 3)

    def test_content_methods(self):
        def local(argv, timeout):
            self.assertEqual(argv[:4], ["python3", "-ISB", "-c", sdk._FILE_QUERY])
            data = subprocess.run([sys.executable, *argv[1:]], capture_output=True, text=True)
            return sdk.ExecuteResponse(data.returncode, data.stdout, None)
        with tempfile.TemporaryDirectory() as folder, patch.object(self.box.process, "_run", local):
            p = Path(folder) / "a b;*.py"
            p.write_text("a\nx$(date)\n")
            self.assertEqual(self.fs.search_files(folder, "*.py").files, [str(p)])
            self.assertEqual(self.fs.find_files(folder, "$(date)"), [sdk.Match(str(p), 2, "x$(date)")])
            p.chmod(0o640)
            before = p.stat()
            self.assertTrue(self.fs.replace_in_files([str(p)], "$(date)", "done")[0].success)
            self.assertEqual(p.read_text(), "a\nxdone\n")
            after = p.stat()
            self.assertNotEqual(before.st_ino, after.st_ino)
            self.assertEqual((before.st_uid, before.st_gid, before.st_mode),
                             (after.st_uid, after.st_gid, after.st_mode))

    def test_failed_swap(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "data"
            p.write_text("original")
            with patch.object(sys, "argv", ["query", "replace", "original", "changed", str(p)]), \
                    patch.object(os, "fsync", side_effect=OSError("full")), patch("builtins.print") as output:
                exec(sdk._FILE_QUERY, {})
                self.assertFalse(json.loads(output.call_args.args[0])[0]["success"])
            self.assertEqual(p.read_text(), "original")
            self.assertEqual(list(Path(folder).iterdir()), [p])

    def test_streams(self):
        import io
        data = b"ab" * 40000
        sent, received = [], []
        self.fs.upload_file_stream(io.BytesIO(data), "x", on_progress=sent.append)
        self.assertEqual(sent[-1].bytes_sent, len(data))
        self.assertEqual(b"".join(self.fs.download_file_stream("x", on_progress=received.append)), data)
        self.assertEqual(received[-1].bytes_received, len(data))
        self.assertEqual(received[-1].total_bytes, len(data))

    def test_cancel_stream(self):
        cancel = threading.Event()
        self.fs.upload_file(b"x" * 70000, "x")
        with patch.object(self.files, "download", wraps=self.files.download) as download:
            stream = self.fs.download_file_stream("x", cancel_event=cancel)
            next(stream)
            path = download.call_args.args[1]
            cancel.set()
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "cancelled"):
                next(stream)
            self.assertFalse(path.parent.exists())
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "cancelled"):
                self.fs.upload_file_stream(b"partial", "x", cancel_event=cancel)

    def test_async_stream(self):
        async def run():
            fs = sdk.AsyncSandbox(self.box).fs
            await fs.upload_file_stream(b"hello", "x")
            self.assertEqual([chunk async for chunk in fs.download_file_stream("x")], [b"hello"])
        asyncio.run(run())

class GitTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.box = self.client.create()
        self.git = self.box.git

    def test_no_network(self):
        for state in (False, None):
            self.box._box.info["internet"] = state
            for op in (lambda: self.git.clone("https://example.org/repo", "src"),
                       lambda: self.git.pull("src"), lambda: self.git.push("src"),
                       lambda: self.git.remote_add("src", "origin", "https://example.org/repo", fetch=True)):
                with self.assertRaisesRegex(sdk.GaaraSandboxError, "no internet access"):
                    op()
        self.assertIsNone(self.api.command)

    def test_no_credentials(self):
        self.box._box.info["internet"] = True
        for op in (lambda: self.git.clone("https://example.org/repo", "src", password="test-token"),
                   lambda: self.git.clone("https://test-token@example.org/repo", "src"),
                   lambda: self.git.clone("https://example.org/repo?token=test-token", "src"),
                   lambda: self.git.set_config("credential.helper", "test-token"),
                   lambda: self.git.pull("src", username="test-token"),
                   lambda: self.git.push("src", remote="https://test-token@example.org/repo"),
                   lambda: self.git.dangerously_authenticate("a", "test-token")):
            with self.assertRaises(sdk.GaaraSandboxError) as caught:
                op()
            self.assertNotIn("test-token", repr(caught.exception))
        self.assertIsNone(self.api.command)

    def test_network(self):
        self.box._box.info["internet"] = True
        with patch.object(self.box.process, "_run", return_value=sdk.ExecuteResponse(0, "", None)) as run:
            self.git.clone("https://example.org/repo", "src; x", "main", depth=2)
            self.assertEqual(run.call_args.args[0][2:], ["git", "clone", "--branch", "main", "--depth", "2",
                                                     "--", "https://example.org/repo", "src; x"])
            self.git.pull("src", branch="main")
            self.assertEqual(run.call_args.args[0][2:], ["git", "pull", "origin", "main"])
            self.git.push("src", set_upstream=True)
            self.assertEqual(run.call_args.args[0][2:], ["git", "push", "--set-upstream", "origin", "HEAD"])

    def test_local_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            def local(argv, timeout, cwd=None, env=None):
                self.assertEqual(argv[:3], ["env", "GIT_TERMINAL_PROMPT=0", "git"])
                data = subprocess.run(argv, capture_output=True, cwd=cwd or tmp,
                                      env=dict(PATH=os.environ["PATH"], HOME=tmp, GIT_CONFIG_NOSYSTEM="1",
                                               LC_ALL="C", **(env or {})))
                return sdk.ExecuteResponse(data.returncode, data.stdout.decode(), None)
            with patch.object(self.box.process, "_run", local):
                self.git.init(tmp, initial_branch="main")
                path = Path(tmp) / "one file"
                path.write_text("first")
                self.git.add(tmp, [path.name])
                self.assertEqual(self.git.status(tmp).file_status[0].name, path.name)
                commit = self.git.commit(tmp, "test", "Tester", "a@example.org")
                self.assertGreaterEqual(len(commit.sha), 40)
                self.git.create_branch(tmp, "work")
                self.git.checkout_branch(tmp, "work")
                self.assertEqual(self.git.status(tmp).current_branch, "work")
                self.assertEqual(self.git.branches(tmp).branches, ["main", "work"])
                self.git.checkout_branch(tmp, "main")
                self.git.delete_branch(tmp, "work")
                self.git.configure_user("Test", "a@example.org", "local", tmp)
                self.assertEqual(self.git.get_config("user.name", "local", tmp), "Test")
                path.write_text("other")
                self.git.add(tmp, [path.name])
                self.git.reset(tmp, files=[path.name])
                self.git.restore(tmp, [path.name])
                self.assertEqual(path.read_text(), "first")
                self.git.remote_add(tmp, "origin", "https://example.org/repo")
                self.assertEqual(self.git.remotes(tmp).remotes[0].url, "https://example.org/repo")

    def test_git_auth_request(self):
        self.box._box.info["internet"] = True
        url = "https://example.org:8443/project"
        token = "one/command+only!"
        with self.assertRaisesRegex(Failure, "command_env"):
            self.git.push("src", password=token)
        self.assertIsNone(self.api.command)
        self.api.features.append("command_env")
        self.git.clone(url, "src", password=token)
        self.api.output = ((url + "\n").encode(), b"", 0, "exited")
        self.git.push("src", "writer", token, "main", "other")
        self.git.pull("src", "reader", token)
        bodies = [body for method, path, body in self.api.calls if path.endswith("/commands") and method == "POST"]
        self.assertEqual(len(bodies), 5)
        self.assertEqual(bodies[1]["command"][-5:], ["remote", "get-url", "--push", "--all", "other"])
        self.assertEqual(bodies[3]["command"][-3:], ["remote", "get-url", "origin"])
        for index, user in ((0, "git"), (2, "writer"), (4, "reader")):
            env = bodies[index]["env"]
            self.assertEqual(env["CPU_GIT_USER"], user)
            self.assertEqual(env["CPU_GIT_HOST"], "example.org:8443")
            self.assertEqual(env["GIT_TRACE_REDACT"], "1")
            self.assertTrue(env.pop("CPU_GIT_PASSWORD") == token)
        self.assertFalse(token in repr((self.api.calls, self.git, self.box)))

    def test_git_auth_validation(self):
        self.box._box.info["internet"] = True
        self.api.features.append("command_env")
        for invalid in ("", "a\0", "a\r", "a\n"):
            for user, password in ((invalid, "p"), ("u", invalid), ("u", None)):
                with self.assertRaises(sdk.GaaraValidationError):
                    self.git.pull("src", user, password)
        with self.assertRaisesRegex(Failure, "Pass username and password"):
            self.git.clone("https://user:pass@example.org/r", "src")
        self.assertIsNone(self.api.command)
        for url in ("http://example.org", "ssh://example.org", "https://example.org:bad/r",
                    "https://a%40b/r", "https://a/r\nhttps://b/r", "https://a/r?key=1"):
            self.api.output = (url.encode(), b"", 0, "exited")
            with self.assertRaises(Failure):
                self.git.push("src", password="test-token")
        self.assertFalse("test-token" in repr(self.api.calls))

    def test_git_transport_refusal(self):
        self.box._box.info["internet"] = True
        self.api.features.append("command_env")
        with patch.object(self.box._box.commands, "start", side_effect=sdk.GaaraError("invalid_request", "test-token")):
            with self.assertRaises(Failure) as caught:
                self.git.clone("https://example.org/repo", "src", password="test-token")
        self.assertFalse("test-token" in str(caught.exception) + repr(caught.exception))

    def test_git_helper_in_local_git(self):
        self.box._box.info["internet"] = True
        self.api.features.append("command_env")
        token = "test/%+ $()"
        self.git.clone("https://example.org:8443/repo", "src", password=token)
        argv = self.api.command["command"]
        self.assertEqual(argv[:6], ["env", "GIT_TERMINAL_PROMPT=0", "git", "-c", "credential.helper=", "-c"])
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(PATH=os.environ["PATH"], HOME=tmp, GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull, **self.api.command["env"])
            def credential(action, data):
                return subprocess.run([*argv[:3], "-c", "credential.helper=store", *argv[3:7],
                                       "credential", action], cwd=tmp, env=env, input=data, timeout=5,
                                      capture_output=True, text=True)
            host = "example.org:8443"
            result = credential("fill", f"protocol=https\nhost={host}\n\n")
            self.assertEqual(result.returncode, 0)
            self.assertTrue("username=git\npassword=" + token + "\n" in result.stdout)
            for protocol, other in (("http", host), ("https", "redirect.example.org:8443"),
                                    ("https", "example.org:443"), ("https", "example.org")):
                bad = credential("fill", f"protocol={protocol}\nhost={other}\n\n")
                self.assertNotEqual(bad.returncode, 0)
                self.assertFalse(token in bad.stdout + bad.stderr)
            approved = credential("approve", result.stdout)
            self.assertEqual(approved.returncode, 0)
            self.assertFalse(approved.stdout or approved.stderr or list(Path(tmp).iterdir()))

    def test_git_async_debug_and_diagnostics(self):
        import traceback
        from urllib.parse import quote
        self.box._box.info["internet"] = True
        self.api.features.append("command_env")
        password = "t+/ok!en"
        forms = [password, quote(password, safe=""), quote(password), "t%2b%2fok%21en",
                 base64.b64encode(("u:" + password).encode()).decode()]
        async def attempt():
            asyncio.get_running_loop().slow_callback_duration = 0
            git = sdk.AsyncSandbox(self.box).git
            url = "https://example.org/r"
            self.api.output = (url.encode(), b"", 0, "exited")
            await git.push("src", "u", password)
            await git.pull("src", "u", password)
            self.api.output = (b"", ("denied " + " ".join(forms)).encode(), 128, "exited")
            try:
                await git.clone(url, "src", username="u", password=password)
            except Failure as error:
                self.assertIn("denied", str(error))
                return repr(error) + str(error) + traceback.format_exc() + repr(git)
            self.fail("Expected authentication failure")
        with self.assertLogs("asyncio", level="DEBUG") as logs:
            detail = asyncio.run(attempt(), debug=True)
        self.assertFalse(any(value in detail + str(logs.output) for value in forms))

    def test_git_timeout_and_message(self):
        detail = "x" * 1100 + " https://me:test-token@example.org/project?token=test-token branch not found"
        with patch.object(self.box.process, "_run", return_value=sdk.ExecuteResponse(1, "", None, detail)) as run:
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "branch not found") as caught:
                self.git.status("src", request_timeout=1.1)
            self.assertEqual(run.call_args.args[1], 2)
            self.assertNotIn("test-token", str(caught.exception))
            self.assertLess(len(str(caught.exception)), 1070)
            self.assertNotIn("me:", str(caught.exception))
            with self.assertRaises(sdk.GaaraSandboxError):
                self.git.status("src")
            self.assertEqual(run.call_args.args[1], 1800)

    def test_status_counts(self):
        self.api.output = (b"## main...origin/main [ahead 2, behind 1]\0R  new\0old\0", b"", 0, "exited")
        status = self.git.status("src")
        self.assertEqual((status.ahead, status.behind, status.branch_published), (2, 1, True))
        self.assertEqual(status.file_status[0].extra, "old")

class DesktopTests(unittest.TestCase):
    def setUp(self):
        Examples.setUp(self)
        self.box = self.client.create()
        self.ui = self.box.computer_use
        from types import SimpleNamespace
        self.picture = SimpleNamespace(width=1280, height=720, screen_width=1280, screen_height=720,
                                       data=b"pixels", format="png")
        self.desktop = self.box._box.desktop

    def test_stop_warns(self):
        with self.assertWarnsRegex(UserWarning, "no extra charge"):
            self.assertIn("stays available", self.ui.stop().message)

    def test_missing_feature(self):
        with self.assertRaisesRegex(sdk.GaaraSandboxError, "desktop"):
            self.ui.start()

    def test_mouse(self):
        with patch.object(self.desktop, "screenshot", return_value=self.picture), \
                patch.object(self.desktop, "move") as move, patch.object(self.desktop, "double_click") as click, \
                patch.object(self.desktop, "drag") as drag, patch.object(self.desktop, "scroll") as scroll:
            self.assertEqual(self.ui.mouse.move(100, 200).x, 100)
            move.assert_called_once_with(self.picture, 100, 200)
            self.ui.mouse.click(120, 10, "right", clicks=2)
            click.assert_called_once_with(self.picture, 120, 10, "right")
            self.ui.mouse.drag(1, 2, 3, 4)
            drag.assert_called_once_with(self.picture, (1, 2), (3, 4))
            self.assertTrue(self.ui.mouse.scroll(10, 20, "up", 3))
            scroll.assert_called_once_with(self.picture, 10, 20, 0, -3)
            self.picture.screen_width = 2560
            with self.assertRaisesRegex(sdk.GaaraSandboxError, "scaled"):
                self.ui.mouse.move(1, 1)
            self.assertEqual(move.call_count, 1)

    def test_keyboard(self):
        with patch.object(self.desktop, "key") as key, patch.object(self.desktop, "type") as send:
            self.ui.keyboard.press("l", ["ctrl"])
            key.assert_called_once_with("ctrl+l")
            self.ui.keyboard.type("hello")
            send.assert_called_once_with("hello")
            asyncio.run(sdk.AsyncSandbox(self.box).computer_use.keyboard.hotkey("ctrl+s"))
            key.assert_called_with("ctrl+s")

    def test_typing_delay_keeps_line_endings(self):
        for text, steps in (("a\r\nb", ["a", "\r\n", "b"]), ("\n\r\U0001f600\r\n\n", ["\n", "\r", "\U0001f600", "\r\n", "\n"]),
                            ("", [])):
            with patch.object(self.desktop, "type") as send, patch.object(sdk.time, "sleep") as sleep:
                self.ui.keyboard.type(text, 20)
                self.assertEqual([call.args[0] for call in send.call_args_list], steps)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.02] * (len(steps) - 1))

    def test_screenshot(self):
        with patch.object(self.desktop, "screenshot", return_value=self.picture):
            self.assertTrue(self.ui.start().message)
            self.assertEqual(self.ui.get_status().status, "active")
            other = self.client.get(self.box.id).computer_use
            with patch.object(other._desktop, "screenshot", return_value=self.picture):
                self.assertEqual(other.get_status().status, "active")
            with patch.object(self.desktop, "screenshot", side_effect=sdk.GaaraError("not_ready", "offline")):
                with self.assertRaises(sdk.GaaraSandboxError):
                    self.ui.get_status()
            result = self.ui.screenshot.take_full_screen()
            self.assertEqual(base64.b64decode(result.screenshot), b"pixels")
            self.assertEqual(self.ui.display.get_info().primary_display.width, 1280)
            self.assertNotIn(result.screenshot, repr(result))
        with patch.object(self.desktop, "windows", return_value=dict(windows=["editor"])):
            self.assertEqual(self.ui.display.get_windows().windows[0].title, "editor")

    def test_unavailable(self):
        for call in (lambda: self.ui.get_status(), lambda: self.ui.mouse.down(),
                     lambda: self.ui.screenshot.take_full_screen(True),
                     lambda: self.ui.recording.start(), lambda: self.ui.keyboard.up("a")):
            with self.assertRaises(sdk.GaaraSandboxError):
                call()

if __name__ == "__main__":
    unittest.main()
