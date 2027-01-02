"""When a sandbox stops by itself: what both packages send, check and say. One table drives both languages."""
import json
import os
from pathlib import Path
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
from gaara_sh import Gaara, GaaraError
from gaara_sh.cpu import Client, CreateSandboxFromSnapshotParams

KEY = "fake-auto-stop-key"
SIZE = dict(size="small", vcpu=2, memory_mb=4096, disk_gb=40)
OLD = ["commands", "command_env", "env", "modes", "snapshot", "fork", "lifetime"]
LIMITS = dict(default_seconds=3600, max_seconds=604800, warn_seconds=300, end_warn_seconds=86400)
SNAPSHOT = dict(id="snap_1", name="base", source_id="sbx_source", source_name="source", state="ready",
                size="small", disk_gb=40, created_at="2026-12-28T12:00:00Z", bytes_used=5, internet=False)
TIMES = dict(run_until="2027-03-17T10:00:00Z", pause_reason="run_limit",
             auto_stop=7200, stops_at="2026-12-30T12:00:00Z", stops_in=7100, stopped_at=None,
             ends_at="2027-01-05T12:00:00Z", ends_in=604000)
STOPPED = "This sandbox is stopped. Its files are kept. Start it again with start()."
CUT = "The sandbox stopped while the command ran. Start it again, then check before you run the command again."
RESTS = "The sandbox stopped while the command ran. The command goes on when the sandbox starts again."
ENDED = "This sandbox has reached its end. It can't be started again."
SEVEN = "This sandbox has reached its 7 days. It can't be started again."
LOOK = " Check client.get() before trying again."
TIME_LIMIT = "The maximum auto-stop time for this account is 2 hours."
# Which times the server refuses.
NONE, LONG, ALL = (lambda time: False), (lambda time: time is None or time != "default" and time > 7200), (lambda time: True)
# How the server answers in the sandbox of that name.
REFUSED = dict(
    asleep=dict(code="sandbox_stopped", error="Server words.", stop_reason="auto_stop"),
    other=dict(code="sandbox_stopped", error="Server words."),
    cut=dict(code="outcome_unknown", error="Server words.", stop_reason="auto_stop", retryable=False),
    over=dict(code="sandbox_ended", error=SEVEN, stop_reason="end"),
    silent=dict(code="sandbox_ended", stop_reason="end"),
    secret=dict(code="sandbox_ended", error="Private " + KEY, stop_reason="end"),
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
        info = {**SIZE, "id": "sbx_" + name, "name": name, "state": self.server.states.get(name, "running"),
                "mode": "standby", "idle_minutes": 5, "internet": False, **self.server.more, **more}
        return {key: value for key, value in info.items() if value != "absent"}

    def handle_call(self):
        s, path = self.server, urlsplit(self.path).path
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw) if raw else {}
        if path == "/api/config":
            s.asked += 1
            return self.reply(dict(engine=True, sizes=[SIZE], size="small", features=OLD + s.features,
                                   **(dict(auto_stop=s.limits) if s.features else {}),
                                   **({} if s.trial == "absent" else dict(trial=s.trial))))
        if path == "/v1/snapshots/snap_1" or path == "/v1/snapshots/base":
            return self.reply(SNAPSHOT)
        if path == "/v1/sandboxes" and self.command == "GET":
            return self.reply(dict(sandboxes=[]))
        if path == "/v1/sandboxes" or path.endswith("/fork"):
            s.made.append(body)
            if s.refuse(body.get("auto_stop")):
                return self.reply(dict(code="invalid_request", error=s.said), 400)
            name = body.get("name", "demo")
            more = dict(forked_from="sbx_source") if path.endswith("/fork") else {}
            if "from_snapshot" in body:
                more["from_snapshot_id"] = "snap_1"
            if "timeout" in body:
                more.update(timeout=body["timeout"], expires_at="2026-12-30T00:00:00Z")
            if s.features:
                more["auto_stop"] = body["auto_stop"] if body.get("auto_stop") != "default" else 3600
            more.update({k: body[k] for k in ("internet", "mode", "idle_minutes") if k in body})
            s.row = {**more, **s.answer}
            return self.reply(self.box(name, **s.row), 201)
        name, _, rest = path.removeprefix("/v1/sandboxes/sbx_").partition("/")
        if not rest:
            if self.command == "DELETE":
                s.deleted.append(name)
                return self.reply(dict(ok=True))
            if s.wait.get(name):
                s.wait[name] -= 1
                if not s.wait[name]:
                    s.states[name] = "running"
            return self.reply(self.box(name, **(s.row if name in ("demo", "copy") else {})))
        if rest in ("extend", "start", "wake"):
            s.orders.append([rest, name, body, self.headers.get("Idempotency-Key")])
            if name in REFUSED or rest == "wake" and s.states.get(name) == "stopped":
                return self.reply(REFUSED[name if name in REFUSED else "asleep"], 409)
            if s.cuts:
                s.cuts -= 1
                self.close_connection = True
                return None  # The order counts, but its answer is lost on the way.
            if rest == "extend":
                return self.reply(self.box("foreign" if name == "swapped" else name, **{**TIMES, **dict(
                    extended_by=body["seconds"] - 60, cut_to_end=True, started=False, repeated=False,
                    message="It ends then.")}))
            if name == "slow":
                s.states[name], s.wait[name] = "starting", 2
            else:
                s.states[name] = "running"
            return self.reply(self.box("foreign" if name == "swapped" else name, **TIMES))
        if self.command == "POST" and rest in ("commands", "exec"):
            command = body.get("command_id", "job.1")
            if name in REFUSED:
                return self.reply({"command_id": command, **REFUSED[name]}, 409)
            return self.reply(dict(command_id=command, state="running", user="gaara"), 202)
        assert rest.startswith("commands/"), rest
        s.reads += 1
        base = {"state": "running", "user": "gaara", "stdout": "", "stderr": "", "next_stdout": 3, "next_stderr": 0,
                "skipped": 0}
        if s.reads == 1:
            return self.reply({**base, "stdout": "YWJj", "sandbox_state": "stopped", "stop_reason": s.why})
        if s.states.get(name) == "stopped":
            return self.reply({**base, "sandbox_state": "stopped", "stop_reason": s.why})
        return self.reply({**base, "state": "finished", "exit_code": 0, "end_reason": "exited"})

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_call


