"""The Python half of mode.test.mjs."""

import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from gaara_sh import Gaara, GaaraError


def exercise():
    assert urlsplit(os.environ["GAARA_URL"]).hostname == "127.0.0.1"
    client = Gaara()

    def fails(code, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except GaaraError as exc:
            assert exc.code == code
            return exc
        raise AssertionError("Expected a failure")

    plain = client.create("plain")
    assert plain.mode is None
    for options in [dict(mode="unknown"), dict(idle_minutes=0), dict(idle_minutes=1441), dict(mode="always", idle_minutes=5),
                    dict(mode="instant", idle_minutes=0)]:
        fails("invalid_request", client.create, "bad", **options)
    for n in [True, "20", 0, 1441, 1.5, float("nan"), float("inf")]:
        fails("invalid_request", plain.set_mode, "standby", n)
    fails("not_supported", client.create, "off", mode="instant")
    fails("not_supported", client.create, "off", idle_minutes=7)
    fails("invalid_request", plain.set_mode, None, 7)
    fails("not_supported", plain.set_mode, "always-on")
    fails("not_supported", client.create, "limited", mode="standby")
    exc = fails("server_error", client.create, "conflict", mode="always")
    assert exc.sandbox_id == "sbx_1" and "conflict" in exc.message and "instant" in exc.message
    box = client.create("demo", "small", mode="standby", idle_minutes=20)
    assert box.mode == "standby" and box.idle_minutes == 20
    quiet = client.create("quiet", idle_minutes=7)
    assert quiet.mode == "standby" and quiet.idle_minutes == 7
    assert box.set_mode("always")["mode"] == "always-on"
    assert box.idle_minutes is None and box.state == "frozen"
    box.set_mode("standby")
    assert box.mode == "standby" and box.idle_minutes == 5
    exc = fails("server_error", box.set_mode, "instant")
    assert "standby (5 min)" in exc.message and box.mode == "standby"
    box.set_mode("standby", idle_minutes=1)
    box.set_mode("standby", idle_minutes=1440)
    assert box.idle_minutes == 1440
    exc = fails("server_unreachable", client.create, "lost", mode="standby", idle_minutes=20)
    assert "may have been created" in exc.message and "client.list()" in exc.message
    for message in ["Pause mode is chosen when a sandbox is created.",
                    "This server cannot change when a sandbox pauses.",
                    "This server doesn't support that pause mode."]:
        assert fails("not_supported", box.set_mode, "instant").message == message


if __name__ == "__main__":
    exercise()
