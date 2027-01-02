"""The same price and sandbox cases run in create.test.mjs."""

import json
import sys
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh import Gaara, GaaraError, format_price

cases = json.loads((ROOT / "tests/create-cases.json").read_text())


def prices():
    for rate, expected in cases["prices"]:
        assert format_price(rate) == expected
    for rate in cases["invalidPrices"]:
        try:
            format_price(rate)
        except ValueError:
            continue
        raise AssertionError("Accepted invalid price")


def fixture(value):
    return cases["fixtures"][value] if isinstance(value, str) else value


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_call(self):
        server = self.server
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/config" and self.command == "GET":
            route = "config" if self.headers.get("Authorization") else "public config"
        else:
            route = (self.command + " " + self.path.removeprefix("/v1/sandboxes")).strip()
        index = len(server.requests)
        server.requests.append((route, raw, self.headers))
        if index >= len(server.steps):
            self.send_error(400)
            return
        _, answer, *extra = server.steps[index]
        if answer == "cut":
            return
        body = json.dumps(fixture(answer)).encode()
        self.send_response(extra[0] if extra else 200)
        if extra and extra[0] == 307:
            self.send_header("Location", "/redirected")
        self.send_header("Content-Length", str(len(body)))
        if len(extra) > 1 and extra[1] is not None:
            self.send_header("Retry-After", str(extra[1]))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = do_PATCH = handle_call


def check(box, expected):
    assert box.info == expected
    for field in ("charged_since", "queue_position", "stop_reason", "can_restart",
                  "expires_at", "idle_timeout", "idle_expires_at", "end_reason", "internet"):
        assert getattr(box, field) == expected.get(field)
        try:
            setattr(box, field, 1)
        except AttributeError:
            continue
        raise AssertionError("Writable field: " + field)


def run(client, test):
    if test.get("op") == "list":
        return client.list()[0]
    if test.get("op") == "get":
        return client.get("sbx_1")
    if test.get("op") == "run":
        return client.get("sbx_1").run(test["command"], **test["options"])
    return client.create(**test["options"])


def exercise(client, server, test):
    server.requests = []
    server.steps = [step for step in test["steps"] for _ in range(step[4] if len(step) > 4 else 1)]
    try:
        box = run(client, test)
    except GaaraError as error:
        assert "fake-sdk-key" not in str(error), test["case"]
        assert error.code == test.get("code"), (test["case"], error)
        for k, v in test.get("fields", {}).items():
            assert getattr(error, k) == v
        assert error.message == test.get("message", error.message), (test["case"], error)
        assert error._told == test.get("told", error._told), test["case"]
        for part in test.get("contains", []):
            assert part in error.message, error.message
    else:
        assert "code" not in test, test["case"]
        check(box, fixture(test["result"]))
    assert [r[0] for r in server.requests] == [s[0] for s in server.steps], test["case"]
    keys = set()
    for route, raw, headers in server.requests:
        assert headers.get("Authorization") == (None if route == "public config" else "Bearer fake-sdk-key")
        if route == "POST":
            assert headers["Idempotency-Key"]
            keys.add(headers["Idempotency-Key"])
            assert json.loads(raw) == {**test["body"], "auto_stop": "default"}
        elif route.endswith("/exec"):
            body = json.loads(raw)
            del body["command_id"]
            assert body == test["body"]
        else:
            assert not raw
    assert len(keys) <= 1


def lifecycle():
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            client = Gaara(api_key="fake-sdk-key", url=url)
            for test in cases["settings"]:
                exercise(client, server, test)
        finally:
            server.shutdown()
            thread.join()


class Create(unittest.TestCase):
    def test_prices(self):
        prices()

    def test_lifecycle(self):
        lifecycle()


if __name__ == "__main__":
    unittest.main()
