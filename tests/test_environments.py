"""Choose an environment in both clients, against one made-up server on this computer."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
KEY = "environment-fixture-only"
OFF = "Environments aren't available for this account yet."

PYTHON = """
import json, sys
from gaara_sh import Gaara, GaaraError
steps, options = json.loads(sys.argv[1])
out = []
try:
    client = Gaara(**options)
    for step in steps:
        if step == "list": out.append([box.id for box in client.list()])
        elif step == "get": out.append(client.get("sbx_dev").id)
        elif step == "create": out.append(client.create(name="new").id)
        elif step == "timed": out.append(client.create(name="new", timeout=60).id)
        elif step == "snapshots": out.append(len(client.snapshots.list()))
        elif step == "snapshot": out.append(client.get("sbx_dev").snapshot("saved").id)
        elif step == "config": out.append(bool(client.config()))
        elif step == "supports": out.append(client.supports("workspaces"))
        elif step == "env": client.get("sbx_dev").set_env(set={"A": "1"})
        elif step == "write": client.get("sbx_dev").files.write("a", "b")
        elif step == "remove": client.get("sbx_dev").files.remove("a")
        elif step == "run": client.get("sbx_dev").run("true")
        elif step == "start": client.get("sbx_dev").commands.start("true")
        elif step == "pause": client.get("sbx_dev").pause()
        elif step == "delete": client.get("sbx_dev").delete()
except GaaraError as error:
    out.append([error.code, str(error)])
