"""Synchronous Gaara client for Python 3.9 and newer."""

from __future__ import annotations

import http.client
import json
import math
import os
import random
import re
import socket
import time
import unicodedata
import uuid
from typing import Any, Optional, Union
from urllib.parse import quote, urlencode, urlsplit

_MAX_FILE = 8 * 1024 ** 2
# Gaara-Knows says what this version understands, so the service can answer in the same words.
_CLIENT = {"Gaara-Client": "python", "Gaara-Knows": "two-modes"}
_LOST_CREATE = "The sandbox may have been created. Check with client.list() before trying again."
_STARTING = "The sandbox is still starting. Get it later with its ID, don't create a second one."
_UNSET: Any = object()
# How many seconds a request waits whose sandbox may have to wake first. That is a little longer than the service
# itself takes, so its answer comes first. Reading the settings wakes nothing.
_WAKING = 95
_READING = 60
_REASONS = {
    "sandbox_queued": "This new sandbox is still in line. Use delete() to leave the line.",
    "environment_not_found": "This environment doesn't exist in the workspace of your API key.",
    "key_no_right": "This API key can't do that. Create one with more permissions in the dashboard.",
    "sandbox_stopped": "This sandbox is stopped.",
    "cannot_pause": "This sandbox cannot be paused.",
    "state_change_limit": "Too many changes to this sandbox. Wait a moment and try again.",
    "command_record_limit": "This sandbox has reached 100,000 commands. Create a new sandbox to run more.",
    "network_blocked": "Internet access isn't turned on for this account.",
    "permission_denied": "The sandbox account does not have permission to access this file.",
    "not_ready": "The sandbox is not ready yet. Try again in a few seconds.",
    "output_lost": "The command ran, but its output couldn't be delivered. It may be too large or not plain text. "
                   "Write it to a file and download the file.",
    "outcome_unknown": "The command may have run, but its result is unknown. "
                       "Check the sandbox before you run it again.",
}
# A sandbox that stopped by itself keeps its files and can go on.
_STOPPED = {
    "sandbox_stopped": "This sandbox is stopped. Its files are kept. Start it again with start().",
    "outcome_unknown": "The sandbox stopped while the command ran. "
                       "Start it again, then check before you run the command again.",
}
_NO_OUTPUT_YET = "The command ran or may still be running, but its output isn't available yet."
# The service says what an account can do without credit. These words are for an answer without its sentence.
_CREDIT = {
    "low_credit": "You don't have enough credit to start this sandbox.",
    "vm_paused_no_credit": "The command stopped because your sandbox ran out of credit. Choose a plan and run a new command.",
}
_FALLBACK = {
    **_CREDIT,
    "plan_required": "You need a plan to start a sandbox.",
    "start_limit": "The account has reached its start limit.",
    "name_taken": "A sandbox with this name already exists. Choose another name.",
    "capacity": "All machines are busy right now. Try again in a minute.",
    "spending_limit": "You've reached your spending limit. Change it in the dashboard.",
    "sandbox_ended": "This sandbox has reached its end. It can't be started again.",
}
_KNOWN = set(_REASONS).union(_FALLBACK, """
name_in_use snapshot_limit snapshot_no_space snapshot_not_ready invalid_state
queue_timeout queue_abandoned not_logged_in traffic_limit no_credit not_open payments_closed account_suspended not_found
file_not_found running_limit stored_limit server_busy creates_paused sandbox_busy
sandbox_failed too_many_requests rate_limited network_unverified key_limit size_restricted too_large
desktop_starting desktop_busy picture_too_large not_supported command_not_found
invalid_request output_expired server_unreachable server_error small_available is_directory not_directory
""".split())
_RETRY = {"start_limit", "sandbox_busy", "not_ready", "too_many_requests", "rate_limited", "network_unverified"}
_ID = re.compile(r"sbx_[\w-]+|[a-f0-9]{12}|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I | re.ASCII)


class GaaraError(Exception):
    max: Optional[int] = None
    needed_micros: Optional[int] = None
    credit_micros: Optional[int] = None
    _told = False

    def __init__(self, code: str, message: str, retry_after: Optional[float] = None,
                 limit: Optional[Union[str, int]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.limit: Optional[Union[str, int]] = limit
        self.retry_after_ms = None
        self.reason: Optional[str] = None
        self.window: Optional[str] = None
        self.sandbox_id: Optional[str] = None
        # Set when the error is about a command that ran, may have run or may still be running.
        self.command_id: Optional[str] = None


def _valid_id(identifier):
    return isinstance(identifier, str) and re.fullmatch(r"[\w-][\w.-]{0,255}", identifier, re.ASCII)


def _invalid(message):
    return GaaraError("invalid_request", message)


def _unexpected():
    return GaaraError("server_error", "Gaara returned an unexpected response.")


def _timeout():
    return GaaraError("timeout", "The Gaara request timed out.")


def _large():
    return GaaraError("too_large", "Files must be at most 8 MiB.")


def _encode(value):
    try:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    except (TypeError, ValueError):
        raise _invalid("Supply valid UTF-8 arguments.") from None


def _path(path):
    if isinstance(path, str):
        path = re.sub(r"/{2,}", "/", path)
        if path in ("/workspace", "/workspace/"):
            path = "."
        else:
            path = path.removeprefix("/workspace/")
    if not isinstance(path, str) or not path or "\0" in path or ".." in path.split("/") or path.startswith("/"):
        raise _invalid("Use a path in /workspace, such as notes.txt or /workspace/notes.txt.")
    try:
        return quote(path, safe="")
    except UnicodeError:
        raise _invalid("Supply a valid UTF-8 path.") from None


def _route(identifier):
    if not isinstance(identifier, str) or not identifier or identifier in (".", ".."):
        raise _unexpected()
    return "/" + quote(identifier, safe="")


# Our own scripts that go out with the caller's variables. A sentence may share words with them.
_SCRIPTS = []


def _repeats(text, body):
    """A refused command or variable must not come back in a message. Our own field names and scripts don't count."""
    values = [part for value in body.values() for part in (value if isinstance(value, list) else [value])]
    given = _encode([part for part in values if part not in _SCRIPTS])
    words = [re.sub(r"^\W+|\W+$", "", word) for gap in (r"\s+", r"\W+") for word in re.split(gap, str(text))]
    return any(len(word) > 3 and _encode(word)[1:-1] in given for word in words)


def _start_limit(data):
    return (data.get("code") == "start_limit" or
            data.get("code") == "too_many_requests" and data.get("reason") == "start_limit")


def _error(data, header, key, own=False):
    code = data.get("code")
    known = isinstance(code, str) and code in _KNOWN
    message = data.get("error")
    command = data.get("command_id")
    if not _valid_id(command) or key in command:
        command = None
    told = False
    start_limit = _start_limit(data)
    if not known or code in _FALLBACK or own or start_limit:
        text = message.strip() if isinstance(message, str) else ""
        # Match the CLI's limit in UTF-16 code units, including supplementary characters.
        safe = (key and 0 < len(text) < 400 and len(text.encode("utf-16-le", "surrogatepass")) // 2 < 400
                and key not in text and not re.search(r"\bHTTP\b|^\d{3}\b|[{}]|\b\w+_\w+\b", text, re.I | re.ASCII)
                and not any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in text))
        if own:
            told = bool(safe)
            message = text if safe else _FALLBACK.get("start_limit" if start_limit else code)
        elif known:
            message = text if safe else _FALLBACK["start_limit" if start_limit else code]
        elif safe and isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{1,39}", code) and key not in code:
            message = text
        else:
            error = _unexpected()
            error.command_id = command
            if "code" in data:
                error.retryable = False
            return error
    try:
        delay = float(header if header is not None else data.get("retry_after"))
    except (ValueError, TypeError, OverflowError):
        delay = None
    if delay is not None and (not math.isfinite(delay) or delay < 0):
        delay = None
    message = _NO_OUTPUT_YET if command and code == "not_ready" else _REASONS.get(code, message)
    if data.get("stop_reason"):
        message = _STOPPED.get(code, message)
    if code not in _REASONS and (not isinstance(message, str) or not message or key in message):
        message = "Gaara could not complete the request."
    limit = data.get("limit")
    error = GaaraError(code, message, delay, limit if type(limit) is int else None)
    error.command_id = command
    error._told = told
    if start_limit:
        error.reason = "start_limit"
        if data.get("window") in ("minute", "hour", "day"):
            error.window = data["window"]
    if not known:
        # A new refusal can share a name with a local failure such as timeout.
        error.retryable = False
    if code == "snapshot_limit":
        if isinstance(limit, str) and key not in limit:
            error.limit = limit
        if type(data.get("max")) is int and 0 <= data["max"] < 2**53:
            error.max = data["max"]
    if type(data.get("retry_after_ms")) is int and 0 <= data["retry_after_ms"] < 2**53:
        error.retry_after_ms = data["retry_after_ms"]
    if code == "low_credit":
        for key in ("needed_micros", "credit_micros"):
            amount = data.get(key)
            setattr(error, key, amount if type(amount) is int and abs(amount) < 2**53 else None)
    return error


def _read(response, binary, deadline, connection, max_bytes):
    length = response.length
    if length is not None and length > max_bytes:
        raise _large() if binary else _unexpected()
    if binary and (response.status != 200 or response.getheader("Content-Range") or
                   response.headers.get_content_type() != "application/octet-stream"):
        raise _unexpected()
    parts, size = [], 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timeout()
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        chunk = response.read1(min(65536, max_bytes + 1 - size))
        if not chunk:
            break
        size += len(chunk)
        if size > max_bytes:
            raise _large() if binary else _unexpected()
        parts.append(chunk)
        if binary:
            deadline = time.monotonic() + _WAKING
    if length is not None and size != length:
        raise http.client.IncompleteRead(b"", length - size)
    data = b"".join(parts)
    if binary:
        return data
    result = json.loads(data.decode("utf-8"))
    if not isinstance(result, dict):
        raise _unexpected()
    return result


def _early(conn, cause):
    """Return a refusal that arrived before the whole body was sent, or raise the lost connection."""
    try:
        conn.sock.settimeout(2)
        response = conn.getresponse()
        response.will_close = True  # Half a request was sent, so nobody may use this connection again.
        data = _read(response, False, time.monotonic() + 2, conn, 65536)
    except (AttributeError, GaaraError, OSError, http.client.HTTPException, ValueError):
        raise cause from None  # An AttributeError: another thread stopped the transfer and closed the socket.
    if response.status < 400 or not isinstance(data.get("code"), str):
        raise cause
    return response, data


from .snapshots import Snapshot, Snapshots


class Gaara:
    def __init__(self, api_key: Optional[str] = None, url: Optional[str] = None,
                 environment: Optional[str] = None):
        key = os.environ.get("GAARA_API_KEY") if api_key is None else api_key
        if key is None:
            key = ""
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]*", key):
            raise _invalid("Invalid API key.")
        self._key = key
        if environment is None:
            environment = os.environ.get("GAARA_ENVIRONMENT") or None
        if environment is not None and (not isinstance(environment, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9-]{0,39}", environment)):
            raise _invalid("Invalid environment name. Use letters, numbers and dashes.")
        self._environment = environment
        self._environment_until = 0.0
        if url is None:
            url = os.environ.get("GAARA_URL") or "https://app.gaara.sh"
        try:
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                    or "?" in url or "#" in url):
                raise ValueError
            self._host, self._port = parsed.hostname, parsed.port
        except (TypeError, ValueError, AttributeError):
            raise _invalid("Invalid Gaara URL.") from None
        self._connection = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        self._base = parsed.path.rstrip("/") + "/v1/sandboxes"
        self._authority = parsed.netloc
        self._several = None
        self.snapshots = Snapshots(self)

    def _supports_replay(self, deadline):
        # Not every server keeps command IDs. This probe is public.
        budget = min(0.9, deadline - time.monotonic())
        if budget <= 0:
            return False
        conn = self._connection(self._host, self._port, timeout=budget)
        try:
            conn.request("GET", "/api/config", headers=dict(_CLIENT))
            with conn.getresponse() as res:
                return res.status == 200 and _read(res, False, time.monotonic() + budget, conn, 65536).get("engine") is True
        except (GaaraError, http.client.HTTPException, OSError, ValueError):
            return False
        finally:
            conn.close()

    def config(self, deadline=None):
        return self._request("GET", "/api/config", config=True, deadline=deadline, max_json=65536)

    def _parallel_files(self):
        """Ask once whether the server takes several file requests for one sandbox at a time."""
        if self._several is None:
            from ._create_options import feature
            try:
                settings = self._request("GET", "/api/config", config="create", deadline=time.monotonic() + 2)
                self._several = feature(settings, "parallel_files")
            except GaaraError:
                self._several = False
        return self._several

    def _choose_environment(self, deadline, create):
        """Never send an environment to a server that would ignore it and use the default one."""
        if time.monotonic() >= self._environment_until:
            try:
                self._request("GET", "/api/config", config="create", deadline=min(deadline, time.monotonic() + 10))
                if time.monotonic() >= self._environment_until:
                    raise GaaraError("not_supported", "Environments aren't available for this account yet. "
                                     "Leave out environment and unset GAARA_ENVIRONMENT to go on without one.")
            except GaaraError as error:
                if create:  # It was never sent, so nothing can have been created.
                    error.retryable = False
                raise
        return {"Gaara-Environment": self._environment}

    def supports(self, word: str) -> bool:
        """Check an account feature without creating or waking a sandbox."""
        from ._create_options import feature
        return feature(self._request("GET", "/api/config", config="create"), word)

    def _request(self, method, path, body=None, *, binary=False, create=False, deadline=None,
                 replay=True, command=False, max_json=_MAX_FILE, config=False, create_key=None,
                 snapshots=False, sensitive=False, flight=None):
        # A flight lets a copy stop its requests and hear when to slow down.
        if deadline is None:
            deadline = time.monotonic() + (_READING if config else _WAKING)
        authenticate = not config or config == "create"
        if authenticate and not self._key:
            raise GaaraError("not_logged_in", "Supply an API key or set GAARA_API_KEY.")
        headers = dict(_CLIENT)
        if authenticate:
            headers["Authorization"] = "Bearer " + self._key
        if self._environment and not config:
            headers.update(self._choose_environment(deadline, create or create_key is not None))
        # Commands resumes live calls using the original job ID and offsets.
        live_command = command and not path.endswith("/exec")
        # These features guarantee create replay with the original key.
        # Callers supplying a key own their retry loop.
        guarded_create = create and create_key is None and any(k in body for k in ("timeout", "idle_timeout", "env", "labels"))
        safe = method == "GET" or guarded_create
        sensitive = sensitive or path.endswith("/env") or (isinstance(body, dict) and "env" in body)
        given = body if isinstance(body, dict) else {}
        changing_mode = method == "PATCH" and "mode" in body
        can_probe = method == "POST" and path.endswith("/exec") and body.get("command_id")
        retries = 0
        if create_key is not None:
            create = True
        making = create and (not path or path.endswith("/fork"))
        if create:
            headers["Idempotency-Key"] = create_key or str(uuid.uuid4())
        if body is not None:
            headers["Content-Type"] = "application/octet-stream" if binary else "application/json"
            if not binary:
                body = _encode(body)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _timeout()
            # http.client sends the body in one call. Allow an extra second
            # per 32 KiB and keep this budget separate from readiness retries.
            # Pieces of one copy share a slow connection.
            rate = 24000 / flight.share if flight else 32768
            budget = _WAKING + math.ceil(len(body or b"") / rate) if binary else remaining
            if create_key is not None:
                # Limit each copy attempt separately from the total retry budget.
                budget = min(20, budget)
            attempt_end = time.monotonic() + budget
            conn = self._connection(self._host, self._port, timeout=budget)
            create_sent = False
            started = time.monotonic()
            try:
                # Connect first, unless the caller keeps its connection. So below, a lost one was lost while sending.
                if flight:
                    flight.connect(conn)
                elif conn.sock is None:
                    conn.connect()
                base = self._base.removesuffix("sandboxes") + "snapshots" if snapshots else self._base
                early = data = None
                try:
                    conn.request(method, "/api/config" if config else base + path, body, headers)
                except (TimeoutError, socket.timeout):
                    raise
                except OSError as cause:
                    early, data = _early(conn, cause)
                else:
                    create_sent = create
                    if conn.sock is not None:
                        conn.sock.settimeout(max(0.001, attempt_end - time.monotonic()))
                with early or conn.getresponse() as response:
                    ok = 200 <= response.status < 300
                    limit = 65536 if config else 24 * 1024**2 if command else max_json
                    gateway = live_command and response.status >= 500
                    try:
                        if early is None:
                            data = _read(response, binary and ok and method == "GET", attempt_end, conn, limit)
                    except (GaaraError, ValueError):
                        if not gateway:
                            raise
                        data = {}
                    if gateway and (not data.get("code") or data.get("code") == "invalid_request"):
                        error = _unexpected()
                        error.retryable = True
                        raise error
                    if ok:
                        if self._environment and config == "create":
                            features = data.get("features")
                            on = isinstance(features, list) and "workspaces" in features
                            self._environment_until = time.monotonic() + 60 if on else 0.0
                        if isinstance(data, dict):
                            data.pop("env", None)
                            if isinstance(data.get("sandboxes"), list):
                                for box in data["sandboxes"]:
                                    if isinstance(box, dict):
                                        box.pop("env", None)
                        return data
                    if method == "POST" and path.endswith("/save") and data.get("code") == "sandbox_busy":
                        data["error"] = "Pause the sandbox with box.pause() before calling box.save()."
                        raise _error(data, response.getheader("Retry-After"), self._key)
                    if changing_mode and (data.get("code") == "not_supported" or
                                          response.status == 409 and data.get("code") != "sandbox_busy"):
                        reason = data.get("error")
                        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 400
                                or not reason.isprintable() or self._key in reason):
                            reason = "This server doesn't support that pause mode."
                        raise GaaraError("not_supported", reason)
                    # The service's own sentence about an order says when to try again, or why this time can't be chosen.
                    own = making and (data.get("code") in ("server_busy", "plan_required") or _start_limit(data)
                                      or sensitive and data.get("code") == "invalid_request"
                                      and given.get("auto_stop", "default") != "default")
                    if not replay or config or sensitive:
                        if not own or _repeats(data.get("error"), given):
                            data.pop("error", None)
                        if isinstance(data.get("limit"), str):
                            data.pop("limit")
                    header = response.getheader("Retry-After")
                    error = _error(data, header, self._key, own)
                    if live_command and data.get("code") == "server_error":
                        error.retryable = True
            except (TimeoutError, socket.timeout):
                if flight:
                    flight.check()
                if create_sent:
                    raise GaaraError("timeout", _LOST_CREATE) from None
                raise _timeout() from None
            except (OSError, http.client.IncompleteRead) as cause:
                conn.close()
                if flight:
                    flight.check()
                cut = isinstance(cause, (ConnectionResetError, ConnectionAbortedError,
                                         BrokenPipeError, http.client.IncompleteRead))
                if (cut and (not create or guarded_create) and replay and not live_command
                        and retries < 2 and time.monotonic() + 0.1 < deadline):
                    if not safe and can_probe:
                        safe = self._supports_replay(deadline)
                    if safe:
                        retries += 1
                        time.sleep(0.1 * retries)
                        continue
                host = self._authority.replace(self._key, "[redacted]") if self._key else self._authority
                error = GaaraError("server_unreachable", _LOST_CREATE if create_sent else "Can't reach " + host)
                error.network = True
                if not replay or sensitive or getattr(cause, "partial", None):
                    raise error from None
                if self._key and (self._key in repr(cause) or self._key in str(cause)):
                    raise error from None
                raise error from cause
            except (http.client.HTTPException, ValueError):
                if create_sent:
                    raise GaaraError("server_unreachable", _LOST_CREATE) from None
                raise _unexpected() from None
            finally:
                conn.close()
                if flight:
                    flight.release(conn)
            # A busy refusal guarantees no VM was made, even without replay
            # support. A missing reply still follows the network rules above.
            if (making and response.status in (429, 503)
                    and error.code == "server_busy" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", header or "")
                    and error.retry_after is not None and error.retry_after <= 20):
                delay = max(0.05, error.retry_after + random.random())
                if time.monotonic() + delay >= deadline:
                    raise error
                time.sleep(delay)
                continue
            delay = max(0.05, error.retry_after if error.retry_after is not None else 1)
            state_change = (error.code == "state_change_limit" and method == "POST"
                            and path.endswith(("/freeze", "/wake")))
            busy = error.code in _RETRY
            if flight and (response.status == 429 or error.code == "server_busy"):
                busy = True
                if error.retry_after is None and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]+)?", header or ""):
                    delay = max(0.05, float(header))
            if not replay or not (state_change or busy) or time.monotonic() + delay >= deadline:
                raise error
            if flight:
                flight.slow(started)
                flight.pause(delay)
            else:
                time.sleep(delay)

    def _given_up(self):
        """Harbor ends the wait for a sandbox when its trial is stopped."""
        return False

    def _ready(self, data, deadline, *, allow_failed=False, settings=None, verify=None):
        identifier = data.get("id")
        path = _route(identifier)
        while data.get("state") in ("starting", "waking"):
            if time.monotonic() + 1 >= deadline or self._given_up():
                raise _timeout()
            time.sleep(1)
            data = self._request("GET", path, deadline=min(deadline, time.monotonic() + 60),
                                 sensitive=bool(settings and "env" in settings))
            if verify:
                verify(data)
            if data.get("id") != identifier:
                raise _unexpected()
            if settings:
                from . import _create_options
                _create_options.confirm(self, data, settings)
        if not allow_failed and data.get("state") in ("failed", "damaged"):
            raise GaaraError("sandbox_failed", "The sandbox failed to start.")
        return data

    def create(self, name: Optional[str] = None, size: Optional[str] = None, *,
               mode: Optional[str] = None, idle_minutes: Optional[int] = None,
               timeout: Optional[int] = None, idle_timeout: Optional[int] = None,
               internet: Optional[bool] = None, from_snapshot: str = _UNSET,
               env: Optional[dict[str, str]] = None,
               labels: Optional[dict[str, str]] = None, gaara_sign_in: Optional[bool] = None,
               auto_stop: Optional[int] = _UNSET, _deadline=None) -> Sandbox:
        """From a snapshot, files and environment variables are copied as they are, including passwords
        and keys. The copy starts signed out of known logins.
        Omit internet to use the snapshot's saved setting. If unknown, internet access is off.
        Labels and time limits are not inherited. The new sandbox costs the usual rate.
        With gaara_sign_in=False, the gaara command inside the new sandbox isn't signed in.
        auto_stop is a number of seconds. Then the sandbox stops and keeps its files. None turns this off.
        """
        from . import _create_options, mode as pause

        deadline = min(time.monotonic() + _WAKING, _deadline if _deadline is not None else math.inf)
        body = {k: v for k, v in (("name", name), ("size", size)) if v is not None}
        if not all(isinstance(value, str) for value in body.values()):
            raise _invalid("Supply a name and size as text.")
        settings = _create_options.settings(timeout, idle_timeout, internet, env, labels, gaara_sign_in)
        settings.update(_create_options.auto_stop(auto_stop))
        body.update(settings)
        asked = None
        if mode is not None or idle_minutes is not None:
            # Only standby has idle minutes, so they alone choose it.
            asked = pause.setting("standby" if mode is None else mode, idle_minutes)
            body.update(asked)
        if from_snapshot is not _UNSET:
            return Sandbox(self, self.snapshots._restore(from_snapshot, body, asked, settings, deadline))
        config = _create_options.config(self, body)
        if asked:
            pause.available(self, asked, config)
        data = self._request("POST", "", body, create=True, deadline=deadline)
        if not isinstance(data.get("id"), str) or data["id"] in ("", ".", ".."):
            raise GaaraError("server_error", _LOST_CREATE)
        try:
            _create_options.confirm(self, data, settings)
            if "mode" in data:
                pause.verify(data, asked, name)
            # The order may have used up its time. Unless the caller gave a limit, the start gets as much again.
            end = time.monotonic() + _WAKING if _deadline is None else _deadline
            info = self._ready(data, end, settings=settings)
            pause.verify(info, asked, name)
            return Sandbox(self, info)
        except GaaraError as error:
            _create_options.unusable(error, data)
            raise

    def list(self, *, labels: Optional[dict[str, Optional[str]]] = None) -> list[Sandbox]:
        """Match all labels. None checks for the key alone. Don't put secrets in labels."""
        from . import _create_options
        tags = {} if labels is None else _create_options.labels(labels, filtering=True)
        query = urlencode([("label", key if value is None else key + ":" + value) for key, value in tags.items()])
        if tags:
            _create_options.require(self._request("GET", "/api/config", config="create"), "labels")
        boxes = self._request("GET", "?" + query if query else "").get("sandboxes")
        if not isinstance(boxes, list) or not all(isinstance(box, dict) for box in boxes):
            raise _unexpected()
        if tags:
            for box in boxes:
                actual = box.get("labels")
                if not isinstance(actual, dict) or any(not isinstance(actual.get(k), str) or
                                                       (v is not None and actual[k] != v) for k, v in tags.items()):
                    raise _unexpected()
        return [Sandbox(self, box) for box in boxes]

    def get(self, name_or_id: str) -> Sandbox:
        if not isinstance(name_or_id, str) or not name_or_id:
            raise _invalid("Supply a sandbox name or ID.")
        deadline = time.monotonic() + _WAKING
        identifier = name_or_id
        if not _ID.fullmatch(identifier):
            boxes = self.list()
            if not any(box.id == identifier for box in boxes):
                matches = [box for box in boxes if box.name == name_or_id]
                if not matches:
                    raise GaaraError("not_found", "Sandbox not found.")
                if len(matches) > 1:
                    raise _invalid("More than one sandbox has this name. Use a sandbox ID.")
                identifier = matches[0].id
        data = self._request("GET", _route(identifier), deadline=deadline)
        if data.get("id") != identifier:
            raise _unexpected()
        return Sandbox(self, self._ready(data, deadline, allow_failed=True))


