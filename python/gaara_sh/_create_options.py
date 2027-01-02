"""Validate create settings and check that the new sandbox honors them."""

import re
from datetime import datetime

from .client import _STARTING, _UNSET, GaaraError, _invalid, _route

_SIGN_IN = "gaara_sign_in=False"


def valid_name(name):
    return (isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name)
            and name not in ("HOME", "USER", "LOGNAME", "SHELL") and not name.startswith("GAARA_"))


def environment(values):
    if not isinstance(values, dict) or len(values) > 100:
        raise _invalid("Supply a map of up to 100 environment variables.")
    values = dict(values)
    size = 0
    for key, value in values.items():
        if not valid_name(key):
            raise _invalid("Invalid or reserved environment variable name.")
        if not isinstance(value, str) or "\0" in value:
            raise _invalid("Supply environment values as text without NUL.")
        try:
            size += len(key) + len(value.encode())
        except UnicodeError:
            raise _invalid("Supply environment values as UTF-8 text.") from None
    if size > 65536:
        raise _invalid("Environment variables exceed 64 KiB.")
    return values


def labels(values, *, filtering=False):
    if not isinstance(values, dict) or len(values) > 20:
        raise _invalid("Supply a map of up to 20 labels.")
    values = dict(values)
    for key, value in values.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,63}", key):
            raise _invalid("Invalid label key.")
        if filtering and value is None:
            continue
        if not isinstance(value, str) or len(value) > 255:
            raise _invalid("Supply label values of up to 255 characters.")
        try:
            value.encode()
        except UnicodeError:
            raise _invalid("Supply label values as UTF-8 text.") from None
    return values


def names(value):
    return (isinstance(value, list) and len(value) <= 100 and all(map(valid_name, value))
            and len(set(value)) == len(value))


def feature(config, word):
    features = config.get("features")
    return isinstance(features, list) and word in features


def require(config, word):
    if not feature(config, word):
        raise GaaraError("not_supported", f"This server doesn't support {word}.")


def settings(timeout, idle_timeout, internet, env=None, tags=None, sign_in=None):
    body = {}
    for field, seconds, minimum in (("timeout", timeout, 30), ("idle_timeout", idle_timeout, 60)):
        if seconds is None:
            continue
        if type(seconds) is not int or not minimum <= seconds <= 86400:
            raise _invalid(f"Use a whole number from {minimum} to 86400 seconds for {field}.")
        body[field] = seconds
    if internet is not None:
        if type(internet) is not bool:
            raise _invalid("Use true or false for internet.")
        body["internet"] = internet
    if env is not None:
        body["env"] = environment(env)
    if tags is not None:
        body["labels"] = labels(tags)
    if sign_in is not None and type(sign_in) is not bool:
        raise _invalid("Use True or False for gaara_sign_in.")
    if sign_in is False:  # Signed in is what the server does by itself, so it isn't asked for.
        body["gaara_sign_in"] = False
    return body


def auto_stop(seconds):
    """Every create says when the sandbox stops. Left out, the server decides."""
    if seconds is _UNSET:
        return {"auto_stop": "default"}
    if seconds is not None and (type(seconds) is not int or seconds < 60):
        raise _invalid("Use a whole number of at least 60 seconds for auto_stop, or None to turn it off.")
    return {"auto_stop": seconds}


def _names_time(body):
    return type(body.get("auto_stop")) is int


def check_auto_stop(config, body):
    """A server without auto-stop ignores the field, so a time must not get lost there."""
    if not _names_time(body):
        return
    if not feature(config, "auto-stop"):
        raise GaaraError("not_supported", "This server doesn't support auto_stop. No sandbox was created.")
    limits = config.get("auto_stop")
    longest = limits.get("max_seconds") if isinstance(limits, dict) else None
    if type(longest) is int and body["auto_stop"] > longest:
        raise _invalid(f"Use at most {longest} seconds for auto_stop.")


def timed(body):
    return "timeout" in body or "idle_timeout" in body


def config(client, body):
    """Check account-specific capabilities without changing public client.config()."""
    required = [word for word in ("env", "labels") if word in body]
    if not timed(body) and not required and not _names_time(body):
        return None
    try:
        result = client._request("GET", "/api/config", config="create")
    except GaaraError as error:
        if error.code == "not_logged_in":
            raise
        if required or _names_time(body):
            raise GaaraError("not_supported", "Couldn't confirm the requested settings. No sandbox was created.") from None
        raise GaaraError("not_supported", "Couldn't confirm sandbox time limits. No sandbox was created.") from None
    for word in required:
        require(result, word)
    if timed(body) and not feature(result, "lifetime"):
        raise GaaraError("not_supported", "This server doesn't support sandbox time limits. No sandbox was created.")
    check_auto_stop(result, body)
    return result


