"""PACK-32: unified browser runtime, owner reclamation and extension-bridge security.

All tests are unit-lane: no external network, no real user browser, and every
driver/bridge seam is either in-process or a fake.  The one optional exception
is the Playwright smoke, which skips when the browser binary is unavailable; it
opens a loopback static page in an isolated headless Chromium.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from atlas.api import browser_router as browser_router_module
from atlas.browser_use import (
    BrowserOwner,
    BrowserSessionError,
    BrowserUseRuntime,
    ExtensionDriver,
    HttpDriver,
    PlaywrightDriver,
    SessionResources,
    is_safe_navigation_url,
    normalize_navigation_url,
    set_runtime,
)
from atlas.browser_use.drivers import BaseHandle
from atlas.browser_use.ownership import _close_value
from atlas.browser_use.runtime import resolve_backend_name


# ---------------------------------------------------------------------------
# Fixtures / fakes
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def fresh_runtime() -> Iterator[None]:
    set_runtime(None)
    yield
    set_runtime(None)


@pytest.fixture(autouse=True)
def clean_user_settings() -> Iterator[None]:
    from atlas.config import USER_SETTINGS_PATH, save_user_settings

    save_user_settings({}, USER_SETTINGS_PATH)
    yield
    save_user_settings({}, USER_SETTINGS_PATH)


class FakeHandle(BaseHandle):
    driver_name = "fake"

    def __init__(self, owner: BrowserOwner, driver: FakeDriver) -> None:
        super().__init__(owner)
        self.driver = driver
        self.navigations: list[str] = []

    async def navigate(self, url: str) -> dict[str, Any]:
        self._ensure_open()
        self.navigations.append(url)
        self.driver.active += 1
        self.driver.max_active = max(self.driver.max_active, self.driver.active)
        try:
            if self.driver.navigate_delay:
                await asyncio.sleep(self.driver.navigate_delay)
            final = self.driver.final_url or url
            return {"success": True, "url": final, "final_url": final, "title": "Fake page"}
        finally:
            self.driver.active -= 1

    async def snapshot(self) -> dict[str, Any]:
        self._ensure_open()
        return {"success": True, "url": self.driver.final_url or "", "title": "Fake page"}

    async def click(self, ref: str) -> dict[str, Any]:
        self._ensure_open()
        self.driver.clicks.append(ref)
        return {"success": True, "clicked": ref}

    async def type(self, ref: str, text: str) -> dict[str, Any]:
        self._ensure_open()
        self.driver.typed.append((ref, text))
        return {"success": True, "typed": ref}

    async def _shutdown(self) -> None:
        self.driver.closed += 1
        if self.driver.close_error:
            raise RuntimeError("simulated close failure")


class FakeDriver:
    name = "fake"

    def __init__(self) -> None:
        self.open_count = 0
        self.closed = 0
        self.handles: list[FakeHandle] = []
        self.final_url = ""
        self.fail_open = False
        self.close_error = False
        self.navigate_delay = 0.0
        self.active = 0
        self.max_active = 0
        self.clicks: list[str] = []
        self.typed: list[tuple[str, str]] = []
        self.open_gate: asyncio.Event | None = None
        self.opening = asyncio.Event()

    async def open(self, owner: BrowserOwner, *, options: dict[str, Any]) -> FakeHandle:
        del options
        self.open_count += 1
        if self.open_gate is not None:
            self.opening.set()
            await self.open_gate.wait()
        if self.fail_open:
            raise BrowserSessionError("simulated open failure", "BROWSER_DRIVER_UNAVAILABLE")
        handle = FakeHandle(owner, self)
        self.handles.append(handle)
        return handle


def fake_runtime(**kwargs: Any) -> tuple[BrowserUseRuntime, FakeDriver]:
    driver = FakeDriver()
    runtime = BrowserUseRuntime(
        drivers={"fake": driver}, settings_provider=lambda: {},
        backend_probe=lambda: {"connected": False, "generation": 0}, **kwargs,
    )
    return runtime, driver


def owner(session: str = "sess-1", run: str = "run-1", task: str = "") -> BrowserOwner:
    return BrowserOwner(session, run, task)


# ---------------------------------------------------------------------------
# URL policy
# ---------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini",
    "file://localhost/etc/passwd",
    "javascript:alert(document.cookie)",
    "JaVaScRiPt:alert(1)",
    "  javascript:alert(1)  ",
    "java\nscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "blob:https://example.com/2f0d",
    "about:blank",
    "view-source:https://example.com",
    "chrome://settings",
    "chrome-extension://abc/page.html",
    "filesystem:https://example.com/temporary/x",
    "ws://127.0.0.1:8766/extension",
    "example.com/login",
    "//example.com/login",
    "http://",
    "https://exa mple.com/",
    "https://example.com:99999/",
    "https://example.com\\@evil.example/",
])
def test_navigation_policy_rejects_local_and_pseudo_protocols(url: str) -> None:
    with pytest.raises(BrowserSessionError) as caught:
        normalize_navigation_url(url)
    assert caught.value.code == "BROWSER_URL_REJECTED"
    assert is_safe_navigation_url(url) is False
    # The rejection names the offending URL without inventing a repaired one.
    assert caught.value.details.get("url")


@pytest.mark.unit
@pytest.mark.parametrize(("url", "expected"), [
    ("https://example.com/a?b=1#c", "https://example.com/a?b=1#c"),
    ("  HTTP://EXAMPLE.COM:8443/x  ", "http://EXAMPLE.COM:8443/x"),
    ("http://127.0.0.1:9/health", "http://127.0.0.1:9/health"),
])
def test_navigation_policy_accepts_http_and_https(url: str, expected: str) -> None:
    assert normalize_navigation_url(url) == expected
    assert is_safe_navigation_url(url) is True


@pytest.mark.unit
async def test_navigate_rejects_dangerous_url_before_driver_dispatch() -> None:
    runtime, driver = fake_runtime()
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.navigate(owner(), "file:///C:/Windows/win.ini")
    assert caught.value.code == "BROWSER_URL_REJECTED"
    assert driver.open_count == 0
    assert runtime.stats()["resources"]["owners"] == 0


@pytest.mark.unit
async def test_redirect_to_dangerous_scheme_tears_down_session() -> None:
    runtime, driver = fake_runtime()
    driver.final_url = "file:///C:/Windows/win.ini"
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.open(owner(), url="https://example.com/", backend="fake")
    assert caught.value.code == "BROWSER_URL_REJECTED"
    assert caught.value.details.get("final_url") == "file:///C:/Windows/win.ini"
    assert driver.closed == 1
    stats = runtime.stats()["resources"]
    assert stats["owners"] == 0 and stats["open_resources"] == 0


# ---------------------------------------------------------------------------
# SessionResources ownership / release
# ---------------------------------------------------------------------------
@pytest.mark.unit
async def test_owners_get_isolated_handles_and_foreign_access_is_refused() -> None:
    runtime, driver = fake_runtime()
    first = await runtime.open(owner("s1", "r1"), backend="fake")
    second = await runtime.open(owner("s2", "r1"), backend="fake")
    assert first["driver"] == second["driver"] == "fake"
    assert driver.open_count == 2
    handle = runtime._resources.resource_for(owner("s1", "r1"))
    assert handle is not None
    with pytest.raises(BrowserSessionError) as caught:
        handle.verify_owner(owner("s2", "r1"))
    assert caught.value.code == "BROWSER_FOREIGN_SESSION"
    assert await runtime.close(owner("s1", "r1")) is True
    assert driver.closed == 1
    assert len(runtime.ownership()) == 1


@pytest.mark.unit
async def test_exclusive_resources_lock_other_owners_until_release() -> None:
    driver = FakeDriver()
    resources: SessionResources[FakeHandle] = SessionResources(
        lambda item: driver.open(item, options={}), exclusive=True,
    )
    await resources.acquire(owner("s1", "r1"))
    with pytest.raises(BrowserSessionError) as caught:
        await resources.acquire(owner("s2", "r1"))
    assert caught.value.code == "BROWSER_LOCKED"
    assert resources.available(owner("s1", "r1")) is True
    await resources.close(owner("s1", "r1"))
    handle = await resources.acquire(owner("s2", "r1"))
    assert handle.owner == owner("s2", "r1")
    await resources.close(owner("s2", "r1"))


@pytest.mark.unit
async def test_close_is_idempotent_and_zeroes_ownership() -> None:
    runtime, driver = fake_runtime()
    await runtime.open(owner(), backend="fake")
    assert await runtime.close(owner()) is True
    assert await runtime.close(owner()) is False
    assert driver.closed == 1
    stats = runtime.stats()["resources"]
    assert stats["owners"] == 0 and stats["open_resources"] == 0
    assert runtime.ownership() == []


@pytest.mark.unit
async def test_release_run_does_not_touch_other_runs() -> None:
    runtime, driver = fake_runtime()
    for session in ("s1", "s2"):
        await runtime.open(owner(session, "run-a"), backend="fake")
    await runtime.open(owner("s3", "run-b"), backend="fake")
    assert await runtime.release_run("run-a") == 2
    remaining = runtime.ownership()
    assert [item["session_id"] for item in remaining] == ["s3"]
    assert driver.closed == 2
    assert await runtime.release_session("s3") == 1
    assert runtime.ownership() == []


@pytest.mark.unit
async def test_idle_reclamation_uses_the_session_clock() -> None:
    driver = FakeDriver()
    clock = {"now": 0.0}
    resources: SessionResources[FakeHandle] = SessionResources(
        lambda item: driver.open(item, options={}),
        idle_timeout=100.0, clock=lambda: clock["now"],
    )
    await resources.acquire(owner("s1", "r1"))
    assert await resources.reap_idle(now=99.0) == []
    clock["now"] = 101.0
    reclaimed = await resources.reap_idle()
    assert [item.session_id for item in reclaimed] == ["s1"]
    assert resources.stats()["owners"] == 0
    assert driver.closed == 1


@pytest.mark.unit
async def test_background_reaper_reclaims_an_idle_owner() -> None:
    runtime, driver = fake_runtime(idle_timeout=0.05)
    await runtime.open(owner(), backend="fake")
    await asyncio.sleep(0.35)
    stats = runtime.stats()["resources"]
    assert stats["owners"] == 0 and stats["open_resources"] == 0
    assert driver.closed == 1


@pytest.mark.unit
async def test_cleanup_failure_retains_ownership_and_retry_succeeds() -> None:
    runtime, driver = fake_runtime()
    await runtime.open(owner(), backend="fake")
    driver.close_error = True
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.close(owner())
    assert caught.value.code == "BROWSER_CLEANUP_FAILED"
    stats = runtime.stats()["resources"]
    assert stats["owners"] == 1 and stats["open_resources"] == 1
    driver.close_error = False
    assert await runtime.close(owner()) is True
    assert runtime.stats()["resources"]["owners"] == 0


@pytest.mark.unit
async def test_failed_open_rolls_back_the_reservation_and_retry_works() -> None:
    runtime, driver = fake_runtime()
    driver.fail_open = True
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.open(owner(), backend="fake")
    assert caught.value.code == "BROWSER_DRIVER_UNAVAILABLE"
    assert runtime.stats()["resources"]["owners"] == 0
    driver.fail_open = False
    await runtime.open(owner(), backend="fake")
    assert runtime.stats()["resources"]["owners"] == 1
    assert await runtime.close(owner()) is True


@pytest.mark.unit
async def test_operations_on_one_owner_are_serialized() -> None:
    runtime, driver = fake_runtime()
    driver.navigate_delay = 0.05
    await runtime.open(owner(), backend="fake")
    await asyncio.gather(
        runtime.navigate(owner(), "https://example.com/a"),
        runtime.navigate(owner(), "https://example.com/b"),
    )
    assert driver.max_active == 1
    assert driver.handles[0].navigations == [
        "https://example.com/a", "https://example.com/b",
    ]


@pytest.mark.unit
async def test_close_cancels_a_pending_open_and_releases_the_owner() -> None:
    runtime, driver = fake_runtime()
    driver.open_gate = asyncio.Event()
    pending = asyncio.create_task(runtime.open(owner(), backend="fake"))
    await asyncio.wait_for(driver.opening.wait(), timeout=2.0)
    assert await runtime.close(owner()) is True
    with pytest.raises(BrowserSessionError) as caught:
        await asyncio.wait_for(pending, timeout=2.0)
    assert caught.value.code == "BROWSER_CLOSED"
    assert runtime.stats()["resources"]["owners"] == 0
    assert runtime.stats()["resources"]["pending_opens"] == 0


@pytest.mark.unit
async def test_dispose_releases_every_owner_idempotently() -> None:
    runtime, driver = fake_runtime()
    await runtime.open(owner("s1", "r1"), backend="fake")
    await runtime.open(owner("s2", "r2"), backend="fake")
    await runtime.shutdown()
    await runtime.shutdown()
    assert driver.closed == 2
    assert runtime.stats()["resources"]["owners"] == 0
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.open(owner("s3", "r3"), backend="fake")
    assert caught.value.code == "BROWSER_OWNER_NOT_LIVE"


@pytest.mark.unit
async def test_resource_close_accepts_sync_and_async_closers() -> None:
    class SyncCloser:
        closed = 0

        def close(self) -> None:
            self.closed += 1

    class AsyncCloser:
        closed = 0

        async def aclose(self) -> None:
            self.closed += 1

    sync_closer, async_closer = SyncCloser(), AsyncCloser()
    await _close_value(sync_closer)
    await _close_value(async_closer)
    assert sync_closer.closed == 1 and async_closer.closed == 1


# ---------------------------------------------------------------------------
# Runtime backends / provider slot
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_provider_slot_is_exclusive() -> None:
    runtime = BrowserUseRuntime(settings_provider=lambda: {}, reaper=False)
    runtime.register_provider("playwright")
    assert runtime.provider_name == "playwright"
    with pytest.raises(BrowserSessionError) as caught:
        runtime.register_provider("extension")
    assert caught.value.code == "BROWSER_LOCKED"
    assert runtime.unregister_provider("other") is False
    assert runtime.unregister_provider() is True
    runtime.register_provider("extension")
    assert runtime.provider_name == "extension"


@pytest.mark.unit
@pytest.mark.parametrize(("requested", "settings", "connected", "expected"), [
    ("auto", {}, False, "playwright"),
    ("auto", {}, True, "extension"),
    ("auto", {"cdp_url": "http://127.0.0.1:9222"}, False, "cdp"),
    ("standalone", {}, True, "playwright"),
    ("copied-profile", {}, False, "playwright"),
    ("extension", {}, False, "extension"),
    ("cdp", {"cdp_url": ""}, False, "cdp"),
    (None, {"mode": "extension"}, False, "extension"),
])
def test_backend_resolution_follows_settings(
    requested: str | None, settings: dict[str, Any], connected: bool, expected: str,
) -> None:
    assert resolve_backend_name(requested, settings, extension_connected=connected) == expected


@pytest.mark.unit
def test_cdp_backend_without_endpoint_is_a_driver_failure() -> None:
    runtime = BrowserUseRuntime(settings_provider=lambda: {}, reaper=False)
    with pytest.raises(BrowserSessionError) as caught:
        runtime._driver_for("cdp", {}, {})
    assert caught.value.code == "BROWSER_DRIVER_UNAVAILABLE"


@pytest.mark.unit
async def test_extension_driver_uses_the_single_connection_generation() -> None:
    calls: list[tuple[str, dict[str, Any], str | None]] = []
    state = {"connected": True, "generation": 7}

    def status() -> dict[str, Any]:
        return dict(state)

    def call(action: str, args: dict[str, Any], *, task_id: str | None = None) -> dict[str, Any]:
        calls.append((action, dict(args), task_id))
        return {"success": True, "data": {"url": args.get("url", ""), "title": "Extension"}}

    driver = ExtensionDriver(call=call, status=status)
    runtime = BrowserUseRuntime(
        drivers={"extension": driver}, settings_provider=lambda: {},
        backend_probe=status, reaper=False,
    )
    opened = await runtime.open(owner("s1", "r1", "task-9"), backend="extension",
                                url="https://example.com/")
    assert opened["driver"] == "extension"
    assert calls[-1][0] == "browser_navigate" and calls[-1][2] == "task-9"
    # A reconnect is a different connection: the old owner must not keep using it.
    state["generation"] = 8
    with pytest.raises(BrowserSessionError) as caught:
        await runtime.snapshot(owner("s1", "r1", "task-9"))
    assert caught.value.code == "BROWSER_CLOSED"
    await runtime.close(owner("s1", "r1", "task-9"))
    assert runtime.ownership() == []


@pytest.mark.unit
async def test_extension_driver_refuses_when_disconnected() -> None:
    driver = ExtensionDriver(call=lambda *a, **k: {}, status=lambda: {"connected": False})
    with pytest.raises(BrowserSessionError) as caught:
        await driver.open(owner(), options={})
    assert caught.value.code == "BROWSER_DRIVER_UNAVAILABLE"


# ---------------------------------------------------------------------------
# Extension bridge: origin, pairing backoff, heartbeat
# ---------------------------------------------------------------------------
class _FakeSocket:
    def __init__(self, messages: list[Any], origin: str | None = None) -> None:
        self._messages = list(messages)
        self.request = SimpleNamespace(headers={"Origin": origin} if origin else {})
        self.sent: list[dict[str, Any]] = []
        self.closed: list[tuple[int, str]] = []

    def __aiter__(self) -> _FakeSocket:
        self._iterator = iter(self._messages)
        return self

    async def __anext__(self) -> str:
        try:
            item = next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration from None
        return item if isinstance(item, str) else json.dumps(item)

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from atlas.engine.tools import browser_extension_bridge as bridge_module

    bridge_module.stop_server()
    with bridge_module._LOCK:
        bridge_module._SOCKET = None
        bridge_module._LAST_SEEN = 0.0
        bridge_module._PAIR_FAILURES = 0
        bridge_module._PAIR_LOCK_UNTIL = 0.0
        bridge_module._PAIR_LOCK_LEVEL = 0
        bridge_module._CONNECTION_GENERATION = 0
        bridge_module._PENDING.clear()
    monkeypatch.setattr(bridge_module, "_ensure_code", lambda: "123456")
    monkeypatch.setattr(bridge_module, "_rotate_pairing_code", lambda: "654321")
    monkeypatch.setattr(bridge_module, "_save_browser_settings", lambda update: {})
    monkeypatch.setattr(bridge_module, "_browser_settings", lambda: {"extension_token": "tok"})
    yield bridge_module
    bridge_module.stop_server()
    bridge_module.disconnect()


@pytest.mark.unit
def test_bridge_origin_allowlist_defaults_to_extension_schemes(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(bridge._ORIGINS_ENV, raising=False)
    monkeypatch.delenv(bridge._ALLOW_MISSING_ORIGIN_ENV, raising=False)
    assert bridge._origin_allowed("chrome-extension://abcdefghijklmnop") is True
    assert bridge._origin_allowed("moz-extension://uuid") is True
    assert bridge._origin_allowed("edge-extension://id") is True
    assert bridge._origin_allowed("https://evil.example") is False
    assert bridge._origin_allowed("http://127.0.0.1:5173") is False
    assert bridge._origin_allowed("") is False
    policy = bridge.origin_policy()
    assert policy["wildcard_allowed"] is False
    assert "*" not in policy["allowed_origins"]


@pytest.mark.unit
def test_bridge_origin_allowlist_is_configurable_but_never_wildcard(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        bridge._ORIGINS_ENV,
        "https://local.atlas.example, chrome-extension://fixed-id, *",
    )
    assert bridge._origin_allowed("https://local.atlas.example") is True
    assert bridge._origin_allowed("chrome-extension://fixed-id") is True
    assert bridge._origin_allowed("chrome-extension://other-id") is False
    assert bridge._origin_allowed("https://random.example") is False
    assert "*" not in bridge.origin_policy()["allowed_origins"]


@pytest.mark.unit
def test_bridge_origin_missing_is_rejected_unless_explicitly_allowed(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(bridge._ORIGINS_ENV, raising=False)
    monkeypatch.delenv(bridge._ALLOW_MISSING_ORIGIN_ENV, raising=False)
    assert bridge._origin_allowed("") is False
    monkeypatch.setenv(bridge._ALLOW_MISSING_ORIGIN_ENV, "1")
    assert bridge._origin_allowed("") is True


@pytest.mark.unit
async def test_bridge_handshake_rejects_bad_origin_and_accepts_extension(
    bridge: Any,
) -> None:
    class Connection:
        def __init__(self) -> None:
            self.response: tuple[int, str] | None = None

        def respond(self, status: int, text: str) -> tuple[int, str]:
            self.response = (int(status), text)
            return self.response

    bad = Connection()
    bad_request = SimpleNamespace(headers={"Origin": "https://evil.example"})
    assert await _maybe_await(bridge._process_request(bad, bad_request)) == (
        403, "Atlas browser bridge: origin not allowed\n",
    )
    good = Connection()
    good_request = SimpleNamespace(headers={"Origin": "chrome-extension://abcdef"})
    assert bridge._process_request(good, good_request) is None
    assert good.response is None


async def _maybe_await(value: Any) -> Any:
    if asyncio.isfuture(value) or asyncio.iscoroutine(value):
        return await value
    return value


@pytest.mark.unit
async def test_bridge_pairing_locks_with_exponential_backoff(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rotated: list[str] = []
    monkeypatch.setattr(bridge, "_rotate_pairing_code", lambda: rotated.append("x") or "654321")
    await bridge._handle_socket(_FakeSocket(
        [{"type": "pair", "code": "000000"}] * 5, origin="chrome-extension://abc",
    ))
    assert rotated == ["x"]
    assert bridge._PAIR_FAILURES == 0
    first_window = bridge._PAIR_LOCK_UNTIL - time.monotonic()
    assert 20.0 < first_window <= 30.0
    assert bridge._PAIR_LOCK_LEVEL == 1

    # The next exhausted window doubles the lock instead of resetting the guard.
    with bridge._LOCK:
        bridge._PAIR_LOCK_UNTIL = 0.0
    await bridge._handle_socket(_FakeSocket(
        [{"type": "pair", "code": "000000"}] * 5, origin="chrome-extension://abc",
    ))
    second_window = bridge._PAIR_LOCK_UNTIL - time.monotonic()
    assert 50.0 < second_window <= 60.0
    assert bridge._PAIR_LOCK_LEVEL == 2
    assert rotated == ["x", "x"]

    locked = _FakeSocket([{"type": "pair", "code": "123456"}], origin="chrome-extension://abc")
    await bridge._handle_socket(locked)
    assert locked.sent and locked.sent[0]["ok"] is False
    assert locked.sent[0]["code"] == "PAIR_LOCKED"
    assert "过多" in locked.sent[0]["error"]
    assert bridge._SOCKET is None
    with bridge._LOCK:
        bridge._PAIR_LOCK_UNTIL = 0.0


@pytest.mark.unit
async def test_bridge_ping_refreshes_liveness_only_for_the_authenticated_socket(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(bridge._HEARTBEAT_ENV, "0.5")
    authenticated = _FakeSocket([{"type": "ping"}], origin="chrome-extension://abc")
    with bridge._LOCK:
        bridge._SOCKET = authenticated
        bridge._LAST_SEEN = 0.0
    await bridge._handle_socket(authenticated)
    assert bridge._LAST_SEEN > 0.0

    # An idle authenticated connection past the window reads as disconnected.
    with bridge._LOCK:
        bridge._SOCKET = authenticated
        bridge._LAST_SEEN = time.monotonic() - 1.0
    assert bridge.is_connected() is False
    with bridge._LOCK:
        bridge._LAST_SEEN = time.monotonic()
    assert bridge.is_connected() is True

    with bridge._LOCK:
        bridge._SOCKET = object()
        bridge._LAST_SEEN = 0.0
    unauthenticated = _FakeSocket(
        [{"type": "ping"}, {"id": "x", "result": {}}], origin="chrome-extension://abc",
    )
    await bridge._handle_socket(unauthenticated)
    assert bridge._LAST_SEEN == 0.0


@pytest.mark.unit
def test_bridge_connection_generation_changes_on_disconnect(
    bridge: Any,
) -> None:
    socket_one = object()
    generation_one = bridge._adopt_socket(socket_one)
    assert bridge.connection_generation() == generation_one
    bridge.disconnect()
    assert bridge.connection_generation() > generation_one
    generation_two = bridge._adopt_socket(object())
    assert generation_two > generation_one


@pytest.mark.unit
def test_bridge_status_only_connection_info_does_not_start_the_server(
    bridge: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    started: list[bool] = []
    monkeypatch.setattr(bridge, "_ensure_server", lambda: started.append(True))
    monkeypatch.setattr(bridge, "_PORT", 18766)
    info = bridge.connection_info(start=False)
    assert started == []
    assert info["url"].endswith(":18766/extension")
    assert {"pairing_code", "connected", "controller", "server_running",
            "origin_policy", "extension_path"} <= set(info)
    assert info["server_running"] is False


# ---------------------------------------------------------------------------
# Real loopback websocket smoke (in-process)
# ---------------------------------------------------------------------------
@pytest.mark.unit
async def test_bridge_websocket_handshake_pairing_and_heartbeat(
    bridge: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus

    monkeypatch.setenv(bridge._HEARTBEAT_ENV, "0.5")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    bridge.set_port(port)
    bridge._ensure_server()
    assert bridge.wait_until_ready(5.0), bridge._SERVER_ERROR
    url = f"ws://127.0.0.1:{port}/extension"

    with pytest.raises(InvalidStatus) as rejected:
        async with connect(url, origin="https://evil.example", open_timeout=3, proxy=None):
            pass
    assert rejected.value.response.status_code == 403

    async with connect(
        url, origin="chrome-extension://pack32", open_timeout=3, proxy=None,
    ) as ws:
        for _ in range(5):
            await ws.send(json.dumps({"type": "pair", "code": "000000"}))
            last = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        assert last["code"] == "PAIR_LOCKED"
        await ws.send(json.dumps({"type": "pair", "code": "123456"}))
        locked = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        assert locked["code"] == "PAIR_LOCKED" and locked["ok"] is False

        bridge._reset_pair_guard()
        await ws.send(json.dumps({"type": "pair", "code": "123456"}))
        paired = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        assert paired["ok"] is True and paired["token"]
        assert paired["generation"] == bridge.connection_generation()

        for _ in range(6):
            await ws.send(json.dumps({"type": "ping"}))
            await asyncio.sleep(0.1)
        assert bridge.is_connected() is True

        # Stop refreshing: the very next window expiry must report disconnected,
        # proving the ping path really touched _LAST_SEEN.
        await asyncio.sleep(0.7)
        assert bridge.is_connected() is False
        generation = bridge.connection_generation()

    await asyncio.sleep(0.2)
    assert bridge._SOCKET is None
    assert bridge.connection_generation() > generation
    bridge.stop_server()


# ---------------------------------------------------------------------------
# Router surface (real local HTTP through the unified runtime)
# ---------------------------------------------------------------------------
class _PageFixture:
    def __init__(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                if self.path == "/to-file":
                    self.send_response(302)
                    self.send_header("Location", "file:///C:/Windows/win.ini")
                    self.end_headers()
                    return
                body = (
                    b"<!doctype html><html><head><title>PACK-32 Smoke</title></head>"
                    b"<body><h1>local page</h1><a href='/redirect'>next</a></body></html>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def local_page() -> Iterator[_PageFixture]:
    page = _PageFixture()
    yield page
    page.close()


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(browser_router_module.router)
    return app


@asynccontextmanager
async def _client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="test://x") as client:
        yield client


@pytest.mark.unit
async def test_router_opens_a_real_local_page_and_closes_to_zero(local_page: _PageFixture) -> None:
    runtime = BrowserUseRuntime(
        drivers={"http": HttpDriver()}, settings_provider=lambda: {}, reaper=False,
        backend_probe=lambda: {"connected": False, "generation": 0},
    )
    set_runtime(runtime)
    async with _client() as client:
        opened = await client.post("/api/browser/session/open", json={
            "session_id": "smoke", "run_id": "run-1", "url": local_page.url, "backend": "http",
        })
        assert opened.status_code == 200, opened.text
        body = opened.json()
        assert body["title"] == "PACK-32 Smoke" and body["driver"] == "http"

        redirected = await client.post("/api/browser/session/navigate", json={
            "session_id": "smoke", "run_id": "run-1", "url": local_page.url + "redirect",
        })
        assert redirected.status_code == 200, redirected.text
        assert redirected.json()["final_url"] == local_page.url

        forbidden = await client.post("/api/browser/session/navigate", json={
            "session_id": "smoke", "run_id": "run-1", "url": "file:///C:/Windows/win.ini",
        })
        assert forbidden.status_code == 400
        assert forbidden.json()["detail"]["code"] == "BROWSER_URL_REJECTED"
        # The requested target is refused before dispatch: the healthy session
        # stays open on its safe page.
        ownership = await client.get("/api/browser/runtime/ownership")
        assert len(ownership.json()["owners"]) == 1

        # A redirect the browser actually landed on (file://) is fail-closed by
        # tearing the session down, so no later snapshot can read that document.
        redirected_file = await client.post("/api/browser/session/navigate", json={
            "session_id": "smoke", "run_id": "run-1", "url": local_page.url + "to-file",
        })
        assert redirected_file.status_code == 400
        assert redirected_file.json()["detail"]["code"] == "BROWSER_URL_REJECTED"
        ownership = await client.get("/api/browser/runtime/ownership")
        assert ownership.json()["owners"] == []
        assert runtime.stats()["resources"]["owners"] == 0

        reopened = await client.post("/api/browser/session/open", json={
            "session_id": "smoke", "run_id": "run-2", "url": local_page.url, "backend": "http",
        })
        assert reopened.status_code == 200
        closed = await client.post("/api/browser/session/close", json={
            "session_id": "smoke", "run_id": "run-2",
        })
        assert closed.json() == {"closed": True}
        final = await client.get("/api/browser/runtime/ownership")
        assert final.json()["owners"] == []
        assert final.json()["resources"]["open_resources"] == 0


@pytest.mark.unit
async def test_router_run_close_releases_every_owner_in_the_run() -> None:
    runtime, driver = fake_runtime()
    set_runtime(runtime)
    async with _client() as client:
        for session in ("a", "b"):
            assert (await client.post("/api/browser/session/open", json={
                "session_id": session, "run_id": "shared", "backend": "fake",
            })).status_code == 200
        released = await client.post("/api/browser/run/close", json={"run_id": "shared"})
        assert released.json() == {"released": 2}
        assert (await client.get("/api/browser/runtime/ownership")).json()["owners"] == []
    assert driver.closed == 2


@pytest.mark.unit
async def test_router_settings_keeps_shape_and_uses_the_runtime_start_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge_module

    captured: list[bool] = []

    def connection_info(*, start: bool = True) -> dict[str, Any]:
        captured.append(start)
        return {
            "url": "ws://127.0.0.1:8766/extension",
            "pairing_code": "123456",
            "extension_path": str(Path(__file__).parent),
            "connected": False,
            "controller": None,
            "server_running": False,
            "origin_policy": {"allowed_origins": ["chrome-extension://*"]},
        }

    monkeypatch.setattr(bridge_module, "connection_info", connection_info)
    async with _client() as client:
        response = await client.get("/api/browser/settings")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert {"mode", "cdp_url", "proxy", "extension"} <= set(payload)
    assert payload["extension"]["pairing_code"] == "123456"
    assert payload["extension"]["connected"] is False
    assert captured == [True]


@pytest.mark.unit
async def test_router_extension_disconnect_releases_sessions_and_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge_module

    disconnects: list[bool] = []
    monkeypatch.setattr(bridge_module, "disconnect", lambda: disconnects.append(True))
    driver = ExtensionDriver(
        call=lambda action, args, *, task_id=None: {"success": True, "data": {}},
        status=lambda: {"connected": True, "generation": 3},
    )
    runtime = BrowserUseRuntime(
        drivers={"extension": driver},
        settings_provider=lambda: {},
        backend_probe=lambda: {"connected": True, "generation": 3},
        reaper=False,
    )
    set_runtime(runtime)
    await runtime.open(owner("ext", "run"), backend="extension")
    async with _client() as client:
        response = await client.post("/api/browser/extension/disconnect")
    assert response.status_code == 200, response.text
    assert response.json() == {"connected": False, "released": 1}
    assert disconnects == [True]
    assert runtime.ownership() == []


@pytest.mark.unit
async def test_router_connection_check_uses_the_runtime_probe() -> None:
    class StubRuntime:
        async def probe_cdp(self) -> tuple[str, None]:
            return "http://127.0.0.1:9222", None

    set_runtime(StubRuntime())  # type: ignore[arg-type]
    async with _client() as client:
        response = await client.post("/api/browser/connection-check")
    assert response.status_code == 200
    assert response.json() == {
        "connected": True, "endpoint": "http://127.0.0.1:9222", "error": None,
    }


@pytest.mark.unit
async def test_router_rejects_blank_session_and_reports_driver_failures() -> None:
    runtime = BrowserUseRuntime(
        drivers={"fake": FakeDriver()},
        settings_provider=lambda: {"mode": "extension"},
        backend_probe=lambda: {"connected": False, "generation": 0},
        reaper=False,
    )
    set_runtime(runtime)
    async with _client() as client:
        blank = await client.post("/api/browser/session/open", json={
            "session_id": "   ", "backend": "fake",
        })
        assert blank.status_code == 422
        assert blank.json()["detail"]["code"] == "BROWSER_OWNER_NOT_LIVE"
        # Auto mode selects the extension lane; a disconnected bridge is a
        # driver failure (503), not an accidental Playwright launch.
        unavailable = await client.post("/api/browser/session/snapshot", json={
            "session_id": "ghost", "run_id": "run",
        })
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["code"] == "BROWSER_DRIVER_UNAVAILABLE"
        assert runtime.stats()["resources"]["owners"] == 0


# ---------------------------------------------------------------------------
# Optional real Playwright smoke (skips when the binary is unavailable)
# ---------------------------------------------------------------------------
def _installed_chromium() -> str | None:
    """Locate the operator's Playwright cache when the test environment hides it.

    ``tests/conftest.py`` redirects ``LOCALAPPDATA``/``HOME`` into a throwaway
    root, so Playwright would look in a cache that does not exist.  The real
    profile location comes from ``HOMEDRIVE``/``HOMEPATH`` (not redirected).
    """
    relative = (
        r"\AppData\Local\ms-playwright\chromium_headless_shell-*"
        r"\chrome-headless-shell-win64\chrome-headless-shell.exe"
    )
    pattern = os.environ.get("HOMEDRIVE", "C:") + os.environ.get("HOMEPATH", "") + relative
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


@pytest.mark.unit
async def test_real_playwright_driver_opens_and_releases_a_local_page(
    local_page: _PageFixture,
) -> None:
    pytest.importorskip("playwright.async_api")
    runtime = BrowserUseRuntime(
        drivers={"playwright": PlaywrightDriver(
            headless=True, executable_path=_installed_chromium(),
        )},
        settings_provider=lambda: {}, reaper=False,
        backend_probe=lambda: {"connected": False, "generation": 0},
    )
    try:
        opened = await runtime.open(owner("pw", "run"), url=local_page.url, backend="playwright")
    except BrowserSessionError as exc:
        if exc.code == "BROWSER_DRIVER_UNAVAILABLE":
            pytest.skip(f"Playwright browser unavailable: {exc}")
        raise
    try:
        assert opened["title"] == "PACK-32 Smoke"
        snapshot = await runtime.snapshot(owner("pw", "run"))
        assert "local page" in snapshot["snapshot"]
    finally:
        await runtime.close(owner("pw", "run"))
    stats = runtime.stats()["resources"]
    assert stats["owners"] == 0 and stats["open_resources"] == 0