def python_cases(cases):
    client, cpu = Gaara(), Client()

    def option(value):
        return {} if value == "absent" else dict(auto_stop=value)

    def failed(call):
        try:
            call()
        except GaaraError as error:
            return [error.code, error.message]
        raise AssertionError("This must fail.")

    def create(value, **more):
        box = client.create("demo", **option(value), **more)
        return dict(auto_stop=box.auto_stop)

    def extend(name, seconds):
        box = client.get("sbx_" + name)
        result = box.extend(seconds)
        return dict(result={k: result.get(k) for k in ("extended_by", "cut_to_end", "started", "repeated", "message")},
                    left=sorted(set(box.info) & {"extended_by", "cut_to_end", "started", "repeated", "message"}),
                    stops_in=box.stops_in)

    def start(name):
        box = client.get("sbx_" + name)
        return dict(state=box.start()["state"], now=box.state)

    def times(name):
        box = client.get("sbx_" + name)
        return {k: getattr(box, k) for k in TIMES}

    def job(name, wait):
        box = client.get("sbx_" + name)
        command = box.commands.start("id")
        first = command.read(wait=wait)["stdout"].decode()
        errors = [failed(lambda: command.read(wait=wait)), failed(command.wait)]
        box.start()
        return dict(first=first, errors=errors, after=command.wait()["exit_code"])

    def cpu_create(**more):
        return dict(id=cpu.create(CreateSandboxFromSnapshotParams(name="demo", **more)).id)

    def cpu_start(name):
        box = cpu.get("sbx_" + name)
        before = box.state
        box.start()
        return dict(before=before, after=box.state)

    def cpu_error(name):
        try:
            cpu.get("sbx_" + name).start()
        except Exception as error:
            return dict(type=type(error).__name__, code=error.code)

    calls = dict(
        create=create, timed=lambda value: create(value, timeout=600),
        restore=lambda value: create(value, from_snapshot="base"),
        variables=lambda value: create(value, env=dict(WORD="hunter22")),
        fork=lambda value: dict(auto_stop=client.get("sbx_source").fork("copy", **option(value)).auto_stop),
        extend=extend, start=start, times=times, job=job,
        run=lambda name: client.get("sbx_" + name).run("id"),
        cpu_create=cpu_create, cpu_limit=lambda: cpu_create(ttl_minutes=10),
        cpu_pause=lambda: cpu_create(auto_stop_interval=7), cpu_restore=lambda: cpu_create(snapshot="base"),
        cpu_variables=lambda: cpu_create(env_vars=dict(WORD="hunter22")),
        cpu_fork=lambda: dict(id=cpu.get("sbx_source").fork(name="copy").id),
        cpu_start=cpu_start, cpu_error=cpu_error,
    )
    results = []
    for call, *args in cases:
        try:
            results.append(calls[call](*args))
        except GaaraError as error:
            assert KEY not in str(error)
            results.append(dict(code=error.code, message=error.message))
    return results