from .files import FileOperations


class Files(FileOperations):

    def read(self, path: str) -> str:
        try:
            return self._invoke("GET", "/files/raw?path=" + _path(path), binary=True).decode("utf-8")
        except UnicodeDecodeError:
            raise _invalid("This file is not UTF-8 text. Use read_bytes().") from None

    def write(self, path: str, content: Union[str, bytes, bytearray, memoryview]) -> dict[str, Any]:
        if isinstance(content, str):
            try:
                content = content.encode("utf-8")
            except UnicodeError:
                raise _invalid("Supply valid UTF-8 text.") from None
        if isinstance(content, (bytearray, memoryview)):
            if memoryview(content).nbytes > _MAX_FILE:
                raise _large()
            content = bytes(content)
        if not isinstance(content, bytes):
            raise _invalid("Supply UTF-8 text or bytes.")
        if len(content) > _MAX_FILE:
            raise _large()
        result = self._invoke("PUT", "/files/raw?path=" + _path(path), content, binary=True)
        if result.get("written") is not True or result.get("bytes") != len(content):
            raise _unexpected()
        return result


class Sandbox:
    def __init__(self, client: Gaara, info: dict[str, Any]):
        self._client = client
        self.info = info
        self._path = _route(info.get("id"))
        from .commands import Commands
        self.commands = Commands(self._invoke)
        self.files = Files(self._invoke, self.commands, client._parallel_files)
        from .desktop import Desktop
        self.desktop = Desktop(self._invoke, client.config)

    def _invoke(self, method, suffix, *args, **kwargs):
        return self._client._request(method, self._path + suffix, *args, **kwargs)

    @property
    def id(self) -> str:
        return self.info["id"]

    @property
    def name(self) -> str:
        return self.info.get("name", "")

    @property
    def state(self) -> str:
        return self.info.get("state", "")

    @property
    def size(self) -> Optional[str]:
        return self.info.get("size")

    @property
    def mode(self) -> Optional[str]:
        return self.info.get("mode")

    @property
    def idle_minutes(self) -> Optional[int]:
        return self.info.get("idle_minutes")

    @property
    def expires_at(self) -> Optional[str]:
        return self.info.get("expires_at")

    @property
    def idle_timeout(self) -> Optional[int]:
        return self.info.get("idle_timeout")

    @property
    def idle_expires_at(self) -> Optional[str]:
        return self.info.get("idle_expires_at")

    @property
    def end_reason(self) -> Optional[str]:
        return self.info.get("end_reason")

    @property
    def internet(self) -> Optional[bool]:
        return self.info.get("internet")

    @property
    def charged_since(self) -> Optional[Union[str, int]]:
        return self.info.get("charged_since")

    @property
    def queue_position(self) -> Optional[int]:
        return self.info.get("queue_position")

    @property
    def stop_reason(self) -> Optional[str]:
        return self.info.get("stop_reason")

    @property
    def can_restart(self) -> Optional[bool]:
        return self.info.get("can_restart")

    @property
    def auto_stop(self) -> Optional[int]:
        """Seconds that each start gives, or None if the sandbox doesn't stop by itself."""
        return self.info.get("auto_stop")

    @property
    def run_until(self) -> Optional[str]:
        return self.info.get("run_until")

    @property
    def pause_reason(self) -> Optional[str]:
        return self.info.get("pause_reason")

    @property
    def stops_at(self) -> Optional[str]:
        return self.info.get("stops_at")

    @property
    def stops_in(self) -> Optional[int]:
        """Seconds left when this information was read. Read again with client.get()."""
        return self.info.get("stops_in")

    @property
    def stopped_at(self) -> Optional[str]:
        return self.info.get("stopped_at")

    @property
    def ends_at(self) -> Optional[str]:
        """From then on the sandbox can't run, and it is deleted with its files. Nothing moves this time."""
        return self.info.get("ends_at")

    @property
    def ends_in(self) -> Optional[int]:
        return self.info.get("ends_in")

    def set_mode(self, mode: str, idle_minutes: Optional[int] = None) -> dict[str, Any]:
        from . import mode as pause

        asked = pause.setting(mode, idle_minutes)
        self.info = pause.change(self._client, self._path, self.info, asked)
        pause.verify(self.info, asked, self.name)
        return self.info

    @property
    def labels(self) -> dict[str, str]:
        return self.info.get("labels", {})

    def _require(self, word):
        if not self._client.supports(word):
            raise GaaraError("not_supported", f"This server doesn't support {word}.")

    def _names(self, data, added=(), removed=()):
        from . import _create_options
        names = data.get("names")
        if not _create_options.names(names):
            raise _unexpected()
        if any(key not in names for key in added) or any(key in names for key in removed):
            raise GaaraError("server_error", "The server didn't confirm the environment change. Check env_names().")
        self.info["env_names"] = sorted(names)
        return list(self.info["env_names"])

    def env_names(self) -> list[str]:
        """Read variable names without waking the sandbox."""
        self._require("env")
        return self._names(self._invoke("GET", "/env"))

    def set_env(self, set: Optional[dict[str, str]] = None, unset: Optional[list[str]] = None) -> list[str]:
        """Change variables for future commands. This may wake the sandbox."""
        from . import _create_options
        values = _create_options.environment({} if set is None else set)
        remove = [] if unset is None else unset
        if (not _create_options.names(remove) or any(key in values for key in remove)
                or not (remove or values)):
            raise _invalid("Supply variables to set or names to unset without overlap.")
        remove = list(remove)
        data = self._put("env", {"set": values, "unset": remove})
        return self._names(data, values, remove)

    def _put(self, word, body):
        self._require(word)
        try:
            return self._invoke("PUT", "/" + word, body, replay=False)
        except GaaraError as error:
            if word == "env" and error.code == "not_supported":
                raise GaaraError(error.code, "This sandbox doesn't support environment variables. "
                                 "Create a new sandbox to use them.") from None
            if error.code not in ("server_unreachable", "server_error", "timeout"):
                raise
            message = ("The environment may have changed. Check in the sandbox before trying again." if word == "env"
                       else "The sandbox settings may have changed. Check client.get() before trying again.")
            raise GaaraError(error.code, message) from None

    def _change(self, word, body):
        from . import _create_options
        info = self._put(word, body)
        if info.get("id") != self.id:
            raise GaaraError("server_error", "Couldn't confirm the sandbox ID. Check client.get() before retrying.")
        field = _create_options.mismatch(info, body)
        if field:
            raise GaaraError("server_error", f"The server didn't confirm {field}. The change may have taken effect. "
                             "Check client.get() before retrying.")
        self.info = info
        return info

    def set_labels(self, labels: dict[str, str]) -> dict[str, Any]:
        """Replace all labels. Don't put secrets in labels."""
        from . import _create_options
        return self._change("labels", {"labels": _create_options.labels(labels)})

    def set_lifetime(self, *, timeout: Optional[int] = _UNSET, idle_timeout: Optional[int] = _UNSET) -> dict[str, Any]:
        """Change only the supplied limits. Pass None to remove a limit."""
        from . import _create_options
        return self._change("lifetime", _create_options.lifetime(timeout, idle_timeout, _UNSET))

    def run(self, command: Union[str, list[str], tuple[str, ...]], timeout: Optional[int] = None,
            *, root: bool = False, env: Optional[dict[str, str]] = None) -> dict[str, Any]:
        return self.commands.run(command, timeout, root=root, env=env)

    def pause(self) -> dict[str, Any]:
        return self._store("/freeze")

    def snapshot(self, name: Optional[str] = None) -> Snapshot:
        """A snapshot is currently free. Files and environment variables are copied as they are,
        including passwords and keys. Copies start signed out of known logins.
        The snapshot stores the internet setting. If unknown, internet access is off.
        Labels and time limits are not inherited.
        """
        return self._client.snapshots._take(self, name)

    def fork(self, name: Optional[str] = None, timeout: Optional[int] = None,
             idle_timeout: Optional[int] = None, *, internet: bool = _UNSET,
             gaara_sign_in: Optional[bool] = None, auto_stop: Optional[int] = _UNSET, _deadline=None) -> Sandbox:
        """A fork costs the usual sandbox rate. Files and environment variables are copied as they are,
        including passwords and keys. It starts signed out of known logins.
        Omit internet to inherit the source setting. If unknown, internet access is off.
        Labels and time limits are not inherited.
        With gaara_sign_in=False, the gaara command inside the copy isn't signed in.
        auto_stop works as in create(). It is not inherited.
        """
        if internet is not _UNSET and type(internet) is not bool:
            raise _invalid("Use true or false for internet.")
        deadline = min(time.monotonic() + _WAKING, _deadline if _deadline is not None else math.inf)
        return Sandbox(self._client, self._client.snapshots._fork(
            self.id, name, timeout, idle_timeout, None if internet is _UNSET else internet, deadline,
            gaara_sign_in, auto_stop))

    def save(self) -> dict[str, Any]:
        """Save a paused sandbox to disk. Call pause() first."""
        return self._store("/save")

    def _store(self, path):
        data = self._invoke("POST", path)
        if data.get("id") != self.id:
            raise _unexpected()
        self.info = data
        return data

    def wake(self) -> dict[str, Any]:
        deadline = time.monotonic() + _WAKING
        data = self._invoke("POST", "/wake", deadline=deadline)
        if data.get("id") != self.id:
            raise _unexpected()
        self.info = self._client._ready(data, deadline)
        return self.info

    def _order(self, word, body, deadline, lost):
        """Send one order, and send it again only with the same key, so that it counts once."""
        from .snapshots import _request
        self._require("auto-stop")
        data = _request(self._client, "POST", self._path + "/" + word, body, deadline=deadline,
                        lost=lost + " Check client.get() before trying again.")
        if data.get("id") != self.id:
            raise _unexpected()
        return data

    def extend(self, seconds: int) -> dict[str, Any]:
        """Add seconds to the time until this sandbox stops. A stopped one starts again with this time and costs money.
        The result has extended_by, the seconds that were really added: fewer at the end of the sandbox,
        and 0 if it doesn't stop by itself.
        """
        if type(seconds) is not int or seconds < 60:
            raise _invalid("Use a whole number of at least 60 seconds.")
        data = self._order("extend", {"seconds": seconds}, time.monotonic() + _WAKING, "The time may have been added.")
        # These describe the order and not the sandbox.
        self.info = {k: v for k, v in data.items()
                     if k not in ("extended_by", "cut_to_end", "started", "repeated", "message")}
        return data

    def start(self) -> dict[str, Any]:
        """Start a stopped sandbox with its own auto_stop. It costs money while it runs."""
        deadline = time.monotonic() + _WAKING
        data = self._order("start", {}, deadline, "The sandbox may be running and costing money.")
        self.info = self._client._ready(data, deadline)
        return self.info

    def delete(self) -> dict[str, Any]:
        """Delete the sandbox and its files for good. If its server doesn't answer right now, the result has
        "deletion": "waiting". The sandbox is off your list, and its files are deleted when the server is back.
        """
        return self._invoke("DELETE", "")
