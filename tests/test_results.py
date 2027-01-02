"""What both packages say when a command has no result, and what they send and check for the sign-in inside a sandbox."""
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh import Gaara, GaaraError, __version__
from gaara_sh.cpu import Client

KEY = "fake-results-key"
SIZE = dict(size="small", vcpu=2, memory_mb=4096, disk_gb=40)
CONFIG = dict(engine=True, sizes=[SIZE], size="small", features=[
    "commands", "command_env", "env", "modes", "snapshot", "fork", "lifetime"])
SNAPSHOT = dict(id="snap_1", name="base", source_id="sbx_source", source_name="source",
                size="small", disk_gb=40, created_at="2026-12-28T12:00:00Z", bytes_used=5, internet=False)
LOST = ("The command ran, but its output couldn't be delivered. It may be too large or not plain text. "
        "Write it to a file and download the file.")
UNKNOWN = "The command may have run, but its result is unknown. Check the sandbox before you run it again."
CUT = "The command was cut off, and its result is unknown. Check the sandbox before you run it again."
LATER = "The command ran or may still be running, but its output isn't available yet."
CHANGED = "The sandbox may have changed. Check the destination before retrying."
SILENT = "The answer from the sandbox didn't arrive. Try again in a moment."
GENERIC = "Gaara returned an unexpected response."
NO_CREDIT = "The command stopped because your sandbox ran out of credit. Choose a plan and run a new command."
RETIRED = dict(code="vm_paused_no_credit", trial=True, plans=True, ways=["upgrade"])
# How the server answers a command in the sandbox of that name.
ANSWERS = dict(
    lost=(409, dict(code="output_lost", error="Private " + KEY, retryable=False)),
    unknown=(409, dict(code="outcome_unknown", error="Private " + KEY, retryable=False)),
    later=(503, dict(code="not_ready", error="No room for this output right now.", retry_after=999)),
    new=(400, dict(code="future_code", error="Please wait.")),
    bad=(500, dict(code="Bad-Code", error="Private")),
    secret=(409, dict(code="outcome_unknown", command_id="job." + KEY)),
    credit=(402, dict(code="no_credit", command_id=None)),
    refused=(400, dict(code="future_code", error="Please wait.", command_id=None)),
    retired=(409, dict(RETIRED, error="Upgrade your plan.")),
    repeats=(409, dict(RETIRED, error="The command stopped because of blue.")),
)
# How a command ends in the sandbox of that name.
ENDS = dict(
    moved=dict(end_reason="moved", exit_code=0),
    silent=dict(end_reason=None, exit_code=None),
    half=dict(end_reason="exited"),
    reset=dict(end_reason="host_gone", next_stdout=0),
)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, value, status=200):
        content = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def box(self, name, **more):
        return {**SIZE, "id": "sbx_" + name, "name": name, "state": "running", "mode": "standby", "idle_minutes": 5,
                "internet": False, **more}

    def handle_call(self):
        s, path = self.server, urlsplit(self.path).path
        s.clients.add(self.headers.get("Gaara-Client"))
        if path.startswith("/v1/sandboxes/sbx_early") and self.command == "PUT":
            self.close_connection = True
            return s.early(self)
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw) if raw and self.command == "POST" else {}
        if path == "/api/config":
            return self.reply(*s.config(s.new) if s.new else (CONFIG,))
        if path.startswith("/v1/snapshots/"):
            return self.reply(SNAPSHOT)
        if path == "/v1/sandboxes" or path.endswith("/fork"):
            s.made.append(body)
            s.new = body["name"]
            more = dict(forked_from="sbx_source") if path.endswith("/fork") else {}
            if "from_snapshot" in body:
                more.update(from_snapshot_id="snap_1")
            return self.reply(self.box(body["name"], **{**more, **s.signed(body["name"], True)}), 201)
        name, _, rest = path.removeprefix("/v1/sandboxes/sbx_").partition("/")
        if name == "source":
            s.new = None  # The next case begins. It may read the settings before it creates anything.
        if not rest:
            if self.command == "DELETE":
                s.deleted.append(name)
                return self.reply(dict(ok=True, deletion="waiting", message="Its server doesn't answer."))
            return self.reply(self.box(name, **s.signed(name, False)))
        if rest == "files/raw":
            return self.reply(dict(written=True, bytes=len(raw)))
        if rest.endswith("/stop"):
            raise AssertionError("A command that is over was stopped.")
        if self.command == "POST":
            command = body["command_id"]
            s.sent.setdefault(name, []).append(command)
            tool = body["command"][4] if body["command"][:3] == ["python3", "-ISB", "-c"] and len(body["command"]) > 5 else None
            if tool:
                s.tools.setdefault(name, []).append(tool)
            if name == "again" and len(s.sent[name]) < 3:
                if len(s.sent[name]) == 1:
                    self.close_connection = True
                    return None  # The command runs, but its answer is lost on the way.
                return self.reply(dict(code="not_ready", command_id=command, retry_after=0.05), 503)
            if rest == "commands" and (name in ENDS or name == "input"):
                return self.reply(dict(command_id=command, state="running", user="gaara"), 202)
            if name == "again" or tool == "clean" or name == "put" and tool == "prepare":
                return self.reply(dict(command_id=command, exit_code=0, stdout='{"result":true}', stderr="", user="gaara"))
            status, answer = ANSWERS["unknown" if name in ("put", "input") else name]
            return self.reply({"command_id": command, **answer}, status)
        assert rest.startswith("commands/")
        if name not in ENDS:
            status, answer = ANSWERS[name]
            return self.reply({"command_id": "job.1", **answer}, status)
        s.reads.append(name)
        return self.reply({"state": "finished", "user": "gaara", "stdout": "YWJj", "stderr": "", "next_stdout": 3,
                           "next_stderr": 0, "skipped": 0, **ENDS[name]})

    do_GET = do_POST = do_PUT = do_DELETE = handle_call