def _expires(info):
    value = info.get("expires_at")
    if value is None:
        # The absolute clock starts at the first running state.
        return "expires_at" in info and info.get("state") in ("queued", "starting", "waking")
    pattern = r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)"
    match = re.fullmatch(pattern, value) if isinstance(value, str) else None
    if not match:
        return False
    try:
        # Older runtimes accept only some fractional precisions and numeric offsets.
        datetime.fromisoformat(match[1] + match[2].replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def mismatch(info, body):
    if "env" in body:
        keys = info.get("env_names")
        if not names(keys) or not set(body["env"]).issubset(keys):
            return "env_names"
        if "from_snapshot" not in body and len(keys) != len(body["env"]):
            return "env_names"
    if "labels" in body and info.get("labels") != body["labels"]:
        return "labels"
    if "timeout" in body and (not _expires(info) if body["timeout"] is not None else
                              "expires_at" not in info or info["expires_at"] is not None):
        return "timeout"
    idle = info.get("idle_timeout")
    if "idle_timeout" in body and ("idle_timeout" not in info or idle != body["idle_timeout"] or
                                   idle is not None and type(idle) is not int):
        return "idle_timeout"
    # Older servers with no network support omit this field.
    if "internet" in body and info.get("internet", False) is not body["internet"]:
        return "internet"
    # Without auto-stop a server says nothing about it, and then nothing stops the sandbox.
    if body.get("auto_stop", "default") != "default" and info.get("auto_stop") != body["auto_stop"]:
        return "auto_stop"
    if "gaara_sign_in" in body and info.get("gaara_sign_in") is not False:
        return _SIGN_IN
    return None


def lifetime(timeout, idle_timeout, omitted):
    body = settings(None if timeout is omitted else timeout, None if idle_timeout is omitted else idle_timeout, None)
    if timeout is None:
        body["timeout"] = None
    if idle_timeout is None:
        body["idle_timeout"] = None
    if not body:
        raise _invalid("Supply timeout or idle_timeout.")
    return body


def _signs_nobody_in(client, info):
    """A server that can't sign in the gaara command inside a sandbox says nothing about it."""
    if "gaara_sign_in" in info:
        return False
    try:
        features = client._request("GET", "/api/config", config="create").get("features")
    except GaaraError:
        return False
    return isinstance(features, list) and "self-key" not in features


def unusable(error, box):
    """Why a sandbox that was just ordered can't be used. The order arrived, so another one would make a second sandbox."""
    own = None
    if box.get("state") == "starting":
        if error.code == "not_found":
            # No server had room for it. Nothing was made, so there is no ID to look for.
            own = GaaraError("server_busy", "The sandbox couldn't start. You weren't charged.")
        elif error.code == "timeout":
            own = GaaraError("timeout", _STARTING)
            own.sandbox_id = box["id"]
    if own:
        own._told = True
        raise own from None
    error.sandbox_id = box["id"]


def confirm(client, info, body, *, fork=None):
    """For a create, the caller checks the ID. A fork also needs a confirmed source before cleanup."""
    if fork is not None:
        identifier, source = fork
        if info.get("id") != identifier or identifier == source or info.get("forked_from") != source:
            raise GaaraError("server_error", f"Couldn't confirm the copy in sandbox {identifier}. "
                             "It was kept and may cost money. Check client.list() before trying again.")
    field = ("internet" if fork and "internet" in body and info.get("internet") is not body["internet"]
             else mismatch(info, body))
    if not field or field == _SIGN_IN and _signs_nobody_in(client, info):
        return
    deleted = False
    try:
        receipt = client._request("DELETE", _route(info["id"]))
        deleted = receipt.get("ok") is True or receipt.get("deleted") is True
    except GaaraError:
        pass
    target = f"Sandbox {info['id']}" if fork else "The sandbox"
    message = ("The new sandbox was deleted." if deleted else
               f"Deletion could not be confirmed. {target} may cost money. Check client.list() and call sandbox.delete().")
    # Trying again doesn't change what a server can do, and each try would start another sandbox.
    code = "not_supported" if field == _SIGN_IN else "server_error"
    raise GaaraError(code, f"The server didn't confirm {field}. {message}")
