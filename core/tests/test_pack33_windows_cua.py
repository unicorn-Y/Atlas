"""PACK-33: Windows CUA driver abstraction, DPI mapping, permissions, leases.

All tests are ``unit``: they use the in-process fake driver and pure coordinate
math.  The final read-only probe enumerates real windows / monitors without
sending input.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from atlas.cua import (
    CUA_ACTION_BUSY,
    CUA_CANCELLED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_PENDING,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_WINDOW_SCOPE,
    CuaAbortError,
    CuaDriverError,
    CuaPermissionError,
    CuaService,
    FakeCuaDriver,
    Monitor,
    MonitorTopology,
    PhysicalRect,
    ScreenshotMapping,
    logical_to_physical,
    physical_to_logical,
)
from atlas.cua.errors import CUA_DRIVER_UNSUPPORTED

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _service(
    specs: list[dict] | None = None,
    *,
    manual: bool = True,
    mode: str = "full_access",
) -> tuple[CuaService, list[FakeCuaDriver]]:
    """Service whose ``windows`` factory produces scripted fake drivers."""
    remaining = list(specs or [{}])
    created: list[FakeCuaDriver] = []

    def factory() -> FakeCuaDriver:
        spec = remaining.pop(0) if remaining else {}
        driver = FakeCuaDriver(**spec)
        created.append(driver)
        return driver

    service = CuaService(
        permission_mode=mode,
        manual_approval=manual,
        reads_require_grant=True,
        driver_factories={"windows": factory},
        stop_grace_seconds=1.0,
    )
    return service, created


async def _open_request(
    service: CuaService, session_id: str, **kwargs
) -> tuple[asyncio.Task, dict]:
    task = asyncio.create_task(
        service.request_access(
            session_id,
            reason="pack33 test",
            scope=kwargs.pop("scope", "desktop"),
            window_id=kwargs.pop("window_id", None),
            wait_timeout=3.0,
        )
    )
    pending: dict = {}
    for _ in range(200):
        requests = service.pending_requests()
        if requests:
            pending = requests[0]
            break
        await asyncio.sleep(0.01)
    assert pending, "the request never entered the pending state"
    return task, pending


async def _approved_grant(service: CuaService, session_id: str = "s1") -> dict:
    return await service.request_access(
        session_id, reason="pack33 test", scope="desktop", wait_timeout=1.0
    )


# ---------------------------------------------------------------------------
# DPI / coordinate spaces
# ---------------------------------------------------------------------------
def test_logical_physical_roundtrip_at_125_and_150_percent() -> None:
    assert logical_to_physical(320, 240, scale=1.25) == (400, 300)
    assert physical_to_logical(400, 300, scale=1.25) == (320.0, 240.0)
    assert logical_to_physical(320, 240, scale=1.5) == (480, 360)
    assert physical_to_logical(480, 360, scale=1.5) == (320.0, 240.0)
    # Off-origin points stay affine.
    assert logical_to_physical(
        100,
        50,
        scale=1.5,
        origin_physical=(200, 100),
        origin_logical=(0.0, 0.0),
    ) == (350, 175)


def test_multi_monitor_topology_handles_negative_origin() -> None:
    topology = MonitorTopology.from_monitors(
        [
            Monitor(1, PhysicalRect(0, 0, 1920, 1080), scale=1.25),
            Monitor(2, PhysicalRect(-1920, 0, 1920, 1080), scale=1.5),
        ]
    )
    assert topology.monitor_at_physical(-100, 100).monitor_id == 2
    assert topology.monitor_at_physical(10, 10).monitor_id == 1
    # 125% primary: logical 800x400 -> physical 1000x500.
    assert topology.logical_to_physical(800, 400) == (1000, 500)
    # 150% monitor left of primary keeps its negative logical origin.
    assert topology.monitor_at_logical(-1000, 100).monitor_id == 2
    assert topology.logical_to_physical(-1000, 100) == (-1500, 150)
    assert topology.physical_to_logical(-100, 100) == pytest.approx((-66.666, 66.666), abs=1e-3)
    assert topology.virtual_physical_bounds == {
        "x": -1920,
        "y": 0,
        "width": 3840,
        "height": 1080,
    }
    with pytest.raises(Exception):
        topology.logical_to_physical(10000, 10000)


def test_screenshot_mapping_reconciles_image_physical_and_logical_spaces() -> None:
    mapping = ScreenshotMapping(
        physical=PhysicalRect(-1920, 0, 1920, 1080),
        image_width=960,
        image_height=540,
        scale=1.5,
    )
    assert mapping.image_to_physical(100, 50) == (-1720, 100)
    assert mapping.physical_to_image(-1720, 100) == (100, 50)
    logical_x, logical_y = mapping.image_to_logical(100, 50)
    assert logical_x == pytest.approx(-1280 + 200 / 1.5)
    assert logical_y == pytest.approx(100 / 1.5)
    assert mapping.logical_to_image(logical_x, logical_y) == (100, 50)
    with pytest.raises(Exception):
        mapping.image_to_physical(960, 0)
    with pytest.raises(Exception):
        mapping.physical_to_image(-2000, 0)


# ---------------------------------------------------------------------------
# Fail-closed permissions
# ---------------------------------------------------------------------------
async def test_write_actions_are_refused_before_approval_and_while_pending() -> None:
    service, created = _service(manual=True)
    with pytest.raises(CuaPermissionError) as missing:
        await service.execute("s1", None, "click", {"x": 1, "y": 1})
    assert missing.value.code == CUA_PERMISSION_REQUIRED
    assert created == []

    # A caller cannot downgrade a known write action to a read to bypass the gate.
    with pytest.raises(CuaPermissionError) as downgraded:
        await service.run_guarded(
            "s1", None, lambda _guard, _driver: {"ok": True}, action="click", write=False
        )
    assert downgraded.value.code == CUA_PERMISSION_REQUIRED
    assert created == []

    task, pending = await _open_request(service, "s1")
    with pytest.raises(CuaPermissionError) as pending_error:
        await service.execute("s1", None, "type_text", {"text": "x"})
    assert pending_error.value.code == CUA_PERMISSION_PENDING
    assert created == []

    assert service.resolve_request(pending["request_id"], True)["status"] == "approved"
    grant = await task
    assert grant["status"] == "approved"
    assert grant["scope"] == "desktop"

    result = await service.execute("s1", grant["grant_id"], "click", {"x": 5, "y": 6})
    assert result["action"] == "click"
    assert created[0].calls[0] == {"action": "click", "args": {"x": 5, "y": 6, "button": "left"}}
    await service.close()


async def test_denied_request_blocks_until_a_new_approval() -> None:
    service, created = _service(manual=True)
    task, pending = await _open_request(service, "s1")
    service.resolve_request(pending["request_id"], False)
    with pytest.raises(CuaPermissionError) as denied:
        await task
    assert denied.value.code == CUA_PERMISSION_DENIED
    with pytest.raises(CuaPermissionError) as blocked:
        await service.execute("s1", None, "hotkey", {"keys": ["CTRL", "S"]})
    assert blocked.value.code == CUA_PERMISSION_DENIED
    assert created == []

    second, pending2 = await _open_request(service, "s1")
    service.resolve_request(pending2["request_id"], True)
    grant = await second
    await service.execute("s1", grant["grant_id"], "hotkey", {"keys": ["CTRL", "S"]})
    assert created[0].calls[0]["action"] == "hotkey"
    await service.close()


async def test_window_scope_is_enforced_per_grant() -> None:
    service, _created = _service(manual=True)
    task, pending = await _open_request(service, "s1", scope="window", window_id=101)
    service.resolve_request(pending["request_id"], True)
    grant = await task
    with pytest.raises(CuaPermissionError) as scoped:
        await service.execute(
            "s1", grant["grant_id"], "click", {"x": 1, "y": 1}, window_id=202
        )
    assert scoped.value.code == CUA_WINDOW_SCOPE
    result = await service.execute(
        "s1", grant["grant_id"], "click", {"x": 1, "y": 1}, window_id=101
    )
    assert result["action"] == "click"
    await service.close()


# ---------------------------------------------------------------------------
# Lease lifecycle / emergency release
# ---------------------------------------------------------------------------
async def test_session_lease_reuse_and_idempotent_release() -> None:
    service, created = _service(manual=False)
    grant = await _approved_grant(service)
    await service.execute("s1", grant["grant_id"], "click", {"x": 1, "y": 2})
    await service.execute("s1", grant["grant_id"], "double_click", {"x": 3, "y": 4})
    assert len(created) == 1
    assert created[0].closed == 0

    assert service.release_session("s1") == 1
    assert created[0].closed == 1
    assert service.release_session("s1") == 0  # idempotent
    assert created[0].closed == 1
    assert service.status()["leases"] == []
    await service.close()


async def test_exception_immediately_releases_modifiers_and_handles() -> None:
    service, created = _service([{"fail_on": {"hotkey"}}], manual=False)
    grant = await _approved_grant(service)
    with pytest.raises(RuntimeError, match="fake driver failed hotkey"):
        await service.execute(
            "s1", grant["grant_id"], "hotkey", {"keys": ["CTRL", "SHIFT", "ALT", "WIN"]}
        )
    driver = created[0]
    assert driver.held_keys == set()
    assert driver.release_count >= 1
    assert driver.closed == 1
    assert service.status()["leases"] == []
    await service.close()


async def test_concurrent_revoke_aborts_inflight_click_and_clears_state() -> None:
    service, created = _service([{"block_on": "click"}], manual=False)
    grant = await _approved_grant(service)
    action = asyncio.create_task(
        service.execute("s1", grant["grant_id"], "click", {"x": 10, "y": 20})
    )
    for _ in range(100):
        if created:
            break
        await asyncio.sleep(0.01)
    driver = created[0]
    assert await asyncio.to_thread(driver.entered.wait, 2.0)
    assert driver.held_buttons == {"left"}

    stop = asyncio.create_task(service.stop("s1", latched=False, reason="test_revoke"))
    with pytest.raises(CuaAbortError) as aborted:
        await action
    assert aborted.value.code in {CUA_PERMISSION_REVOKED, CUA_CANCELLED}
    stopped = await stop

    assert stopped["revoked"] is True
    assert driver.held_buttons == set()
    assert driver.held_keys == set()
    assert driver.closed == 1
    assert service.status()["leases"] == []
    assert service.status()["active_actions"] == []
    with pytest.raises(CuaPermissionError) as blocked:
        await service.execute("s1", grant["grant_id"], "click", {"x": 1, "y": 1})
    assert blocked.value.code == CUA_PERMISSION_REVOKED
    await service.close()


async def test_revoke_allows_reapproval_while_stop_latches() -> None:
    service, _created = _service(manual=False)
    assert (await _approved_grant(service))["status"] == "approved"
    await service.revoke("s1")
    assert (await _approved_grant(service))["status"] == "approved"

    await service.stop("s1", latched=True, reason="test_latch")
    with pytest.raises(CuaPermissionError) as latched:
        await _approved_grant(service)
    assert latched.value.code == CUA_PERMISSION_REVOKED
    await service.close()


async def test_action_busy_is_rejected_without_touching_the_driver() -> None:
    service, created = _service([{"block_on": "click"}], manual=False)
    grant = await _approved_grant(service)
    first = asyncio.create_task(
        service.execute("s1", grant["grant_id"], "click", {"x": 1, "y": 1})
    )
    for _ in range(100):
        if created:
            break
        await asyncio.sleep(0.01)
    assert await asyncio.to_thread(created[0].entered.wait, 2.0)
    with pytest.raises(CuaDriverError) as busy:
        await service.execute("s1", grant["grant_id"], "click", {"x": 2, "y": 2})
    assert busy.value.code == CUA_ACTION_BUSY
    created[0].proceed.set()
    assert (await first)["action"] == "click"
    await service.close()


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------
async def test_permission_state_machine_is_auditable() -> None:
    service, _created = _service(manual=True)
    with pytest.raises(CuaPermissionError):
        await service.execute("s1", None, "click", {"x": 1, "y": 1})
    task, pending = await _open_request(service, "s1")
    service.resolve_request(pending["request_id"], True)
    grant = await task
    await service.execute("s1", grant["grant_id"], "click", {"x": 1, "y": 1})
    await service.stop("s1", latched=True, reason="audit_test")

    events = service.audit_events()
    names = [event["event"] for event in events]
    assert "requested" in names
    assert "approved" in names
    assert "grant_issued" in names
    assert "revoked" in names
    assert "action_rejected" in names
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    revoked = next(event for event in events if event["event"] == "revoked")
    assert revoked["reason"] == "audit_test"
    assert revoked["generation"] >= grant["generation"]
    await service.close()


# ---------------------------------------------------------------------------
# Full isolated action chain
# ---------------------------------------------------------------------------
async def test_fake_driver_full_action_chain_then_revoke_resets_everything() -> None:
    service, created = _service(manual=False)
    grant = await _approved_grant(service)
    grant_id = grant["grant_id"]

    await service.execute("s1", grant_id, "screenshot", {"target": "desktop"})
    await service.execute("s1", grant_id, "click", {"x": 10, "y": 20})
    await service.execute("s1", grant_id, "double_click", {"x": 10, "y": 20})
    await service.execute("s1", grant_id, "right_click", {"x": 10, "y": 20})
    await service.execute("s1", grant_id, "move", {"x": 30, "y": 40})
    await service.execute(
        "s1",
        grant_id,
        "drag",
        {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4},
    )
    await service.execute("s1", grant_id, "scroll", {"x": 5, "y": 6, "amount": -120})
    await service.execute("s1", grant_id, "type_text", {"text": "Atlas 中文"})
    await service.execute("s1", grant_id, "hotkey", {"keys": ["CTRL", "A"]})
    windows = await service.execute("s1", grant_id, "window_list")
    await service.execute("s1", grant_id, "focus_window", {"window_id": windows[0]["window_id"]})

    driver = created[0]
    actions = [
        call["action"]
        for call in driver.calls
        if call["action"] not in {"release_input", "close"}
    ]
    assert actions[:9] == [
        "screenshot",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type_text",
        "hotkey",
    ]
    assert "window_list" in actions and "focus_window" in actions
    assert driver.held_keys == set() and driver.held_buttons == set()

    await service.revoke("s1")
    assert driver.closed == 1
    assert driver.held_keys == set() and driver.held_buttons == set()
    assert service.status()["leases"] == []
    assert service.status()["active_actions"] == []
    with pytest.raises(CuaPermissionError) as revoked:
        await service.execute("s1", grant_id, "click", {"x": 1, "y": 1})
    assert revoked.value.code == CUA_PERMISSION_REVOKED
    await service.close()


async def test_unknown_action_is_refused_without_driver_startup() -> None:
    service, created = _service(manual=False)
    grant = await _approved_grant(service)
    with pytest.raises(CuaDriverError) as unsupported:
        await service.execute("s1", grant["grant_id"], "format_disk", {})
    assert unsupported.value.code == CUA_DRIVER_UNSUPPORTED
    assert created == []
    await service.close()


# ---------------------------------------------------------------------------
# Legacy shims and real read-only probe
# ---------------------------------------------------------------------------
async def test_facade_native_observe_flows_through_unified_service() -> None:
    from atlas.tools.computer_use import ComputerUseRuntime

    runtime = ComputerUseRuntime()
    real_driver = runtime._driver
    fake = FakeCuaDriver()
    runtime._driver = fake
    try:
        refused = await runtime.call_tool(
            "computer_observe", {"target": "desktop"}, run_id="run-facade"
        )
        assert refused["is_error"]
        assert "approved grant_id" in refused["data"]["error"]
        assert fake.calls == []

        granted = await runtime.call_tool(
            "computer_request_access",
            {"reason": "facade test", "scope": "desktop"},
            run_id="run-facade",
        )
        assert not granted["is_error"], granted
        observed = await runtime.call_tool(
            "computer_observe",
            {"target": "desktop", "grant_id": granted["data"]["grant_id"]},
            run_id="run-facade",
        )
        assert not observed["is_error"], observed
        assert observed["data"]["observation_id"] == "fake-shot"
        assert fake.calls[0]["action"] == "screenshot"
        assert runtime.cua_status()["leases"]

        stopped = await runtime.call_tool("computer_stop", {}, run_id="run-facade")
        assert not stopped["is_error"]
        assert stopped["data"]["stopped"] is True
        again = await runtime.call_tool(
            "computer_observe",
            {"target": "desktop", "grant_id": granted["data"]["grant_id"]},
            run_id="run-facade",
        )
        assert again["is_error"]
        assert "stopped" in again["data"]["error"]
        assert fake.held_keys == set() and fake.held_buttons == set()
    finally:
        await runtime.shutdown()
        if real_driver is not None and real_driver is not fake:
            real_driver.close()


def test_legacy_capability_shims_alias_the_unified_drivers() -> None:
    from atlas.capabilities.computer.cua_backend import CuaBackend
    from atlas.capabilities.computer.uia_backend import list_windows
    from atlas.cua import CuaDriverSdk, WindowsCuaDriver

    assert CuaBackend is CuaDriverSdk
    assert callable(list_windows)
    for method in (
        "screenshot",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type_text",
        "hotkey",
        "window_list",
        "focus_window",
        "release_input",
        "close",
    ):
        assert callable(getattr(WindowsCuaDriver, method))
        assert callable(getattr(CuaDriverSdk, method))


def test_sdk_mcp_driver_implements_the_unified_surface() -> None:
    import json
    from types import SimpleNamespace

    from atlas.cua import CuaDriverSdk

    class Backend:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []
            self.closed = False

        async def list_tools_json(self) -> str:
            schemas = {
                "get_window_state": {"window_id": {}, "pid": {}},
                "click": {"x": {}, "y": {}, "button": {}, "count": {}},
                "hotkey": {"keys": {}},
                "type_text": {"text": {}},
                "list_windows": {},
                "focus_window": {"window_id": {}},
                "release_modifiers": {},
            }
            return json.dumps(
                {
                    "tools": [
                        {
                            "name": name,
                            "inputSchema": {
                                "type": "object",
                                "properties": schema,
                                "required": [],
                            },
                        }
                        for name, schema in schemas.items()
                    ]
                }
            )

        async def call_tool(self, name: str, arguments: str) -> SimpleNamespace:
            payload = json.loads(arguments)
            self.calls.append((name, payload))
            if name == "get_window_state":
                return SimpleNamespace(
                    text="snapshot",
                    is_error=False,
                    structured_json=json.dumps(
                        {"snapshot_id": "s1", "elements": [{"element_token": "s1:0"}]}
                    ),
                )
            return SimpleNamespace(text="ok", is_error=False)

        async def shutdown(self) -> None:
            self.closed = True

    backend = Backend()
    driver = CuaDriverSdk(backend=backend)
    shot = driver.screenshot(window_id=7, pid=9)
    assert shot["structured_content"]["snapshot_id"] == "s1"
    driver.click(x=1, y=2)
    driver.hotkey(keys=["CTRL", "A"])
    driver.type_text(text="hello")
    assert driver.window_list() == []
    driver.focus_window(window_id=7)
    assert [name for name, _args in backend.calls][:5] == [
        "get_window_state",
        "click",
        "hotkey",
        "type_text",
        "list_windows",
    ]
    released = driver.release_input()
    assert "release_modifiers" in released["released_tools"]
    driver.close()
    assert backend.closed is True


async def test_router_converges_on_the_unified_service(monkeypatch) -> None:
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from atlas.api.computer_router import router
    from atlas.tools.x2 import computer as x2computer

    service, _created = _service(manual=True)
    pending = service.request("run-router", reason="router test", scope="desktop")
    monkeypatch.setattr(
        x2computer,
        "status_snapshot",
        lambda: {"ok": True, "ready": True, "permission_mode": "full_access"},
    )
    app = FastAPI()
    app.include_router(router)
    app.state.services = SimpleNamespace(cua_service=service)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        status = await client.get("/api/computer/status")
        assert status.status_code == 200
        body = status.json()
        assert body["ok"] is True
        assert body["cua"]["mode"] == "full_access"
        assert body["cua"]["drivers"]

        listed = await client.get("/api/computer/access-requests")
        assert listed.status_code == 200
        assert listed.json()["requests"][0]["request_id"] == pending.request_id

        resolved = await client.post(
            f"/api/computer/access-requests/{pending.request_id}/resolve",
            json={"approve": True},
        )
        assert resolved.status_code == 200
        assert resolved.json()["status"] == "approved"

        audit = await client.get("/api/computer/audit")
        names = [event["event"] for event in audit.json()["events"]]
        assert "requested" in names and "approved" in names

        stopped = await client.post("/api/computer/runs/run-router/stop")
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "stopped"
        assert stopped.json()["revoked"] is True
        assert service.pending_requests() == []
    await service.close()


@pytest.mark.skipif(os.name != "nt", reason="real window enumeration requires Windows")
def test_real_windows_window_and_monitor_probe_is_read_only() -> None:
    from atlas.cua import WindowsCuaDriver

    driver = WindowsCuaDriver()
    try:
        windows = driver.window_list()
        assert isinstance(windows, list)
        for window in windows:
            assert {"window_id", "title", "pid", "bounds"} <= set(window)
            assert window["bounds"]["width"] > 0 and window["bounds"]["height"] > 0
        topology = driver.monitor_topology()
        assert topology.monitors
        assert all(monitor.scale > 0 for monitor in topology.monitors)
        print(
            f"REAL_CUA_PROBE windows={len(windows)} monitors={len(topology.monitors)} "
            f"bounds={topology.virtual_physical_bounds} "
            f"first={windows[0]['title'] if windows else None!r}"
        )
    finally:
        driver.close()
