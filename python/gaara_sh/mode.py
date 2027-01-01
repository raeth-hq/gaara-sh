"""Validate and confirm public pause settings without waking a sandbox."""

import warnings

from .client import GaaraError

_MODES = _STANDBY, _ALWAYS = "standby", "always-on"
_INSTANT = "instant"  # No longer offered. A sandbox made before can still have it.
_MIN, _MAX, _DEFAULT = 1, 1440, 5


def _minutes(n):
    return type(n) is int and _MIN <= n <= _MAX


def _unsupported():
    return GaaraError("not_supported", "This server doesn't support that pause mode.")


def setting(mode, idle_minutes):
    if mode == "always":
        mode = _ALWAYS
    if mode not in (_INSTANT, *_MODES):
        raise GaaraError("invalid_request", "Choose a mode: " + " or ".join(_MODES) + ".")
    if idle_minutes is not None and (mode != _STANDBY or not _minutes(idle_minutes)):
        raise GaaraError("invalid_request",
                         f"Only {_STANDBY} accepts idle_minutes, a whole number from {_MIN} to {_MAX}.")
    if mode == _INSTANT:
        # The warning names the line that called create or set_mode.
        warnings.warn(f"Instant is no longer available. Your sandbox uses Standby and pauses after {_DEFAULT} quiet minutes.",
                      stacklevel=3)
        mode = _STANDBY
    if mode == _STANDBY:
        return dict(mode=mode, idle_minutes=_DEFAULT if idle_minutes is None else idle_minutes)
    return dict(mode=mode)


def available(client, asked, config=None):
    if config is None:
        config = client.config()
    if "pause_modes" in config:
        modes = config["pause_modes"]
        supported = isinstance(modes, list) and asked["mode"] in modes
    else:
        features = config.get("features")
        supported = isinstance(features, list) and "modes" in features
    if not supported:
        raise _unsupported()


def _label(box):
    mode = box.get("mode")
    if mode not in (_INSTANT, *_MODES):
        return None
    if mode != _STANDBY:
        return mode
    n = box.get("idle_minutes")
    return f"{mode} ({n} min)" if _minutes(n) else None


def verify(box, asked, name):
    if not asked:
        return
    current = _label(box)
    if current and all(box.get(k) == asked.get(k) for k in ("mode", "idle_minutes")):
        return
    who = box.get("name") or name or box.get("id")
    what = "is set to " + current if current else "has no confirmed pause mode"
    raise GaaraError("server_error", f"{who} {what}. You asked for {_label(asked)}.")


def change(client, path, info, asked):
    available(client, asked)
    try:
        data = client._request("PATCH", path, asked, replay=False)
        if data.get("id") == info["id"] and _label(data):
            return data
    except GaaraError as error:
        if error.code not in ("server_error", "server_unreachable", "timeout"):
            raise
    # The PATCH may have taken effect. Only a fresh read can confirm it.
    actual = client._request("GET", path)
    if actual.get("id") != info["id"] or not _label(actual):
        raise GaaraError("server_error", "Gaara couldn't confirm the pause mode.")
    return actual
