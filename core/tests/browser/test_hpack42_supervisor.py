"""HPACK-42: dialog, frame and screenshot supervision against real Chromium.

Dialogs are triggered by real page JavaScript (``confirm``/``prompt``) and
answered by the supervisor's Playwright handler; frames come from real
same-origin and cross-origin iframes on two loopback servers; screenshots are
real PNG files written into an isolated directory.  No pixel data is ever
asserted out of a result — only metadata.
"""
from __future__ import annotations

import glob
import hashlib
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from atlas.browser_use.supervisor import (
    ORIGIN_CHANGED,
    ORIGIN_MISMATCH,
    BrowserSupervisor,
    SupervisionError,
)
from atlas.browser_use.vault import (
    MappingVaultStore,
    ObjectPageBackend,
    PlaywrightPageBackend,
    Vault,
    normalize_origin,
)

pytestmark = pytest.mark.unit

SECRET = "Supervisor-Leak-Canary-77"

MAIN_HTML = """<!doctype html>
<html><head><title>Supervised page</title></head>
<body>
  <h1>Main</h1>
  <iframe id="same" title="same-origin child" src="/frame"></iframe>
  <iframe id="cross" title="cross-origin child" src="__OTHER__"></iframe>
</body></html>"""

FRAME_HTML = """<!doctype html>
<html><head><title>Child frame</title></head>
<body><p id="child">child</p></body></html>"""