def python_cases(cases):
    client, cpu = Gaara(), Client()
    env = {"COLOR": "blue"}

    def box(name):
        return client.get("sbx_" + name)

    def read(job):
        first = job.read()
        job.stop()  # The command is over, so this sends nothing.
        try:
            job.read()
        except GaaraError as error:
            assert error.code == "outcome_unknown"
        try:
            return job.wait()
        except GaaraError as error:
            error.output = first["stdout"].decode()
            raise

    def download(name):
        with tempfile.TemporaryDirectory() as folder:
            return box(name).files.download("a", os.path.join(folder, "a"))

    def upload(name):
        with tempfile.TemporaryFile() as source:
            source.write(b"abc")
            source.seek(0)
            return box(name).files.upload(source, "a")

    calls = dict(
        run=lambda name: box(name).run("id"),
        run_env=lambda name: box(name).run("id", env=env),
        run_root=lambda name: box(name).run("id", root=True),
        start=lambda name: box(name).commands.start("id"),
        start_env=lambda name: box(name).commands.start("id", env=env),
        start_input=lambda name: box(name).commands.start("id", stdin=True, env=env),
        read=lambda name: read(box(name).commands.start("id")),
        attach=lambda name: read(box(name).commands.attach("job.1")),
        write=lambda name: box(name).commands.start("id", stdin=True).write("x"),
        list=lambda name: box(name).files.list(),
        mkdir=lambda name: box(name).files.mkdir("a"),
        remove=lambda name: box(name).files.remove("a"),
        upload=upload, download=download,
        read_bytes=lambda name: box(name).files.read_bytes("a"),
        delete=lambda name: box(name).delete(),
        cpu=lambda name: cpu.get("sbx_" + name).process.exec("id"),
        cpu_env=lambda name: cpu.get("sbx_" + name).process.exec("id", env=env),
        create=lambda name, value: box("source") and client.create(name, gaara_sign_in=value),
        restore=lambda name, value: box("source") and client.create(name, gaara_sign_in=value, from_snapshot="base"),
        fork=lambda name, value: box("source").fork(name, gaara_sign_in=value),
    )
    results = []
    for call, *args in cases:
        try:
            value = calls[call](*[None if x == "nothing" else x for x in args])
            results.append(dict(value=value.id, sign_in=value.info.get("gaara_sign_in")) if hasattr(value, "info") else
                           dict(value=value))
        except GaaraError as error:
            assert KEY not in str(error) + repr(error.__cause__)
            results.append(dict(type=type(error).__name__, code=error.code, message=error.message,
                                command_id=error.command_id, sandbox_id=error.sandbox_id,
                                output=getattr(error, "output", None)))
    return results


