"""HPACK-25: fail-closed SDK selection, manifest states, async no-deadlock.

The SDK backend is a real fake object; platform/import failures are modelled
with real raising functions and a patched ``current_platform`` -- no MagicMock
is used for the safety paths under test.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any

import pytest

from atlas.cua import (
    CUA_DRIVER_UNAVAILABLE,
    CuaDriverError,
    CuaDriverSdk,
    CuaService,
    FakeCuaDriver,
)
from atlas.cua.drivers import sdk_manifest
from atlas.tools.computer_use import ComputerUseRuntime
from tests.cua.test_hpack25_sdk_registration import FakeSdkBackend, _default_tools

pytestmark = pytest.mark.unit


def _service_with(
    *,
    sdk_factory: Any,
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
        driver_factories={"windows": windows_factory, "cua_sdk": sdk_factory},
        stop_grace_seconds=stop_grace_seconds,
    )
    return service, windows_created


async def _grant(service: CuaService, session_id: str = "sdk-fail") -> str:
    granted = await service.request_access(
        session_id, reason="hpack25 fail-closed", scope="desktop", wait_timeout=1.0
    )
    return granted["grant_id"]


def _broken_sdk_factory() -> Any:
    raise ImportError("cua_driver is not installed in this test")


# ---------------------------------------------------------------------------
# Service-level fail-closed (import failure / unavailable / platform)
# ---------------------------------------------------------------------------
async def test_sdk_import_failure_is_typed_unavailable_and_never_windows() -> None:
    service, windows_created = _service_with(sdk_factory=_broken_sdk_factory)
    grant_id = await _grant(service)

    with pytest.raises(CuaDriverError) as unavailable:
        await service.execute(
            "sdk-fail", grant_id, "click", {"x": 1, "y": 2}, driver_name="cua_sdk"
        )
    assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE
    assert "failed to start" in unavailable.value.message
    assert windows_created == []

    manifest = service.driver_manifest("cua_sdk", refresh=True)
    assert manifest["available"] is False
    assert "failed to start" in manifest["detail"]
    await service.close()


async def test_sdk_unavailable_host_is_typed_and_never_falls_back() -> None:
    backend = FakeSdkBackend(available=False)
    driver = CuaDriverSdk(backend=backend)
    service, windows_created = _service_with(sdk_factory=lambda: driver)
    grant_id = await _grant(service)

    with pytest.raises(CuaDriverError) as unavailable:
        await service.execute(
            "sdk-fail", grant_id, "click", {"x": 1, "y": 2}, driver_name="cua_sdk"
        )
    assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE
    assert "is_available() == False" in unavailable.value.message
    assert backend.calls == []
    assert windows_created == []
    assert service.status()["leases"] == []
    await service.close()


def test_unsupported_platform_manifest_and_action_are_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(sdk_manifest, "current_platform", lambda: "sunos5")
    driver = CuaDriverSdk()  # no backend: would import cua_driver if the gate failed
    manifest = driver.manifest()
    assert manifest.available is False
    assert manifest.platform == "sunos5"
    assert "does not support platform" in manifest.detail
    assert manifest.tools == []

    with pytest.raises(CuaDriverError) as unavailable:
        driver.click(x=1, y=2)
    assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE


async def test_platform_gate_refuses_service_action_without_touching_windows(
    monkeypatch,
) -> None:
    monkeypatch.setattr(sdk_manifest, "current_platform", lambda: "sunos5")
    service, windows_created = _service_with(sdk_factory=lambda: CuaDriverSdk())
    grant_id = await _grant(service)
    with pytest.raises(CuaDriverError) as unavailable:
        await service.execute(
            "sdk-fail", grant_id, "screenshot", {}, driver_name="cua_sdk"
        )
    assert unavailable.value.code == CUA_DRIVER_UNAVAILABLE
    assert windows_created == []
    await service.close()


# ---------------------------------------------------------------------------
# Manifest states: available / unavailable / tool list missing
# ---------------------------------------------------------------------------
def test_manifest_available_reports_tools_and_release_support() -> None:
    manifest = CuaDriverSdk(backend=FakeSdkBackend()).manifest()
    assert manifest.available is True
    assert manifest.driver == "cua_sdk"
    assert "click" in manifest.tools
    assert manifest.supports_release_input is True
    assert manifest.supports_interrupt is True
    assert manifest.metadata["driver_version"] == "0.34.1-fake"
    assert manifest.detail == "cua_driver is available"


def test_manifest_unavailable_reports_no_capabilities() -> None:
    manifest = CuaDriverSdk(backend=FakeSdkBackend(available=False)).manifest()
    assert manifest.available is False
    assert manifest.tools == []
    assert manifest.supports_release_input is False
    assert manifest.supports_interrupt is False
    assert "is_available() == False" in manifest.detail


def test_manifest_tool_list_failure_is_structured_unavailable_tools() -> None:
    backend = FakeSdkBackend(list_tools_error=RuntimeError("inventory exploded"))
    manifest = CuaDriverSdk(backend=backend).manifest()
    assert manifest.available is True
    assert manifest.tools == []
    assert manifest.supports_release_input is False
    assert manifest.supports_interrupt is False
    assert "tool list is unavailable" in manifest.detail
    assert "inventory exploded" in manifest.detail


def test_manifest_empty_tool_list_says_no_tools() -> None:
    manifest = CuaDriverSdk(backend=FakeSdkBackend(tools=[])).manifest()
    assert manifest.available is True
    assert manifest.tools == []
    assert manifest.supports_release_input is False
    assert manifest.supports_interrupt is False
    assert "exposes no tools" in manifest.detail


def test_manifest_for_unknown_driver_is_structured() -> None:
    service = CuaService(driver_factories={"windows": lambda: FakeCuaDriver()})
    payload = service.driver_manifest("not_a_driver")
    assert payload["available"] is False
    assert "not registered" in payload["detail"]


def test_manifest_probe_failure_is_structured() -> None:
    class RaisingBackend(FakeSdkBackend):
        def is_available(self) -> bool:
            raise RuntimeError("availability probe blew up")

    manifest = CuaDriverSdk(backend=RaisingBackend()).manifest()
    assert manifest.available is False
    assert manifest.tools == []
    assert "availability probe failed" in manifest.detail
    assert "availability probe blew up" in manifest.detail


def test_release_input_without_release_tool_is_honest() -> None:
    tools = [item for item in _default_tools() if item["name"] != "release_modifiers"]
    backend = FakeSdkBackend(tools=tools)
    driver = CuaDriverSdk(backend=backend)
    released = driver.release_input()
    assert released["released_tools"] == []
    assert released["supports_release_input"] is False
    assert released["released_keys"] == []
    assert released["released_buttons"] == []
    assert all(name != "release_modifiers" for name, _payload in backend.calls)
    assert backend.release_count == 0


# ---------------------------------------------------------------------------
# Tool facade: explicit selection, no silent Windows fallback
# ---------------------------------------------------------------------------
async def test_tool_facade_requested_sdk_import_failure_never_falls_back(tmp_path) -> None:
    runtime = ComputerUseRuntime(artifact_dir=tmp_path, cua_driver="cua_sdk")
    windows_created: list[int] = []

    def windows_factory() -> FakeCuaDriver:
        windows_created.append(1)
        return FakeCuaDriver()

    runtime.cua.leases.register("cua_sdk", _broken_sdk_factory)
    runtime.cua.leases.register("windows", windows_factory)
    try:
        granted = await runtime.call_tool(
            "computer_request_access",
            {"reason": "hpack25 tool fail-closed", "scope": "desktop"},
            run_id="run-sdk-fail",
        )
        assert not granted["is_error"], granted
        result = await runtime.call_tool(
            "computer_mouse",
            {
                "action": "click",
                "x": 1,
                "y": 2,
                "grant_id": granted["data"]["grant_id"],
            },
            run_id="run-sdk-fail",
        )
        assert result["is_error"] is True
        assert result["data"]["code"] == CUA_DRIVER_UNAVAILABLE
        assert "unavailable" in result["data"]["error"]
        assert windows_created == []
        assert runtime.cua_status()["leases"] == []
    finally:
        await runtime.shutdown()


async def test_tool_facade_explicit_sdk_selection_routes_through_service(tmp_path) -> None:
    backend = FakeSdkBackend()
    sdk_driver = CuaDriverSdk(backend=backend)
    runtime = ComputerUseRuntime(artifact_dir=tmp_path)
    runtime.cua.leases.register("cua_sdk", lambda: sdk_driver)
    try:
        granted = await runtime.call_tool(
            "computer_request_access",
            {"reason": "hpack25 tool sdk", "scope": "desktop"},
            run_id="run-sdk-ok",
        )
        result = await runtime.call_tool(
            "computer_mouse",
            {
                "action": "click",
                "x": 7,
                "y": 8,
                "driver": "cua_sdk",
                "grant_id": granted["data"]["grant_id"],
            },
            run_id="run-sdk-ok",
        )
        assert not result["is_error"], result
        assert backend.calls[0] == ("click", {"x": 7, "y": 8, "button": "left"})
        status = runtime.cua_status()
        assert status["driver_manifests"]["cua_sdk"]["available"] is True
        assert [lease["driver"] for lease in status["leases"]] == ["cua_sdk"]
    finally:
        await runtime.shutdown()


def test_config_soft_read_can_select_the_sdk_driver(tmp_path, monkeypatch) -> None:
    class Config:
        computer_use_permission_mode = "full_access"

        def get(self, key: str, default: Any = None) -> Any:
            return "cua_sdk" if key == "computer_use.driver" else default

    monkeypatch.setattr("atlas.tools.computer_use.get_config", lambda: Config())
    runtime = ComputerUseRuntime(artifact_dir=tmp_path)
    assert runtime.driver_name == "cua_sdk"
    assert "cua_sdk" in runtime.cua.status()["drivers"]
    asyncio.run(runtime.shutdown())


# ---------------------------------------------------------------------------
# Async bridge: close/release/interrupt from an event-loop thread
# ---------------------------------------------------------------------------
def test_release_close_and_interrupt_from_event_loop_thread_do_not_deadlock() -> None:
    backend = FakeSdkBackend()
    driver = CuaDriverSdk(backend=backend)

    async def prime() -> None:
        await driver.connect()
        await driver.tools()

    asyncio.run(prime())
    outcome: dict[str, Any] = {}

    def loop_thread() -> None:
        async def invoke() -> tuple[dict[str, Any], bool]:
            released = driver.release_input()
            interrupted = driver.interrupt()
            driver.close()
            return released, interrupted

        try:
            outcome["value"] = asyncio.run(invoke())
        except BaseException as exc:  # noqa: BLE001 - surfaced to the assertion
            outcome["error"] = exc

    thread = threading.Thread(target=loop_thread, name="hpack25-loop", daemon=True)
    thread.start()
    thread.join(5.0)
    assert not thread.is_alive(), "close()/release_input() deadlocked the event-loop thread"
    assert "error" not in outcome, outcome.get("error")
    released, interrupted = outcome["value"]
    assert released["supports_release_input"] is True
    assert "release_modifiers" in released["released_tools"]
    assert interrupted is True
    assert backend.shutdown_count == 1


# ---------------------------------------------------------------------------
# Real package probe (embedded runtime; no daemon, no session)
# ---------------------------------------------------------------------------
def test_real_cua_driver_probe_uses_the_installed_package() -> None:
    import cua_driver

    manifest = CuaDriverSdk.probe(probe_native=True)
    assert manifest.driver == "cua_sdk"
    assert manifest.platform == sys.platform
    assert manifest.available is True
    assert manifest.metadata.get("driver_version") == getattr(cua_driver, "__version__", None)
    assert manifest.tools, "the installed cua_driver should publish a tool inventory"
    assert "click" in manifest.tools
    # 0.34.1 exposes no release/stop tool; the manifest must say so honestly.
    assert manifest.supports_release_input is False
    assert manifest.supports_interrupt is False
