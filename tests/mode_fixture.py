"""The Python half of mode.test.mjs."""

import os
from pathlib import Path
import sys
import warnings
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from gaara_sh import Gaara, GaaraError

GONE = "Instant is no longer available. Your sandbox uses Standby and pauses after 5 quiet minutes."


def exercise():
    assert urlsplit(os.environ["GAARA_URL"]).hostname == "127.0.0.1"
    client = Gaara()
    warnings.filterwarnings("error", message="Instant")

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
                    dict(mode="instant", idle_minutes=5)]:
        fails("invalid_request", client.create, "bad", **options)
    assert fails("invalid_request", client.create, "bad", mode="unknown").message == "Choose a mode: standby or always-on."
    for n in [True, "20", 0, 1441, 1.5, float("nan"), float("inf")]:
        fails("invalid_request", plain.set_mode, "standby", n)
    fails("not_supported", client.create, "off", mode="standby")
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
    exc = fails("server_error", box.set_mode, "always-on")
    assert "standby (5 min)" in exc.message and box.mode == "standby"
    box.set_mode("standby", idle_minutes=1)
    box.set_mode("standby", idle_minutes=1440)
    assert box.idle_minutes == 1440
    exc = fails("server_unreachable", client.create, "lost", mode="standby", idle_minutes=20)
    assert "may have been created" in exc.message and "client.list()" in exc.message
    for message in ["Pause mode is chosen when a sandbox is created.",
                    "This server cannot change when a sandbox pauses.",
                    "This server doesn't support that pause mode."]:
        assert fails("not_supported", box.set_mode, "always-on").message == message
    # Whoever still asks for instant gets standby with 5 minutes and one warning.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        box.set_mode("instant")
        old = client.create("old", mode="instant")
    assert [(str(item.message), item.filename) for item in caught] == [(GONE, __file__)] * 2
    assert [(row.mode, row.idle_minutes) for row in (box, old)] == [("standby", 5)] * 2
    # A server can still answer it for a sandbox made before.
    still = client.create("still")
    assert still.mode == "instant" and client.get("sbx_1").mode == "instant"
    still.set_mode("standby")
    assert still.mode == "standby" and still.idle_minutes == 5


if __name__ == "__main__":
    exercise()
