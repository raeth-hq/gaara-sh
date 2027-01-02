"""Desktop actions use pixels from a particular screenshot of this sandbox."""

from __future__ import annotations

import base64
import binascii
import struct
import time
import weakref
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .client import _CREDIT, _READING, _REASONS, _WAKING, GaaraError

_PATH = "/desktop/actions"
_LIMIT = 8 * 1024 ** 2


def _invalid():
    return GaaraError("invalid_request", "Check the desktop action and its arguments.")


def _uncertain(code):
    return GaaraError(code, "The desktop action may have happened. Check the desktop before trying again.")


def _positive(n):
    return type(n) is int and 0 < n < 2**53


def _settings(options=None):
    if options is None:
        options = {}
    if not isinstance(options, dict) or any(key not in ("format", "max_width", "max_height") for key in options):
        raise _invalid()
    format = options.get("format", "png")
    max_width = options.get("max_width", 1280)
    max_height = options.get("max_height", 720)
    if format not in ("png", "jpeg") or not _positive(max_width) or not _positive(max_height):
        raise _invalid()
    return dict(format=format, max_width=max_width, max_height=max_height)


@dataclass(frozen=True, eq=False)
class Picture:
    width: int
    height: int
    screen_width: int
    screen_height: int
    format: str
    data: bytes = field(repr=False)


def _decode(picture, options):
    bad = GaaraError("server_error", "Gaara returned an invalid screenshot.")
    if not isinstance(picture, dict):
        raise bad
    w, h, sw, sh = (picture.get(k) for k in ("width", "height", "screen_width", "screen_height"))
    data = picture.get("data")
    if (not all(map(_positive, (w, h, sw, sh))) or w > min(sw, options["max_width"]) or
            h > min(sh, options["max_height"]) or picture.get("format") != options["format"] or
            not isinstance(data, str) or len(data) > 4 * ((_LIMIT + 2) // 3)):
        raise bad
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise bad from None
    if len(raw) > _LIMIT or base64.b64encode(raw).decode() != data:
        raise bad
    if options["format"] == "png":
        if (len(raw) < 57 or not raw.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") or
                struct.unpack(">II", raw[16:24]) != (w, h) or not raw.endswith(b"IEND\xaeB\x60\x82")):
            raise bad
    elif len(raw) < 20 or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
        raise bad
    return Picture(w, h, sw, sh, options["format"], raw)


class Desktop:
    def __init__(self, invoke, config):
        self._invoke = invoke
        self._config = config
        self._pictures = weakref.WeakSet()

    def _send(self, body, after=None):
        if after is not None:
            body["picture"] = _settings(after)
        deadline = time.monotonic() + _WAKING
        features = (self._config(time.monotonic() + _READING) or {}).get("features")
        if not isinstance(features, list) or "desktop" not in features:
            raise GaaraError("not_supported", "This server doesn't support the desktop.")
        while True:
            try:
                result = self._invoke("POST", _PATH, body, deadline=deadline, max_json=12 * 1024**2, replay=False)
                break
            except GaaraError as error:
                code = error.code
                if code in ("sandbox_busy", "not_ready"):
                    delay = max(0.05, error.retry_after if error.retry_after is not None else 1)
                    if time.monotonic() + delay < deadline:
                        time.sleep(delay)
                        if time.monotonic() < deadline:
                            continue
                if code == "desktop_starting":
                    delay = max(50, error.retry_after_ms if error.retry_after_ms is not None else 1000) / 1000
                    if time.monotonic() + delay >= deadline:
                        raise GaaraError("timeout", "The desktop took too long to start.") from None
                    time.sleep(delay)
                    continue
                if code in ("server_error", "server_unreachable", "timeout"):
                    raise _uncertain(code) from None
                # Never propagate the server's error string. It may echo typed text.
                message = {
                    "sandbox_busy": "This sandbox is busy. Please try again in a moment.",
                    "desktop_busy": "Someone has control of the desktop.",
                    "picture_too_large": "Request a picture under 8 MiB.",
                    "not_supported": "This sandbox has no desktop.",
                }.get(code, {**_REASONS, **_CREDIT}.get(code, "Gaara refused the desktop action."))
                raise GaaraError(code, message, error.retry_after, error.limit) from None
        if body["action"] == "screenshot" or after is not None:
            try:
                picture = _decode(result.get("picture"), body.get("picture", body))
            except GaaraError:
                if body["action"] == "screenshot":
                    raise
                raise _uncertain("server_error") from None
            self._pictures.add(picture)
            if body["action"] == "screenshot":
                return picture
            result["picture"] = picture
        return result

    def screenshot(self, *, format="png", max_width=1280, max_height=720) -> Picture:
        picture = _settings(dict(format=format, max_width=max_width, max_height=max_height))
        return self._send(dict(action="screenshot", **picture))

    def _pointer(self, action, picture, after, **args):
        if not isinstance(picture, Picture) or picture not in self._pictures:
            raise _invalid()
        w, h = picture.width, picture.height

        def inside(point):
            return (isinstance(point, (list, tuple)) and len(point) == 2 and
                    all(type(n) is int and 0 <= n < limit for n, limit in zip(point, (w, h))))

        if action == "drag":
            if not inside(args["start"]) or not inside(args["to"]):
                raise _invalid()
            args["from"] = list(args.pop("start"))
            args["to"] = list(args["to"])
        elif not inside((args["x"], args["y"])):
            raise _invalid()
        if action == "scroll" and not all(type(args[k]) is int and abs(args[k]) < 2**53 for k in ("dx", "dy")):
            raise _invalid()
        if "button" in args and args["button"] not in ("left", "middle", "right"):
            raise _invalid()
        return self._send(dict(action=action, width=w, height=h, **args), after)

    def click(self, picture: Picture, x: int, y: int, button="left", after=None):
        return self._pointer("click", picture, after, x=x, y=y, button=button)

    def double_click(self, picture: Picture, x: int, y: int, button="left", after=None):
        return self._pointer("double_click", picture, after, x=x, y=y, button=button)

    def drag(self, picture: Picture, start, to, after=None):
        return self._pointer("drag", picture, after, start=start, to=to)

    def move(self, picture: Picture, x: int, y: int, after=None):
        return self._pointer("move", picture, after, x=x, y=y)

    def scroll(self, picture: Picture, x: int, y: int, dx: int, dy: int, after=None):
        return self._pointer("scroll", picture, after, x=x, y=y, dx=dx, dy=dy)

    def type(self, text: str, after=None):
        if not isinstance(text, str) or len(text) > 10000:
            raise _invalid()
        return self._send(dict(action="type", text=text), after)

    def key(self, keys: str, after=None):
        if not isinstance(keys, str) or not keys:
            raise _invalid()
        return self._send(dict(action="key", keys=keys), after)

    def windows(self, after=None):
        result = self._send(dict(action="windows"), after)
        windows = result.setdefault("windows", [])
        if not isinstance(windows, list) or not all(isinstance(title, str) for title in windows):
            raise GaaraError("server_error", "Gaara returned an invalid window list.")
        return result

    def open_url(self, url: str, after=None):
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise _invalid()
        except ValueError:
            raise _invalid() from None
        return self._send(dict(action="open_url", url=url), after)
