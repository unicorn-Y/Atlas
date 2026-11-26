"""HPACK-25: register the Cua Driver SDK into the unified CuaService.

All tests are ``unit``: the SDK backend is a real in-process fake object (no
MagicMock), the permission machine runs for real, and the service lease/fence
paths are the production ones.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.cua import (
    CUA_DRIVER_FAILED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_PERMISSION_REVOKED,
    CuaAbortError,
    CuaDriverError,
    CuaDriverSdk,
    CuaService,
    FakeCuaDriver,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Real fake SDK backend (records calls, can block/fail, counts releases)
# ---------------------------------------------------------------------------
def _tool(name: str, properties: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "inputSchema": {
            "type": "object",
            "properties": properties or {},
            "required": [],
        },
    }


def _default_tools() -> list[dict[str, Any]]:
    click = {"x": {}, "y": {}, "button": {}, "count": {}}
    return [
        _tool("click", {**click, "window_id": {}, "pid": {}, "delivery_mode": {}}),
        _tool(
            "double_click",
            {**click, "window_id": {}, "pid": {}, "delivery_mode": {}},
        ),
        _tool("right_click", {**click, "window_id": {}, "pid": {}}),
        _tool("move", {"x": {}, "y": {}}),
        _tool(
            "drag",
            {
                "from_x": {},
                "from_y": {},
                "to_x": {},
                "to_y": {},
                "button": {},
                "window_id": {},
                "pid": {},
            },
        ),
        _tool(
            "scroll",
            {"amount": {}, "horizontal": {}, "direction": {}, "x": {}, "y": {}},
        ),
        _tool("type_text", {"text": {}, "window_id": {}, "pid": {}}),
        _tool("press_key", {"key": {}, "action": {}, "window_id": {}, "pid": {}}),
        _tool("hotkey", {"keys": {}, "window_id": {}, "pid": {}}),
        _tool("get_window_state", {"window_id": {}, "pid": {}}),
        _tool("list_windows", {}),
        _tool("focus_window", {"window_id": {}}),
        _tool(
            "window_action",
            {"action": {}, "window_id": {}, "x": {}, "y": {}, "width": {}, "height": {}},
        ),
        _tool("clipboard_read", {}),
        _tool("clipboard_write", {"text": {}}),
        _tool("release_modifiers", {}),
        _tool("stop", {}),
    ]


class FakeSdkBackend:
    """A real async object implementing the duck-typed ``cua_driver`` surface."""

    def __init__(
        self,
        *,
        tools: list[dict[str, Any]] | None = None,
        available: bool = True,
        list_tools_error: Exception | None = None,
        call_error_on: set[str] | None = None,
        block_on: str | None = None,
    ) -> None:
        self.tools = _default_tools() if tools is None else list(tools)
        self.available = available
        self.list_tools_error = list_tools_error
        self.call_error_on = set(call_error_on or ())
        self.block_on = block_on
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.release_count = 0
        self.shutdown_count = 0
        self.entered = threading.Event()
        self.proceed = threading.Event()
        self.finished = threading.Event()

    def is_available(self) -> bool:
        return self.available

    async def metadata(self) -> Any:
        return SimpleNamespace(
            driver_version="0.34.1-fake",
            contract_version="0.8.0-fake",
            embedded=True,
            pid=4242,
        )

    async def list_tools_json(self) -> str:
        if self.list_tools_error is not None:
            raise self.list_tools_error
        return json.dumps({"tools": self.tools})

    async def call_tool(self, name: str, arguments: str) -> Any:
        payload = json.loads(arguments) if arguments else {}
        self.calls.append((name, payload))
        if name in {"release_input", "release_modifiers", "release_keys", "release_buttons"}:
            self.release_count += 1
        if self.block_on == name:
            self.entered.set()
            self.proceed.wait(5.0)
        if name in self.call_error_on:
            self.finished.set()
            raise RuntimeError(f"fake sdk failed {name}")
        if name == "get_window_state":
            value = SimpleNamespace(
                text="snapshot",
                is_error=False,
                structured_json=json.dumps(
                    {"snapshot_id": "s-fake", "elements": [{"element_token": "s-fake:0"}]}
                ),
            )
        elif name == "list_windows":
            value = SimpleNamespace(
                text="windows",
                is_error=False,
                structured_json=json.dumps(
                    {"windows": [{"window_id": 101, "title": "Fake SDK window", "pid": 4242}]}
                ),
            )
        else:
            value = SimpleNamespace(text="ok", is_error=False)
        self.finished.set()
        return value

    async def shutdown(self) -> None:
        self.shutdown_count += 1


def _service(
    driver: CuaDriverSdk,
    *,
    stop_grace_seconds: float = 0.2,
) -> tuple[CuaService, list[int]]:
    windows_created: list[int] = []

    def windows_factory() -> FakeCuaDriver:
        windows_created.append(1)
        return FakeCuaDriver()

    service = CuaService(
        permission_mode="full_access",
        manual_approval=False,
        reads_require_grant=True,
        driver_factories={
            "windows": windows_factory,
            "cua_sdk": lambda: driver,
        },
        stop_grace_seconds=stop_grace_seconds,
    )
    return service, windows_created


async def _grant(service: CuaService, session_id: str = "sdk-s1") -> str:
    granted = await service.request_access(
        session_id, reason="hpack25 test", scope="desktop", wait_timeout=1.0
    )
    assert granted["status"] == "approved"
    return granted["grant_id"]


# ---------------------------------------------------------------------------
# Registration / manifest / audit / lease reuse
# ---------------------------------------------------------------------------
async def test_sdk_driver_registers_status_manifest_lease_and_audit() -> None:
    backend = FakeSdkBackend()
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service(driver)

    status = service.status()
    assert "cua_sdk" in status["drivers"]
    manifests = status["driver_manifests"]
    assert {"cua_sdk", "windows"} <= set(manifests)
    sdk_manifest = manifests["cua_sdk"]
    assert sdk_manifest["available"] is True
    assert sdk_manifest["driver"] == "cua_sdk"
    assert "click" in sdk_manifest["tools"]
    assert sdk_manifest["supports_release_input"] is True
    assert sdk_manifest["supports_interrupt"] is True
    assert sdk_manifest["metadata"]["driver_version"] == "0.34.1-fake"

    grant_id = await _grant(service)
    first = await service.execute(
        "sdk-s1", grant_id, "click", {"x": 4, "y": 5}, driver_name="cua_sdk"
    )
    second = await service.execute(
        "sdk-s1", grant_id, "type_text", {"text": "Atlas"}, driver_name="cua_sdk"
    )
    assert first["text"] == "ok"
    assert second["text"] == "ok"
    assert backend.calls[0] == ("click", {"x": 4, "y": 5, "button": "left"})
    assert ("type_text", {"text": "Atlas"}) in backend.calls

    # One driver instance / one lease serves every action in the session.
    assert len([call for call in backend.calls if call[0] == "click"]) == 1
    status = service.status()
    sdk_leases = [lease for lease in status["leases"] if lease["driver"] == "cua_sdk"]
    assert len(sdk_leases) == 1
    assert status["active_actions"] == []
    lease = service.leases.get("sdk-s1", "cua_sdk")
    assert lease is not None
    assert lease.action_lock.acquire(blocking=False) is True
    lease.action_lock.release()

    assert windows_created == []
    assert backend.release_count >= 1
    assert backend.shutdown_count == 0

    events = service.audit_events()
    names = [event["event"] for event in events]
    assert "requested" in names and "grant_issued" in names
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))

    reported = driver.release_input()
    assert reported["supports_release_input"] is True
    assert "release_modifiers" in reported["released_tools"]
    await service.close()


async def test_sdk_failure_releases_input_and_force_releases_lease() -> None:
    backend = FakeSdkBackend(call_error_on={"click"})
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service(driver)
    grant_id = await _grant(service)

    with pytest.raises(CuaDriverError) as failure:
        await service.execute(
            "sdk-s1", grant_id, "click", {"x": 1, "y": 2}, driver_name="cua_sdk"
        )
    assert failure.value.code == CUA_DRIVER_FAILED
    assert backend.release_count >= 1
    assert service.status()["leases"] == []
    assert service.leases.get("sdk-s1", "cua_sdk") is None
    assert windows_created == []
    await service.close()


async def test_permit_revoke_mid_action_releases_input_and_lease() -> None:
    backend = FakeSdkBackend(block_on="click")
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service(driver)
    grant_id = await _grant(service)

    action = asyncio.create_task(
        service.execute(
            "sdk-s1", grant_id, "click", {"x": 10, "y": 20}, driver_name="cua_sdk"
        )
    )
    assert await asyncio.to_thread(backend.entered.wait, 2.0)
    service.permissions.revoke(
        "sdk-s1", latched=False, actor="test", reason="hpack25_revoke"
    )
    backend.proceed.set()
    with pytest.raises(CuaAbortError) as aborted:
        await action
    assert aborted.value.code == CUA_PERMISSION_REVOKED
    assert await asyncio.to_thread(backend.finished.wait, 2.0)
    assert backend.release_count >= 1
    assert service.status()["leases"] == []
    assert windows_created == []
    await service.close()


async def test_cancelled_action_releases_input_and_lease() -> None:
    backend = FakeSdkBackend(block_on="click")
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service(driver)
    grant_id = await _grant(service)

    action = asyncio.create_task(
        service.execute(
            "sdk-s1", grant_id, "click", {"x": 3, "y": 4}, driver_name="cua_sdk"
        )
    )
    assert await asyncio.to_thread(backend.entered.wait, 2.0)
    action.cancel()
    with pytest.raises(asyncio.CancelledError):
        await action
    backend.proceed.set()
    assert await asyncio.to_thread(backend.finished.wait, 2.0)
    assert backend.release_count >= 1
    assert service.status()["leases"] == []
    assert service.status()["active_actions"] == []
    assert windows_created == []
    await service.close()


async def test_unavailable_sdk_is_fail_closed_even_when_registered() -> None:
    backend = FakeSdkBackend(available=False)
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service(driver)
    grant_id = await _grant(service)

    with pytest.raises(CuaDriverError) as unavailable:
        await service.execute(
            "sdk-s1", grant_id, "click", {"x": 1, "y": 1}, driver_name="cua_sdk"
        )
    assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE
    assert windows_created == []
    assert backend.calls == []
    assert service.status()["leases"] == []
    await service.close()