print(json.dumps(out))
"""
NODE = """
const { Gaara, GaaraError } = await import(process.argv[1]);
const [steps, options] = JSON.parse(process.argv[2]);
const out = [];
try {
  const client = new Gaara(options);
  for (const step of steps) {
    if (step === "list") out.push((await client.list()).map(box => box.id));
    else if (step === "get") out.push((await client.get("sbx_dev")).id);
    else if (step === "create") out.push((await client.create("new")).id);
    else if (step === "timed") out.push((await client.create("new", undefined, { timeout: 60 })).id);
    else if (step === "snapshots") out.push((await client.snapshots.list()).length);
    else if (step === "snapshot") out.push((await (await client.get("sbx_dev")).snapshot("saved")).id);
    else if (step === "config") out.push(!!await client.config());
    else if (step === "supports") out.push(await client.supports("workspaces"));
    else if (step === "env") await (await client.get("sbx_dev")).setEnv({ set: { A: "1" } });
    else if (step === "write") await (await client.get("sbx_dev")).files.write("a", "b");
    else if (step === "remove") await (await client.get("sbx_dev")).files.remove("a");
    else if (step === "run") await (await client.get("sbx_dev")).run("true");
    else if (step === "start") await (await client.get("sbx_dev")).commands.start("true");
    else if (step === "pause") await (await client.get("sbx_dev")).pause();
    else if (step === "delete") await (await client.get("sbx_dev")).delete();
  }
} catch (error) {
  if (!(error instanceof GaaraError)) throw error;
  out.push([error.code, error.message]);
}
console.log(JSON.stringify(out));
"""


class Server(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_one(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        state = self.server.state
        environment = self.headers.get("Gaara-Environment")
        state["calls"].append((self.command + " " + self.path, environment, bool(self.headers.get("Authorization"))))
        status, data = 200, {}
        if self.path == "/api/config":
            if state["config"] == "cut":
                self.close_connection = True
                return
            status, data = state["config"], dict(features=state["features"], engine=True)
        elif state["refused"] and self.command != "GET":
            status, data = state["refused"]
        elif environment not in (None, "main", "dev"):
            status, data = 404, dict(code="environment_not_found", error="There is no such environment.")
        elif self.command == "POST" and self.path == "/v1/sandboxes":
            status, data = 201, dict(id="sbx_new", name="new", state="running", timeout=60, expires_at="2099-01-01T00:00:00Z")
        elif self.path == "/v1/sandboxes":
            data = dict(sandboxes=[dict(id="sbx_" + (environment or "main"), state="running")])
        elif self.path == "/v1/snapshots":
            data = dict(snapshots=[], used_bytes=0, max_bytes=1, max_snapshots=1)
        else:
            data = dict(id="sbx_dev", state="running")
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = handle_one


class Environments(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        self.state = self.server.state = dict(calls=[], config=200, refused=None,
                                              features=["workspaces", "snapshot", "lifetime", "env", "commands", "files"])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def both(self, steps, environment=None, variable=None):
        """Run the same steps in Python and in JavaScript. Return the one answer and the requests of each."""
        env = dict(PATH=os.environ["PATH"], HOME=self.home.name, PYTHONPATH=str(ROOT / "python"), PYTHONDONTWRITEBYTECODE="1",
                   GAARA_API_KEY=KEY, GAARA_URL=f"http://127.0.0.1:{self.server.server_port}")
        if variable is not None:
            env["GAARA_ENVIRONMENT"] = variable
        answers, calls = [], []
        text = json.dumps([steps, {} if environment is None else dict(environment=environment)])
        for command in ([sys.executable, "-c", PYTHON, text],
                        ["node", "--input-type=module", "-e", NODE, (ROOT / "typescript/index.js").as_uri(), text]):
            self.state["calls"].clear()
            done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=40)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn(KEY, done.stdout + done.stderr)
            answers.append(json.loads(done.stdout))
            calls.append(list(self.state["calls"]))
        self.assertEqual(answers[0], answers[1])
        for rows in calls:  # The header never goes to a server that has not named the feature.
            self.assertTrue(all(row[1] is None for row in rows if row[0].endswith("/api/config")))
        return answers[0], calls

    def test_without_a_choice_nothing_changes(self):
        for variable in (None, ""):
            answer, calls = self.both(["list", "get"], variable=variable)
            self.assertEqual(answer, [["sbx_main"], "sbx_dev"])
            for rows in calls:
                self.assertEqual(rows, [("GET /v1/sandboxes", None, True), ("GET /v1/sandboxes/sbx_dev", None, True)])

    def test_option_before_variable(self):
        for environment, variable in (("dev", None), (None, "dev"), ("dev", "other")):
            answer, calls = self.both(["list", "create", "timed", "snapshots"], environment, variable)
            self.assertEqual(answer, [["sbx_dev"], "sbx_new", "sbx_new", 0])
            for rows in calls:
                self.assertEqual(rows[0], ("GET /api/config", None, True))
                sent = [row[1] for row in rows if "/v1/" in row[0]]
                self.assertEqual(sent, ["dev"] * len(sent))

    def test_the_feature_is_asked_once(self):
        _, calls = self.both(["list", "list", "get", "list"], "dev")
        for rows in calls:
            self.assertEqual(sum(row[0] == "GET /api/config" for row in rows), 1)

    def test_a_server_without_the_feature_gets_nothing(self):
        self.state["features"] = ["snapshot", "lifetime"]
        for step in ("list", "get", "create", "timed", "snapshots", "snapshot"):
            answer, calls = self.both([step], "dev")
            self.assertEqual(answer[0][0], "not_supported", step)
            self.assertTrue(answer[0][1].startswith(OFF), step)
            for rows in calls:
                self.assertEqual({row[0] for row in rows}, {"GET /api/config"}, step)
        self.assertEqual(self.both(["config", "supports"], "dev")[0], [True, False])

    def test_no_answer_never_means_the_default_one(self):
        for config, code in (("cut", "server_unreachable"), (500, "server_error")):
            self.state["config"] = config
            for step in ("create", "list"):
                answer, calls = self.both([step], "dev")
                self.assertEqual(answer[0][0], code)
                self.assertNotIn("may", answer[0][1])
                for rows in calls:
                    self.assertEqual({row[0] for row in rows}, {"GET /api/config"})

    def test_an_unknown_environment(self):
        for step in ("list", "create", "snapshots"):
            answer, calls = self.both([step], "old")
            self.assertEqual(answer, [["environment_not_found", "This environment doesn't exist in the workspace of your API key."]])
            for rows in calls:
                self.assertEqual(sum("/v1/" in row[0] for row in rows), 1)

    def test_a_refused_change_says_why_and_leaves_nothing_open(self):
        for status, code, text, expected in (
            (403, "key_no_right", "This API key can't do that. Create one with more permissions.",
             "This API key can't do that. Create one with more permissions in the dashboard."),
            (404, "environment_not_found", "Environment not found.", "This environment doesn't exist in the workspace of your API key."),
        ):
            self.state["refused"] = status, dict(code=code, error=text)
            for step in ("create", "timed", "env", "write", "remove", "run", "start", "pause", "delete", "snapshot"):
                answer, calls = self.both([step], "dev")
                self.assertEqual(answer, [[code, expected]], step)
                for rows in calls:
                    self.assertEqual(sum(row[0].split()[0] != "GET" for row in rows), 1, step)

    def test_wrong_names(self):
        for name in ("", "a/b", "a b", "x" * 41, "a\nX: y", "dev\n", "-a", 5, ["dev"]):
            answer, calls = self.both(["list"], name)
            self.assertEqual(answer, [["invalid_request", "Invalid environment name. Use letters, numbers and dashes."]], name)
            self.assertEqual(calls, [[], []])
        self.assertEqual(self.both(["list"], variable="typed secret")[0][0][0], "invalid_request")


if __name__ == "__main__":
    unittest.main()
