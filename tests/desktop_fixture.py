"""The Python half of desktop.test.mjs."""

import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from gaara_sh import Gaara, GaaraError


def exercise():
    url = os.environ["GAARA_URL"]
    if urlsplit(url).hostname != "127.0.0.1":
        raise RuntimeError("Only loopback is allowed.")
    desktop = Gaara(api_key="fake", url=url).get("sbx_1").desktop
    private = "test-only-private"

    def error(code, fn, *args, lost=False, **kwargs):
        try:
            fn(*args, **kwargs)
        except GaaraError as exc:
            assert exc.code == code
            assert private not in str(exc)
            assert not lost or "may have happened" in exc.message
            return
        raise AssertionError("Expected " + code)

    first = desktop.screenshot()
    assert len(first.data) == 72 and first.screen_width == 8
    second = desktop.screenshot(max_width=2, max_height=2)
    assert second.width == 2
    desktop.click(first, 3, 2)
    desktop.double_click(second, 1, 0, "right")
    desktop.move(first, 3, 2)
    desktop.drag(first, (0, 1), (3, 2))
    desktop.scroll(first, 3, 2, -1, 2)
    desktop.type("雪" * 10000)
    result = desktop.key("ctrl+l", after={})
    desktop.click(result["picture"], 3, 2, "middle")
    assert desktop.windows() == {"windows": ["Editor", "雪"]}
    desktop.open_url(url)
    for fn, args in [(desktop.click, (None, 1, 1)), (desktop.click, (vars(first), 1, 1)),
                     (desktop.click, (second, 2, 1)), (desktop.move, (first, -1, 0)),
                     (desktop.drag, (first, (0, 1), (4, 2))), (desktop.scroll, (first, 0, 0, 1.1, 0)),
                     (desktop.type, ("x" * 10001,)), (desktop.open_url, ("file:///a",))]:
        error("invalid_request", fn, *args)
    error("invalid_request", desktop.screenshot, max_width=0)
    error("invalid_request", desktop.screenshot, format="gif")
    error("invalid_request", desktop.type, "x", after={"quality": 5})
    error("invalid_request", desktop.key, "ctrl+k", after=["max_width"])
    error("invalid_request", desktop.click, first, 3, 2, after={"format": "gif"})
    for code in ["invalid_request", "desktop_busy", "server_error", "server_unreachable", "server_error", "timeout"]:
        error(code, desktop.type, private, lost=code in ("server_error", "server_unreachable"))
    error("server_error", desktop.screenshot)
    error("sandbox_busy", desktop.windows)
    assert desktop.windows() == {"windows": []}
    error("server_error", desktop.windows)
    error("server_error", desktop.windows)
    error("not_supported", desktop.windows)


if __name__ == "__main__":
    exercise()