def _installed_chromium() -> str | None:
    base = os.environ.get("HOMEDRIVE", "C:") + os.environ.get("HOMEPATH", "")
    patterns = [
        base
        + r"\AppData\Local\ms-playwright\chromium_headless_shell-*"
        r"\chrome-headless-shell-win64\chrome-headless-shell.exe",
        base + r"\AppData\Local\ms-playwright\chromium-*\chrome-win64\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
        + r"\chromium-*\chrome-win64\chrome.exe",
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[-1]
    return None


@contextmanager
def _serve(pages: dict[str, str]) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            body = pages.get(urlsplit(self.path).path)
            if body is None:
                self.send_error(404)
                return
            payload = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.fixture(scope="module")
def chromium() -> Iterator[Any]:
    playwright = pytest.importorskip("playwright.sync_api")
    manager = None
    browser = None
    try:
        manager = playwright.sync_playwright().start()
        browser = manager.chromium.launch(
            headless=True, executable_path=_installed_chromium()
        )
    except Exception as exc:  # noqa: BLE001 - a missing binary is a documented skip
        if browser is not None:
            browser.close()
        if manager is not None:
            manager.stop()
        pytest.skip(f"Playwright Chromium 不可用：{type(exc).__name__}: {exc}")
    try:
        yield browser
    finally:
        browser.close()
        manager.stop()


@pytest.fixture(scope="module")
def framed_sites() -> Iterator[tuple[str, str]]:
    """``(main origin, other origin)`` with a cross-origin iframe in the main page."""
    with _serve({"/frame": FRAME_HTML}) as other:
        main_html = MAIN_HTML.replace("__OTHER__", other + "/frame")
        with _serve({"/main": main_html, "/frame": FRAME_HTML}) as main:
            yield main, other


def _vault_with_secret(*, origin: str = "") -> Vault:
    vault = Vault(
        store=MappingVaultStore(
            {
                Vault.secret_name("DIALOG", "origin"): origin or "http://127.0.0.1:1",
                Vault.secret_name("DIALOG", "password"): SECRET,
            }
        )
    )
    vault.register_secret(SECRET, handle="DIALOG")
    return vault


def _open(page: Any, url: str) -> None:
    page.goto(url, wait_until="load", timeout=30_000)


def test_dialogs_are_recorded_scrubbed_and_dismissed(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, _other = framed_sites
    vault = _vault_with_secret(origin=main)
    page = chromium.new_page()
    supervisor = BrowserSupervisor(
        PlaywrightPageBackend(page),
        vault=vault,
        allow_origins=[main],
        supervision_dir=tmp_path / "supervision",
        dialog_policy="auto_dismiss",
    )
    try:
        _open(page, main + "/main")
        installed = supervisor.install_dialog_guard()
        assert installed == {"installed": True, "already": False, "policy": "auto_dismiss"}
        assert supervisor.install_dialog_guard()["already"] is True

        assert page.evaluate("confirm('Delete " + SECRET + " now?')") is False
        dialogs = supervisor.capture_dialogs()
        assert len(dialogs) == 1
        event = dialogs[0]
        assert event["kind"] == "dialog"
        assert event["dialog_type"] == "confirm"
        assert event["handled"] is True
        assert event["action"] == "dismiss"
        assert event["message_contains_secret"] is True
        assert SECRET not in event["message"]
        assert "{{secret:BROWSER.LOGIN.DIALOG.PASSWORD}}" in event["message"]
        assert SECRET not in str(supervisor.events())
    finally:
        page.close()


def test_prompt_policy_accepts_a_safe_default_and_refuses_a_secret(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, _other = framed_sites
    vault = _vault_with_secret(origin=main)

    safe_page = chromium.new_page()
    safe = BrowserSupervisor(
        PlaywrightPageBackend(safe_page),
        vault=vault,
        allow_origins=[main],
        supervision_dir=tmp_path / "safe",
        dialog_policy="auto_accept",
    )
    try:
        _open(safe_page, main + "/main")
        assert safe.install_dialog_guard()["installed"] is True
        assert safe_page.evaluate("prompt('Your name?', 'Ada')") == "Ada"
        event = safe.capture_dialogs()[0]
        assert event["dialog_type"] == "prompt"
        assert event["action"] == "accept"
        assert event["message"] == "Your name?"
    finally:
        safe_page.close()

    leak_page = chromium.new_page()
    leak = BrowserSupervisor(
        PlaywrightPageBackend(leak_page),
        vault=vault,
        allow_origins=[main],
        supervision_dir=tmp_path / "leak",
        dialog_policy="auto_accept",
    )
    try:
        _open(leak_page, main + "/main")
        leak.install_dialog_guard()
        # Playwright's prompt answer would be the default value; it contains a
        # registered credential, so the supervisor must dismiss instead.
        assert leak_page.evaluate("prompt('Confirm token', '" + SECRET + "')") is None
        dialog = leak.events(kind="dialog")[0]
        assert dialog["action"] == "dismiss"
        assert dialog["refused_reason"] == "secret_in_prompt_answer"
        assert SECRET not in dialog["default_value"]
        security = leak.events(kind="security")
        assert security and security[0]["topic"] == "dialog_prompt_secret_refused"
        assert SECRET not in str(leak.events())
    finally:
        leak_page.close()


def test_record_only_policy_still_unblocks_the_page(chromium: Any, tmp_path: Path) -> None:
    with _serve({"/main": FRAME_HTML}) as main:
        page = chromium.new_page()
        supervisor = BrowserSupervisor(
            PlaywrightPageBackend(page),
            allow_origins=[main],
            supervision_dir=tmp_path / "record",
            dialog_policy="record_only",
        )
        try:
            _open(page, main + "/main")
            supervisor.install_dialog_guard()
            assert page.evaluate("confirm('Proceed?')") is False
            event = supervisor.capture_dialogs()[0]
            assert event["policy"] == "record_only"
            assert event["handled"] is True
            assert event["action"] == "dismiss"
        finally:
            page.close()


def test_event_buffer_is_bounded_and_clear_empties_it(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, _other = framed_sites
    page = chromium.new_page()
    supervisor = BrowserSupervisor(
        PlaywrightPageBackend(page),
        vault=_vault_with_secret(origin=main),
        allow_origins=[main],
        supervision_dir=tmp_path / "bounded",
        dialog_policy="auto_dismiss",
        event_capacity=3,
    )
    try:
        _open(page, main + "/main")
        supervisor.install_dialog_guard()
        for message in ["one", "two", "three", SECRET, "five"]:
            page.evaluate("confirm(" + repr(message) + ")")
        events = supervisor.events(kind="dialog")
        assert len(events) == 3  # deque(maxlen=3)
        assert "five" in events[-1]["message"]
        assert SECRET not in str(events)
        assert supervisor.clear() == 3
        assert supervisor.events() == []
    finally:
        page.close()


def test_frames_report_main_and_classify_cross_origin_as_blocked(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, other = framed_sites
    page = chromium.new_page()
    supervisor = BrowserSupervisor(
        PlaywrightPageBackend(page),
        allow_origins=[main],
        supervision_dir=tmp_path / "frames",
    )
    try:
        _open(page, main + "/main")
        frames = supervisor.frames()
        assert len(frames) >= 3
        main_frame = next(frame for frame in frames if frame["is_main"])
        assert main_frame["origin"] == normalize_origin(main)
        assert main_frame["title"] == "Supervised page"
        assert main_frame["allowed"] is True
        assert main_frame["status"] == "allowed"

        blocked = [frame for frame in frames if frame["origin"] == normalize_origin(other)]
        assert blocked, frames
        assert all(frame["allowed"] is False for frame in blocked)
        assert all(frame["status"] == "blocked" for frame in blocked)

        same_origin_children = [
            frame
            for frame in frames
            if frame["origin"] == normalize_origin(main) and not frame["is_main"]
        ]
        assert same_origin_children
        assert all(frame["allowed"] is True for frame in same_origin_children)
        assert any(frame["title"] == "Child frame" for frame in frames)

        assert supervisor.assert_origin(main) == normalize_origin(main)
        with pytest.raises(SupervisionError) as mismatch:
            supervisor.assert_origin(other)
        assert mismatch.value.code == ORIGIN_MISMATCH
        assert mismatch.value.details["actual"] == normalize_origin(main)

        # A frame-shape change is recorded once as a scrubbed event.
        assert supervisor.events(kind="frame")
        assert supervisor.origin() == normalize_origin(main)
    finally:
        page.close()


def test_screenshot_returns_metadata_only_in_an_isolated_directory(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, _other = framed_sites
    supervision = tmp_path / "screens"
    page = chromium.new_page()
    supervisor = BrowserSupervisor(
        PlaywrightPageBackend(page),
        allow_origins=[main],
        supervision_dir=supervision,
    )
    try:
        _open(page, main + "/main")
        result = supervisor.screenshot()
        assert result["success"] is True
        assert set(result) == {
            "success", "path", "bytes", "width", "height", "sha256",
            "captured_at", "origin",
        }
        assert not any(isinstance(value, (bytes, bytearray)) for value in result.values())
        assert result["origin"] == normalize_origin(main)

        path = Path(result["path"])
        assert path.exists()
        assert path.parent == supervision.resolve()
        payload = path.read_bytes()
        assert result["bytes"] == len(payload)
        assert result["sha256"] == hashlib.sha256(payload).hexdigest()
        assert (result["width"], result["height"]) == (1280, 720)
        assert result["captured_at"] <= time.time()

        event = supervisor.events(kind="screenshot")[0]
        assert event["sha256"] == result["sha256"]
        assert event["origin"] == normalize_origin(main)
    finally:
        page.close()


class _ShiftingBackend:
    """Real page + a current_url that reports a different origin after capture."""

    name = "shifting"

    def __init__(self, inner: PlaywrightPageBackend, urls: list[str]) -> None:
        self._inner = inner
        self._urls = list(urls)
        self._index = 0

    def evaluate(self, script: str, arg: Any = None) -> Any:
        return self._inner.evaluate(script, arg)

    def current_url(self) -> str:
        value = self._urls[min(self._index, len(self._urls) - 1)]
        self._index += 1
        return value

    def screenshot(self, path: str, *, full_page: bool = False) -> Any:
        return self._inner.screenshot(path, full_page=full_page)


def test_screenshot_is_discarded_when_the_origin_changes(
    chromium: Any, framed_sites: tuple[str, str], tmp_path: Path
) -> None:
    main, other = framed_sites
    supervision = tmp_path / "discard"
    page = chromium.new_page()
    try:
        _open(page, main + "/main")
        backend = _ShiftingBackend(
            PlaywrightPageBackend(page), [main + "/main", other + "/frame"]
        )
        supervisor = BrowserSupervisor(
            backend, allow_origins=[main], supervision_dir=supervision
        )
        result = supervisor.screenshot()
        assert result["success"] is False
        assert result["code"] == ORIGIN_CHANGED
        assert list(supervision.glob("*.png")) == []
        event = supervisor.events(kind="origin")[0]
        assert event["topic"] == "screenshot_origin_changed"
        assert event["before"] == normalize_origin(main)
        assert event["after"] == normalize_origin(other)
    finally:
        page.close()


def test_dialog_guard_is_fail_closed_without_an_event_capable_backend() -> None:
    backend = ObjectPageBackend(
        {"evaluate": lambda script, arg=None: {}, "url": "http://127.0.0.1:9/"},
        name="rest-only",
    )
    supervisor = BrowserSupervisor(backend)
    result = supervisor.install_dialog_guard()
    assert result["installed"] is False
    assert result["code"] == "SUPERVISION_DIALOGS_UNAVAILABLE"
    assert supervisor.capture_dialogs() == []
    assert supervisor.events() == []


def test_screenshot_without_a_capture_api_is_refused(tmp_path: Path) -> None:
    backend = ObjectPageBackend(
        {"evaluate": lambda script, arg=None: {}, "url": "http://127.0.0.1:9/"},
        name="rest-only",
    )
    result = BrowserSupervisor(backend, supervision_dir=tmp_path / "no-capture").screenshot()
    assert result["success"] is False
    assert result["code"] == "SUPERVISION_SCREENSHOT_UNAVAILABLE"