class Results(unittest.TestCase):
    def setUp(self):
        self.server = s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        s.daemon_threads = True
        thread = threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(s.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(s.shutdown)
        self.url = f"http://127.0.0.1:{s.server_port}"
        self.clear()

    def clear(self):
        s = self.server
        s.sent, s.tools, s.reads, s.made, s.deleted = {}, {}, [], [], []
        s.clients, s.new = set(), None
        s.signed = lambda name, made: {}
        s.config = lambda name: (CONFIG,)  # What the settings say after the sandbox of that name was made.

    def both(self, cases, check):
        for language in ("python", "javascript"):
            self.clear()
            with self.subTest(language=language), tempfile.TemporaryDirectory() as home:
                yes = dict(HOME=home, GAARA_URL=self.url, GAARA_API_KEY=KEY)
                for name in ("signed", "config"):
                    if hasattr(self, name):
                        setattr(self.server, name, getattr(self, name))
                if language == "python":
                    with patch.dict(os.environ, yes):
                        results = python_cases(cases)
                else:
                    out = subprocess.run([shutil.which("node"), ROOT / "tests/results-fixture.mjs", json.dumps(cases)],
                                         env=yes, capture_output=True, text=True, timeout=60)
                    self.assertEqual((out.returncode, out.stderr), (0, ""))
                    self.assertNotIn(KEY, out.stdout)
                    results = json.loads(out.stdout)
                self.assertEqual(len(results), len(cases))
                self.assertLessEqual(self.server.clients, {dict(python="python", javascript="typescript")[language]})
                check(language, results)

    def errors(self, cases):
        """Each case is a call, a sandbox, a code, one sentence or one for each language, and more to compare."""
        def check(language, results):
            for (call, name, code, words, *more), result in zip(cases, results):
                with self.subTest(call=call, name=name):
                    if isinstance(words, dict):
                        words = words[language]
                    self.assertEqual((result.get("code"), result.get("message")), (code, words), result)
                    more = dict(more[0]) if more else {}
                    expected = more.pop("command_id", None) or self.server.sent[name]
                    self.assertIn(result["command_id"], expected)
                    self.assertLessEqual(more.items(), result.items())
        self.both([case[:2] for case in cases], check)

    def test_commands_without_a_result(self):
        self.errors([
            *((call, *row) for call in ("run", "run_env", "start", "start_env") for row in (
                ("lost", "output_lost", LOST), ("unknown", "outcome_unknown", UNKNOWN), ("later", "not_ready", LATER),
                ("secret", "outcome_unknown", UNKNOWN))),
            ("run_root", "unknown", "outcome_unknown", UNKNOWN),
            ("run", "new", "future_code", "Please wait."),
            ("run", "bad", "server_error", GENERIC),
            ("start", "bad", "server_error", GENERIC),
            ("attach", "lost", "output_lost", LOST, dict(command_id=["job.1"])),
            # Nothing ran here, so there is no command to look at.
            ("run", "credit", "no_credit", "Gaara could not complete the request.", dict(command_id=[None])),
            ("run", "refused", "future_code", "Please wait.", dict(command_id=[None])),
        ])

    def test_credit_errors_with_variables_ignore_old_billing_fields(self):
        self.errors([(call, name, "vm_paused_no_credit", words)
                     for call, words in (("run_env", NO_CREDIT), ("start_env", NO_CREDIT), ("start_input", NO_CREDIT),
                                         ("cpu_env", UNKNOWN))
                     for name in ("retired", "repeats")])

    def test_the_same_command_gives_its_result_later(self):
        def check(_, results):
            self.assertEqual(results[0]["value"]["stdout"], '{"result":true}')
            self.assertEqual((len(self.server.sent["again"]), len(set(self.server.sent["again"]))), (3, 1))
        self.both([("run", "again")], check)

    def test_ends_that_the_package_does_not_know(self):
        def check(_, results):
            for name, result in zip(ENDS, results):
                with self.subTest(name=name):
                    self.assertEqual((result["code"], result["message"], result["output"]), ("outcome_unknown", CUT, "abc"))
                    self.assertIn(result["command_id"], self.server.sent[name])
            self.assertEqual(self.server.reads, list(ENDS))  # Nothing is asked again.
        self.both([("read", name) for name in ENDS], check)

    def test_file_tools(self):
        def check(_, results):
            self.assertEqual([(r["code"], r["message"]) for r in results], [
                ("output_lost", SILENT), ("outcome_unknown", CHANGED), ("output_lost", CHANGED), ("not_ready", CHANGED),
                ("outcome_unknown", CHANGED), ("output_lost", SILENT), ("outcome_unknown", SILENT), ("output_lost", SILENT)])
            for (_, name), result in zip(cases, results):
                self.assertIn(result["command_id"], self.server.sent[name])
            tools = self.server.tools
            self.assertEqual(tools["put"], ["prepare", "put", "clean"])
            # The helper may have made its folder in all of these.
            self.assertEqual(tools["lost"][-4:], ["prepare", "clean", "read", "clean"])
            self.assertEqual(tools["unknown"], ["mkdir", "read", "clean"])
        cases = [("list", "lost"), ("mkdir", "unknown"), ("remove", "lost"), ("mkdir", "later"),
                 ("upload", "put"), ("upload", "lost"), ("read_bytes", "unknown"), ("read_bytes", "lost")]
        self.both(cases, check)

    def test_input(self):
        def check(_, results):
            self.assertEqual((results[0]["code"], results[0]["message"]),
                             ("outcome_unknown", "Could not confirm the command input. It may have arrived."))
        self.both([("write", "input")], check)

    def test_cpu_classes(self):
        plain = dict(type="GaaraSandboxError")
        refused = dict(python="Gaara could not start the command.", javascript="Gaara refused the command or environment.")
        self.errors([
            *((call, *row) for call in ("cpu", "cpu_env") for row in (
                ("lost", "output_lost", LOST, plain), ("unknown", "outcome_unknown", UNKNOWN, plain),
                ("later", "not_ready", UNKNOWN), ("bad", "server_error", UNKNOWN),
                ("moved", "outcome_unknown", dict(python=CUT, javascript=UNKNOWN), plain),
                ("credit", "no_credit", "The account has insufficient credit.", dict(command_id=[None])))),
            ("cpu", "new", "future_code", UNKNOWN, plain), ("cpu", "refused", "future_code", refused, dict(command_id=[None])),
            # With variables nothing that the server says is used, so its code isn't either.
            ("cpu_env", "new", "server_error", UNKNOWN),
            ("cpu_env", "refused", "server_error", "The sandbox could not run the command.", dict(command_id=[None])),
        ])

    def test_delete_passes_on_that_it_waits(self):
        def check(_, results):
            self.assertEqual(results, [dict(value=dict(ok=True, deletion="waiting", message="Its server doesn't answer."))])
        self.both([("delete", "x")], check)

    def test_sign_in_is_sent_only_to_turn_it_off(self):
        def check(_, results):
            # True can be answered with false. The sandbox works, so that is no error.
            self.assertEqual(results, [dict(value="sbx_yes", sign_in=False)] * 9)
            self.assertEqual([body.get("gaara_sign_in", "nothing") for body in self.server.made],
                             [False, "nothing", "nothing"] * 3)
            self.assertEqual(self.server.deleted, [])
        self.signed = lambda name, made: dict(gaara_sign_in=False)
        self.config = lambda name: (dict(code="forbidden"), 403)  # A clear answer needs no second question.
        self.both([(call, "yes", value) for call in ("create", "restore", "fork") for value in (False, True, "nothing")], check)

    def test_a_sandbox_that_may_be_signed_in_is_deleted(self):
        def check(language, results):
            field = dict(python="gaara_sign_in=False", javascript="gaaraSignIn: false")[language]
            words = f"The server didn't confirm {field}. The new sandbox was deleted."
            for (call, name, _), result in zip(cases, results):
                with self.subTest(call=call, name=name):
                    self.assertEqual((result.get("code"), result.get("message"), result.get("sandbox_id")),
                                     ("not_supported", words, "sbx_" + name))
            self.assertEqual(self.server.deleted, [name for _, name, _ in cases])

        def signed(name, made):
            if name == "late":
                # A copy says each time where it comes from. Else nobody knows whether it may be deleted.
                return (dict(gaara_sign_in=False, state="starting") if made else
                        dict(gaara_sign_in=True, forked_from="sbx_source"))
            return dict(on=dict(gaara_sign_in=True), empty=dict(gaara_sign_in=None)).get(name, {})

        def config(name):
            if name == "refused":
                return dict(code="forbidden"), 403
            if name in ("silent", "strange"):
                return {**CONFIG, "features": [*CONFIG["features"], "self-key"] if name == "silent" else "none"},
            return CONFIG,
        self.signed, self.config = signed, config
        cases = [(call, name, False) for call in ("create", "restore", "fork")
                 for name in ("on", "empty", "late", "silent", "strange", "refused")]
        self.both(cases, check)

    def test_a_server_that_signs_nobody_in(self):
        def check(_, results):
            self.assertEqual([r.get("value") for r in results], ["sbx_" + name for _, name, _ in cases], results)
            self.assertEqual([body.get("gaara_sign_in") for body in self.server.made], [False] * len(cases))
            self.assertEqual(self.server.deleted, [])

        def signed(name, made):
            return dict(state="starting") if name == "slow" and made else dict(forked_from="sbx_source")
        self.signed = signed
        cases = [(call, name, False) for call in ("create", "restore", "fork") for name in ("plain", "slow")]
        self.both(cases, check)

    def test_sign_in_takes_true_or_false(self):
        def check(_, results):
            self.assertEqual([r.get("code") for r in results], ["invalid_request"] * 6)
            self.assertEqual(self.server.made, [])
        self.both([(call, "x", value) for call in ("create", "restore", "fork") for value in ("false", 0)], check)


class Release(unittest.TestCase):
    def test_both_packages_have_one_number(self):
        project = (ROOT / "python/pyproject.toml").read_text()
        package = json.loads((ROOT / "typescript/package.json").read_text())
        number = re.search(r'^version = "(.+)"$', project, re.M)[1]
        self.assertEqual((__version__, package["version"]), (number, number))
        self.assertIn('\nSource = "https://github.com/raeth-hq/gaara-sh"\n', project)
        self.assertEqual(package["repository"]["url"], "git+https://github.com/raeth-hq/gaara-sh.git")


class Early(unittest.TestCase):
    """The connection breaks while a file is being sent."""

    def send(self, early, connection=None):
        class Broken(http.client.HTTPConnection):
            def send(self, data):
                if len(data) > 100000:
                    raise BrokenPipeError()
                super().send(data)

            def getresponse(self):
                self.answers.append(super().getresponse())
                return self.answers[-1]
        self.answers = Broken.answers = []

        Results.setUp(self)
        self.server.early = early
        client = Gaara(KEY, self.url)
        client._connection = connection or Broken
        with self.assertRaises(GaaraError) as caught:
            client.get("sbx_early").files.write("a", b"x" * 200000)
        return caught.exception

    clear = Results.clear

    def test_answer(self):
        error = self.send(lambda h: h.reply(dict(code="stored_limit", error="The storage is full."), 403))
        self.assertEqual((error.code, error.message), ("stored_limit", "The storage is full."))
        # Only half of the request was sent, so the connection must not be kept for another one.
        self.assertTrue(self.answers[-1].will_close)

    def test_an_open_connection_is_used_again(self):
        class Kept(http.client.HTTPConnection):
            opened = 0

            def connect(self):
                self.opened += 1
                super().connect()

            def close(self):
                pass

        Results.setUp(self)
        kept = Kept("127.0.0.1", self.server.server_port)
        self.addCleanup(http.client.HTTPConnection.close, kept)
        client = Gaara(KEY, self.url)
        client._connection = lambda host, port, timeout: kept
        for _ in range(3):
            client.get("sbx_x")
        self.assertEqual(kept.opened, 1)

    def test_no_answer_to_use(self):
        def page(h):
            h.send_response(413)
            h.send_header("Content-Length", "4")
            h.end_headers()
            h.wfile.write(b"page")
        for early in (lambda h: None, lambda h: h.reply(dict(written=True, bytes=200000)), page):
            error = self.send(early)
            self.assertEqual(error.code, "server_unreachable")
            self.assertIsInstance(error.__cause__, BrokenPipeError)

    def test_a_connection_that_another_thread_closed(self):
        class Closed(http.client.HTTPConnection):
            def send(self, data):
                if len(data) > 100000:
                    self.sock.close()
                    self.sock = None
                    raise BrokenPipeError()
                super().send(data)
        error = self.send(lambda h: None, Closed)
        self.assertEqual((error.code, type(error.__cause__)), ("server_unreachable", BrokenPipeError))

    def test_only_after_the_connection_was_made(self):
        class Refused(http.client.HTTPConnection):
            made = 0

            def connect(self):
                super().connect()
                Refused.made += 1
                if Refused.made > 1:
                    raise ConnectionResetError()

            def getresponse(self):
                if Refused.made > 1:
                    raise AssertionError("An answer was read before the connection was checked.")
                return super().getresponse()
        self.assertEqual(self.send(lambda h: None, Refused).code, "server_unreachable")


if __name__ == "__main__":
    unittest.main()