class AutoStop(unittest.TestCase):
    def setUp(self):
        self.server = s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        s.daemon_threads = True
        thread = threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(s.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(s.shutdown)

    def both(self, cases, check, features=("auto-stop",), **state):
        """Run each case alone, so that each has its own list of what was sent."""
        for language in ("python", "javascript"):
            s = self.server
            s.features, s.made, s.deleted, s.orders, s.asked, s.reads = list(features), [], [], [], 0, 0
            s.states, s.wait, s.more, s.answer, s.row, s.cuts, s.why = {}, {}, {}, {}, {}, 0, "auto_stop"
            s.trial, s.limits, s.refuse, s.said = "absent", LIMITS, NONE, TIME_LIMIT
            for key, value in state.items():
                setattr(s, key, dict(value) if isinstance(value, dict) else value)
            with self.subTest(language=language, cases=cases), tempfile.TemporaryDirectory() as home:
                env = dict(HOME=home, GAARA_URL=f"http://127.0.0.1:{s.server_port}", GAARA_API_KEY=KEY)
                if language == "python":
                    with patch.dict(os.environ, env):
                        results = python_cases(cases)
                else:
                    out = subprocess.run([shutil.which("node"), ROOT / "tests/auto-stop-fixture.mjs", json.dumps(cases)],
                                         env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual((out.returncode, out.stderr), (0, ""))
                    self.assertNotIn(KEY, out.stdout)
                    results = json.loads(out.stdout)
                self.assertEqual(len(results), len(cases))
                check(results, dict(python="auto_stop", javascript="autoStop")[language])

    def test_every_create_sends_the_field(self):
        values = ["absent", None, 7200, 60, 604800]
        sent = ["default", None, 7200, 60, 604800]
        for call in ("create", "timed", "restore", "fork"):
            def check(results, word):
                self.assertEqual([body.get("auto_stop", "missing") for body in self.server.made], sent)
                self.assertEqual([r.get("auto_stop", r) for r in results], [3600, *sent[1:]])
                self.assertEqual([body.get("timeout") for body in self.server.made], [600 if call == "timed" else None] * 5)
                self.assertEqual(self.server.deleted, [])
            self.both([[call, value] for value in values], check)

    def test_without_a_time_nothing_more_is_asked(self):
        self.both([["create", "absent"], ["create", None]], lambda results, word: self.assertEqual(self.server.asked, 0))

    def test_a_server_without_auto_stop(self):
        def check(results, word):
            self.assertEqual([body["auto_stop"] for body in self.server.made], ["default", None] * 4)
            self.assertEqual(results, [dict(auto_stop=None)] * 8)
            self.assertEqual(self.server.deleted, [])
        calls = ("create", "timed", "restore", "fork")
        self.both([[call, value] for call in calls for value in ("absent", None)], check, features=())

        def refuse(results, word):
            self.assertEqual(results, [dict(code="not_supported", message=(
                f"This server doesn't support {word}. No sandbox was created."))] * 4)
            self.assertEqual(self.server.made, [])
        self.both([[call, 7200] for call in calls], refuse, features=())

        def nothing(results, word):
            self.assertEqual({r["code"] for r in results}, {"not_supported"})
            self.assertEqual(self.server.orders, [])
        self.both([["extend", "demo", 600], ["start", "demo"]], nothing, features=())

    def test_times_that_are_no_times(self):
        wrong = [0, 59, -60, 90.5, "3600", "default", True, False, [60]]

        def check(results, word):
            off = dict(python="None", javascript="null")["python" if word == "auto_stop" else "javascript"]
            self.assertEqual(results, [dict(code="invalid_request", message=(
                f"Use a whole number of at least 60 seconds for {word}, or {off} to turn it off."))] * len(results))
            self.assertEqual((self.server.made, self.server.asked), ([], 0))
        self.both([[call, value] for call in ("create", "fork") for value in wrong], check)

        def long(results, word):
            self.assertEqual(results, [dict(code="invalid_request", message=f"Use at most 604800 seconds for {word}.")] * 3)
            self.assertEqual(self.server.made, [])
        self.both([[call, 604801] for call in ("create", "restore", "fork")], long)

        def seconds(results, word):
            self.assertEqual(results, [dict(code="invalid_request", message="Use a whole number of at least 60 seconds.")] * len(results))
            self.assertEqual(self.server.orders, [])
        self.both([["extend", "demo", value] for value in [None, *wrong]], seconds)

    def test_another_time_than_asked(self):
        for value, answer in ((7200, 3600), (7200, None), (7200, "absent"), (None, 3600)):
            def check(results, word):
                for result, name in zip(results, ("demo", "demo", "copy")):
                    self.assertIn(word, result["message"])
                self.assertEqual(self.server.deleted, ["demo", "demo", "copy"])
            self.both([[call, value] for call in ("create", "restore", "fork")], check, answer=dict(auto_stop=answer))

    def test_what_a_sandbox_says(self):
        self.both([["times", "demo"]], lambda results, word: self.assertEqual(results, [TIMES]), more=TIMES)
        self.both([["times", "demo"]], lambda results, word: self.assertEqual(results, [dict.fromkeys(TIMES)]))

    def test_extend(self):
        def check(results, word):
            self.assertEqual(results, [dict(result=dict(extended_by=540, cut_to_end=True, started=False, repeated=False,
                                                        message="It ends then."), left=[], stops_in=7100)])
            self.assertEqual([order[:3] for order in self.server.orders], [["extend", "demo", dict(seconds=600)]] * times)
            self.assertEqual(len({order[3] for order in self.server.orders} - {None, ""}), 1)
        for times in (1, 3):
            self.both([["extend", "demo", 600]], check, cuts=times - 1)
        self.both([["extend", "demo", 600]] * 2, lambda results, word: self.assertEqual(
            len({order[3] for order in self.server.orders} - {None, ""}), 2))

    def test_start(self):
        def check(results, word):
            self.assertEqual(results, [dict(state="running", now="running")])
            self.assertEqual([order[:3] for order in self.server.orders], [["start", name, {}]] * times)
            self.assertEqual(len({order[3] for order in self.server.orders} - {None, ""}), 1)
        for name, times in (("demo", 1), ("demo", 3), ("slow", 1)):
            self.both([["start", name]], check, cuts=times - 1, states={name: "stopped"})

    def test_an_order_without_an_answer(self):
        def check(results, word):
            self.assertEqual([r["message"] for r in results], [words + LOOK])
            self.assertEqual(len(self.server.orders), 3)
            self.assertEqual(len({order[3] for order in self.server.orders}), 1)
        for case, words in ((["extend", "demo", 600], "The time may have been added."),
                            (["start", "demo"], "The sandbox may be running and costing money.")):
            self.both([case], check, cuts=9)

    def test_an_answer_about_another_sandbox(self):
        self.both([["extend", "swapped", 600], ["start", "swapped"]],
                  lambda results, word: self.assertEqual([r["code"] for r in results], ["server_error"] * 2))

    def test_what_a_stopped_sandbox_says(self):
        rows = [("asleep", "sandbox_stopped", STOPPED), ("other", "sandbox_stopped", "This sandbox is stopped."),
                ("cut", "outcome_unknown", CUT), ("over", "sandbox_ended", SEVEN), ("silent", "sandbox_ended", ENDED),
                ("secret", "sandbox_ended", ENDED)]

        def check(results, word):
            for (name, code, words), result in zip(rows, results):
                with self.subTest(name=name):
                    self.assertEqual(result, dict(code=code, message=words))
        self.both([["run", name] for name, *_ in rows], check)

    def test_a_command_waits_for_nobody(self):
        for why, wait, code, words in (("auto_stop", 0, "sandbox_stopped", RESTS), ("auto_stop", 1, "sandbox_stopped", RESTS),
                                       ("end", 1, "sandbox_ended", ENDED)):
            self.both([["job", "demo", wait]], lambda results, word: self.assertEqual(
                results, [dict(first="abc", errors=[[code, words]] * 2, after=0)]), why=why, states=dict(demo="stopped"))

    def test_the_cpu_client_turns_it_off(self):
        """Only an explicit, valid maximum changes the CPU default."""
        def most(value):
            return dict(LIMITS, most_seconds=value)
        # An old billing flag has no effect, even without auto-stop settings.
        plain = [("absent", LIMITS, None, NONE), (True, LIMITS, None, NONE)]
        rows = plain + [(True, most(7200), 7200, LONG), (True, most(60), 60, LONG),
                        ("absent", most(5400), 5400, LONG), (True, most(None), None, NONE)]
        for limits in [most(value) for value in ("7200", 0, -1, 59, True, {}, 7200.5)] + [None, "7200", []]:
            rows += [(True, limits, None, NONE), ("absent", limits, None, NONE)]
        for features, (trial, limits, sent, refuse) in [(["auto-stop"], row) for row in rows] + [([], row) for row in plain]:
            def check(results, word):
                self.assertEqual([r.get("id", r) for r in results], ["sbx_demo"] * 4 + ["sbx_copy"])
                self.assertEqual([body.get("auto_stop", "missing") for body in self.server.made], [sent] * 5)
                self.assertEqual([body.get("timeout") for body in self.server.made], [None, 600, None, None, None])
                self.assertEqual([body.get("idle_minutes") for body in self.server.made[:4]], [15, 15, 7, 15])
                self.assertEqual(self.server.deleted, [])
            with self.subTest(trial=trial, limits=limits, features=features):
                self.both([["cpu_" + call] for call in ("create", "limit", "pause", "restore", "fork")], check,
                          features=features, trial=trial, limits=limits, refuse=refuse)

    def test_a_time_that_the_account_cannot_have(self):
        """Somebody chose it, so the service's own sentence arrives whole, also beside variables."""
        cases = [[call, value] for call in ("create", "variables", "restore", "fork") for value in (None, 10800)]
        # The limit changed after the settings were read.
        cases += [["cpu_create"], ["cpu_variables"], ["cpu_restore"], ["cpu_fork"]]

        def whole(results, word):
            self.assertEqual(results, [dict(code="invalid_request", message=TIME_LIMIT)] * len(cases))
            self.assertEqual(len(self.server.made), len(cases))
        self.both(cases, whole, refuse=LONG)

        # The value of a variable, a sentence for machines, and a time that nobody chose.
        for said, value, refuse in (("The time for hunter22 is too long.", None, LONG), ("HTTP 400", None, LONG), (TIME_LIMIT, "absent", ALL)):
            self.both([["variables", value]], lambda results, word: self.assertEqual(
                results, [dict(code="invalid_request", message="Gaara could not complete the request.")]), said=said, refuse=refuse)

    def test_the_cpu_client_starts_a_stopped_one(self):
        def check(results, word):
            self.assertEqual(results, [dict(before="stopped", after="started")])
            self.assertEqual([order[0] for order in self.server.orders], ["wake", "start"])
        self.both([["cpu_start", "demo"]], check, states=dict(demo="stopped"))
        self.both([["cpu_error", "over"]], lambda results, word: (
            self.assertEqual(results, [dict(type="GaaraConflictError", code="sandbox_ended")]),
            self.assertEqual([order[0] for order in self.server.orders], ["wake"])))


if __name__ == "__main__":
    unittest.main()
