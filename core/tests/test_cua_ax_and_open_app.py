"""AX tree, element locators, allowlisted open_application and broker gates.

All tests are ``unit`` (fake UIA provider, fake launcher, fake process table)
except the final read-only real-Windows UIA probe, which is marked ``desktop``
and skips whenever Windows/UIA is unavailable.
"""

from __future__ import annotations

import base64
import hashlib
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from atlas.cua import (
    CUA_AX_UNAVAILABLE,
    CUA_BROKER_REPLAY,
    CUA_BROKER_UNAUTHORIZED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_REQUIRES_WINDOWS,
    AxLimits,
    BrokerAuthError,
    BrokerPeer,
    CuaDriverError,
    CuaError,
    CuaPermissionError,
    CuaService,
    FakeCuaDriver,
    HelperBroker,
    HelperLifecycle,
    HelperManifest,
    build_ax_tree,
    find_elements,
    locate_element,
)
from atlas.cua.app_launch import (
    ApplicationLaunchPolicy,
    open_application,
    open_application_capabilities,
)


# ---------------------------------------------------------------------------
# Fake UIA provider
# ---------------------------------------------------------------------------
class FakeElement:
    def __init__(self, key: str) -> None:
        self.key = key


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, amount: float) -> None:
        self.value += amount


class FakeUiaProvider:
    name = "fake-uia"

    def __init__(self, *, clock: FakeClock | None = None, read_delay: float = 0.0) -> None:
        self.clock = clock or FakeClock()
        self.read_delay = read_delay
        self.root = FakeElement("root")
        self._children: dict[str, list[FakeElement]] = {
            "root": [FakeElement("ok"), FakeElement("search"), FakeElement("group")],
            "ok": [],
            "search": [],
            "group": [FakeElement("panel")],
            "panel": [FakeElement("duplicate_ok")],
            "duplicate_ok": [],
        }
        self._data: dict[str, dict[str, Any]] = {
            "root": _ax_data("Demo", "Window", "demo-window"),
            "ok": _ax_data("OK", "Button", "ok-button"),
            "search": _ax_data("Search", "Edit", None),
            "group": _ax_data("Panel", "Group", None),
            "panel": _ax_data("Inner", "Pane", None),
            "duplicate_ok": _ax_data("OK", "Button", None),
        }
        self.calls: list[tuple[str, Any]] = []

    def roots(self, *, window_id: int | None = None, pid: int | None = None) -> list[Any]:
        self.calls.append(("roots", (window_id, pid)))
        return [self.root]

    def read(self, element: FakeElement) -> dict[str, Any]:
        self.calls.append(("read", element.key))
        if self.read_delay:
            self.clock.advance(self.read_delay)
        return dict(self._data[element.key])

    def children(self, element: FakeElement) -> list[FakeElement]:
        self.calls.append(("children", element.key))
        return list(self._children.get(element.key, []))


def _ax_data(name: str, role: str, automation_id: str | None) -> dict[str, Any]:
    return {
        "name": name,
        "role": role,
        "automation_id": automation_id,
        "class_name": None,
        "bounds": {"x": 10, "y": 20, "width": 30, "height": 40},
        "enabled": True,
        "offscreen": False,
        "patterns": ["InvokePattern"],
    }


class BrokenUiaProvider:
    name = "broken-uia"

    def __init__(self, *, fail_read: bool = False) -> None:
        self.fail_read = fail_read

    def roots(self, **_kwargs: Any) -> list[Any]:
        if not self.fail_read:
            raise RuntimeError("UIAutomation is not initialized")
        return [FakeElement("root")]

    def read(self, _element: Any) -> dict[str, Any]:
        raise RuntimeError("stale element")

    def children(self, _element: Any) -> list[Any]:
        return []


# ---------------------------------------------------------------------------
# AX tree
# ---------------------------------------------------------------------------
def test_ax_tree_returns_full_fields_and_stable_locators() -> None:
    provider = FakeUiaProvider()
    tree = build_ax_tree(provider, window_id=123, limits=AxLimits(max_depth=8, max_nodes=100))

    assert tree["ok"] is True
    assert tree["backend"] == "fake-uia"
    assert tree["node_count"] == 6
    assert tree["truncated"] is False
    root = tree["root"]
    assert root["name"] == "Demo"
    assert root["role"] == "Window"
    assert root["automation_id"] == "demo-window"
    assert root["bounds"] == {"x": 10, "y": 20, "width": 30, "height": 40}
    assert root["locator"]["strategy"] == "automation_id"

    automation = locate_element(tree, automation_id="ok-button")
    assert automation["name"] == "OK"
    assert automation["locator"] == {
        "strategy": "automation_id",
        "automation_id": "ok-button",
        "automationId": "ok-button",
        "path": [0],
        "node_id": "0",
    }
    assert automation["patterns"] == ["InvokePattern"]

    name_role = locate_element(tree, {"strategy": "name_role", "name": "Search", "role": "Edit"})
    assert name_role["locator"]["strategy"] == "name_role"
    assert name_role["locator"]["path"] == [1]

    # A duplicated name+role cannot be stable by name; it falls back to path.
    duplicate = locate_element(tree, path=[2, 0, 0])
    assert duplicate["name"] == "OK"
    assert duplicate["locator"]["strategy"] == "path"
    assert duplicate["node_id"] == "2.0.0"

    assert len(find_elements(tree, name="OK")) == 2
    with pytest.raises(CuaError) as ambiguous:
        locate_element(tree, name="OK", role="Button")
    assert ambiguous.value.code == "CUA_ELEMENT_AMBIGUOUS"
    with pytest.raises(CuaError) as missing:
        locate_element(tree, automation_id="does-not-exist")
    assert missing.value.code == "CUA_ELEMENT_NOT_FOUND"


def test_ax_tree_enforces_depth_node_and_time_limits() -> None:
    provider = FakeUiaProvider()
    depth_limited = build_ax_tree(
        provider, window_id=1, limits=AxLimits(max_depth=1, max_nodes=100)
    )
    assert depth_limited["truncated"] is True
    assert "max_depth" in depth_limited["truncation_reasons"]
    assert depth_limited["node_count"] == 4

    node_limited = build_ax_tree(
        provider, window_id=1, limits=AxLimits(max_depth=8, max_nodes=2)
    )
    assert node_limited["truncated"] is True
    assert "max_nodes" in node_limited["truncation_reasons"]
    assert node_limited["node_count"] == 2

    clock = FakeClock()
    slow = FakeUiaProvider(clock=clock, read_delay=0.2)
    time_limited = build_ax_tree(
        slow,
        window_id=1,
        limits=AxLimits(max_depth=8, max_nodes=100, timeout_seconds=0.05),
        clock=clock,
    )
    assert time_limited["truncated"] is True
    assert "timeout" in time_limited["truncation_reasons"]
    assert time_limited["node_count"] == 1


def test_ax_limits_are_clamped_to_safe_caps() -> None:
    limits = AxLimits.from_values(
        max_depth=999, max_nodes=10**9, timeout_seconds=10**6, max_children_per_node=0
    )
    assert limits.max_depth == 32
    assert limits.max_nodes == 10_000
    assert limits.timeout_seconds == 30.0
    assert limits.max_children_per_node == 1


def test_ax_tree_fails_closed_when_uia_is_unavailable() -> None:
    with pytest.raises(CuaError) as root_failure:
        build_ax_tree(BrokenUiaProvider(), window_id=1)
    assert root_failure.value.code == CUA_AX_UNAVAILABLE
    assert "UIAutomation" in root_failure.value.message

    with pytest.raises(CuaError) as unreadable:
        build_ax_tree(BrokenUiaProvider(fail_read=True), window_id=1)
    assert unreadable.value.code == CUA_AX_UNAVAILABLE
    assert "could not be read" in unreadable.value.message


def test_ax_capabilities_advertise_backend_and_limits() -> None:
    from atlas.cua.ax_tree import ax_tree_capabilities

    capabilities = ax_tree_capabilities()
    assert capabilities["locator_strategies"] == ["automation_id", "name_role", "path"]
    assert capabilities["limits"]["max_depth"] >= 1
    assert capabilities["platform"] == os.name


def test_windows_driver_capabilities_advertise_ax_and_launcher() -> None:
    from atlas.cua.drivers.windows import WindowsCuaDriver

    driver = WindowsCuaDriver()
    try:
        capabilities = driver.capabilities()
    finally:
        driver.close()
    assert capabilities["features"]["ax_tree"] is (os.name == "nt")
    assert capabilities["features"]["open_application"] is (os.name == "nt")
    assert capabilities["open_application"]["allowlist"]["notepad"] == ["notepad.exe"]
    assert capabilities["open_application"]["shell"] is False


# ---------------------------------------------------------------------------
# open_application
# ---------------------------------------------------------------------------
def _policy(tmp_path: Path, **overrides: Any) -> ApplicationLaunchPolicy:
    values: dict[str, Any] = {
        "platform": "win32",
        "allowed": {"notepad": ("notepad.exe",)},
        "which": lambda name: rf"C:\Windows\System32\{name}",
        "allowed_arg_roots": [tmp_path],
    }
    values.update(overrides)
    return ApplicationLaunchPolicy(**values)


def test_open_application_launches_allowlisted_argv_and_reports_window(
    tmp_path: Path,
) -> None:
    launched: list[tuple[str, list[str], str | None]] = []

    def launcher(executable: str, args: list[str], cwd: str | None) -> Any:
        launched.append((executable, list(args), cwd))
        return SimpleNamespace(pid=2468)

    result = open_application(
        "notepad",
        args=["--new-window", str(tmp_path / "note.txt")],
        policy=_policy(tmp_path),
        launcher=launcher,
        window_resolver=lambda pid: [
            {
                "window_id": 77,
                "pid": pid,
                "title": "note.txt - Notepad",
                "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
            }
        ],
    )

    assert result["pid"] == 2468
    assert result["application"] == "notepad"
    assert result["executable"].lower().endswith("notepad.exe")
    assert result["args"] == ["--new-window", str(tmp_path / "note.txt")]
    assert result["window_found"] is True
    assert result["window"]["window_id"] == 77
    assert result["launch_method"] == "create_process"
    assert launched == [
        (r"C:\Windows\System32\notepad.exe", result["args"], None)
    ]


@pytest.mark.parametrize(
    "bad_args",
    [
        ["https://example.com"],
        ["ms-settings:privacy"],
        ["shell:AppsFolder"],
        ["file:///C:/Windows"],
        ["calc.exe & whoami"],
        ["--flag", "|", "cmd"],
        ["//server/share/file.txt"],
    ],
)
def test_open_application_rejects_url_schemes_and_shell_arguments(
    tmp_path: Path, bad_args: list[str]
) -> None:
    with pytest.raises(CuaError) as denied:
        open_application(
            "notepad",
            args=bad_args,
            policy=_policy(tmp_path),
            launcher=lambda *_args: SimpleNamespace(pid=1),
        )
    assert denied.value.code == "CUA_APP_LAUNCH_DENIED"


def test_open_application_rejects_unknown_and_noncanonical_executables(
    tmp_path: Path,
) -> None:
    with pytest.raises(CuaError) as unknown:
        open_application("calc", policy=_policy(tmp_path))
    assert unknown.value.code == "CUA_APP_LAUNCH_DENIED"

    with pytest.raises(CuaError) as hijack:
        open_application(
            "notepad",
            executable=r"C:\Users\Public\notepad.exe",
            policy=_policy(tmp_path),
        )
    assert hijack.value.code == "CUA_APP_LAUNCH_DENIED"
    assert "canonical" in hijack.value.message

    with pytest.raises(CuaError) as outside_arg:
        open_application(
            "notepad",
            args=[str(tmp_path.parent / "outside.txt")],
            policy=_policy(tmp_path),
        )
    assert outside_arg.value.code == "CUA_APP_LAUNCH_DENIED"


def test_open_application_accepts_explicit_canonical_path(tmp_path: Path) -> None:
    result = open_application(
        None,
        executable=r"C:\Windows\System32\notepad.exe",
        policy=_policy(tmp_path),
        launcher=lambda *_args: SimpleNamespace(pid=11),
        window_resolver=lambda _pid: [],
    )
    assert result["application"] == "notepad"
    assert result["pid"] == 11
    assert result["window_found"] is False


def test_open_application_blocks_shell_executables_and_failures(tmp_path: Path) -> None:
    with pytest.raises(CuaError) as blocked:
        open_application(
            "terminal",
            policy=_policy(
                tmp_path,
                allowed={"terminal": ("cmd.exe",)},
                which=lambda name: rf"C:\Windows\System32\{name}",
            ),
        )
    assert blocked.value.code == "CUA_APP_LAUNCH_DENIED"

    def broken(*_args: Any) -> Any:
        raise OSError("CreateProcess failed")

    with pytest.raises(CuaError) as failed:
        open_application(
            "notepad",
            policy=_policy(tmp_path),
            launcher=broken,
        )
    assert failed.value.code == "CUA_APP_LAUNCH_FAILED"
    assert "CreateProcess failed" in failed.value.message

    with pytest.raises(CuaError) as wrong_platform:
        open_application(
            "notepad",
            policy=_policy(tmp_path, platform="linux"),
        )
    assert wrong_platform.value.code == CUA_REQUIRES_WINDOWS


def test_open_application_capabilities_are_static_and_shell_free(tmp_path: Path) -> None:
    capabilities = open_application_capabilities(_policy(tmp_path))
    assert capabilities["supported"] is True
    assert capabilities["shell"] is False
    assert capabilities["allowlist"] == {"notepad": ["notepad.exe"]}
    assert "cmd.exe" in capabilities["blocked_executables"]


# ---------------------------------------------------------------------------
# Broker token / peer gates
# ---------------------------------------------------------------------------
class BrokerClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _broker(clock: BrokerClock | None = None) -> HelperBroker:
    return HelperBroker(
        b"x" * 32, clock=clock or BrokerClock(), token_ttl_seconds=30, peer_uid=1000
    )


def _peer(**overrides: Any) -> BrokerPeer:
    values: dict[str, Any] = {
        "pid": 43,
        "launcher_pid": 42,
        "launcher_identity": "helper@1.0:sha256:abc",
        "launcher_verified": True,
        "in_launcher_tree": True,
        "uid": 1000,
        "helper_id": "atlas-cua-helper",
    }
    values.update(overrides)
    return BrokerPeer(**values)


def _token(broker: HelperBroker, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "helper_id": "atlas-cua-helper",
        "launcher_pid": 42,
        "launcher_identity": "helper@1.0:sha256:abc",
        "session_id": "session-1",
        "generation": 2,
    }
    values.update(overrides)
    return broker.mint(**values)


def test_broker_token_is_hmac_bound_single_use_and_expires() -> None:
    clock = BrokerClock()
    broker = _broker(clock)
    token = _token(broker)

    verified = broker.verify(
        token.token,
        helper_id="atlas-cua-helper",
        peer=_peer(),
        session_id="session-1",
        generation=2,
    )
    assert verified.nonce == token.nonce
    assert verified.launcher_identity == "helper@1.0:sha256:abc"

    with pytest.raises(BrokerAuthError) as replay:
        broker.verify(
            token.token,
            helper_id="atlas-cua-helper",
            peer=_peer(),
            session_id="session-1",
            generation=2,
        )
    assert replay.value.code == CUA_BROKER_REPLAY

    fresh = _token(broker)
    clock.now += 31
    with pytest.raises(BrokerAuthError) as expired:
        broker.verify(
            fresh.token,
            helper_id="atlas-cua-helper",
            peer=_peer(),
            session_id="session-1",
            generation=2,
        )
    assert expired.value.code == "CUA_BROKER_EXPIRED"

    tampered = _token(broker)
    with pytest.raises(BrokerAuthError) as invalid:
        broker.verify(
            tampered.token[:-4] + "AAAA",
            helper_id="atlas-cua-helper",
            peer=_peer(),
            session_id="session-1",
            generation=2,
        )
    assert invalid.value.code == CUA_BROKER_UNAUTHORIZED


@pytest.mark.parametrize(
    "kwargs",
    [
        {"peer": None},
        {"peer": _peer(launcher_verified=False)},
        {"peer": _peer(in_launcher_tree=False)},
        {"peer": _peer(launcher_pid=99)},
        {"peer": _peer(launcher_identity="other")},
        {"peer": _peer(uid=2000)},
        {"peer": _peer(helper_id="other-helper")},
        {"peer": _peer(), "helper_id": "other-helper"},
        {"peer": _peer(), "session_id": "other-session"},
        {"peer": _peer(), "generation": 99},
    ],
)
def test_broker_rejects_missing_or_mismatched_peer_and_launcher(kwargs: dict[str, Any]) -> None:
    broker = _broker()
    token = _token(broker)
    values: dict[str, Any] = {
        "helper_id": "atlas-cua-helper",
        "session_id": "session-1",
        "generation": 2,
    }
    values.update(kwargs)
    if values.get("peer") is None:
        values["peer"] = None
    with pytest.raises(BrokerAuthError) as rejected:
        broker.verify(token.token, **values)
    assert rejected.value.code == CUA_BROKER_UNAUTHORIZED


def test_broker_revoke_invalidates_outstanding_tokens_not_future_ones() -> None:
    broker = _broker()
    first = _token(broker)
    second = broker.mint(
        helper_id="atlas-cua-helper",
        launcher_pid=42,
        launcher_identity="helper@1.0:sha256:abc",
        session_id="session-1",
        generation=2,
    )
    assert broker.revoke_session("session-1") >= 1
    with pytest.raises(BrokerAuthError) as revoked:
        broker.verify(
            first.token,
            helper_id="atlas-cua-helper",
            peer=_peer(),
            session_id="session-1",
            generation=2,
        )
    assert revoked.value.code == CUA_BROKER_UNAUTHORIZED

    fresh = broker.mint(
        helper_id="atlas-cua-helper",
        launcher_pid=42,
        launcher_identity="helper@1.0:sha256:abc",
        session_id="session-1",
        generation=3,
    )
    assert broker.verify(
        fresh.token,
        helper_id="atlas-cua-helper",
        peer=_peer(),
        session_id="session-1",
        generation=3,
    ).nonce == fresh.nonce
    assert broker.status()["tokens_rejected"] >= 1
    assert second.nonce != first.nonce


# ---------------------------------------------------------------------------
# Service integration: permission state machine + broker + lease
# ---------------------------------------------------------------------------
async def _grant(service: CuaService, session_id: str = "s1") -> str:
    granted = await service.request_access(
        session_id, reason="ax/broker test", scope="desktop", wait_timeout=1.0
    )
    return granted["grant_id"]


async def test_helper_route_requires_permission_and_broker_token() -> None:
    broker = _broker()
    service = CuaService(
        permission_mode="full_access",
        manual_approval=False,
        reads_require_grant=True,
        driver_factories={"windows": lambda: FakeCuaDriver()},
        helper_broker=broker,
    )
    try:
        with pytest.raises(CuaPermissionError) as missing_grant:
            service.mint_helper_token(
                "s1",
                None,
                launcher_pid=42,
                launcher_identity="helper@1.0:sha256:abc",
            )
        assert missing_grant.value.code == CUA_PERMISSION_REQUIRED

        grant_id = await _grant(service)
        token = service.mint_helper_token(
            "s1",
            grant_id,
            launcher_pid=42,
            launcher_identity="helper@1.0:sha256:abc",
            ttl_seconds=30,
        )
        assert token["generation"] == 1
        permit = service.authorize_helper_route(
            "s1",
            grant_id,
            token=token["token"],
            peer=_peer(),
        )
        assert permit.generation == 1
        assert permit.grant is not None and permit.grant.grant_id == grant_id

        with pytest.raises(BrokerAuthError) as replay:
            service.authorize_helper_route(
                "s1", grant_id, token=token["token"], peer=_peer()
            )
        assert replay.value.code == CUA_BROKER_REPLAY

        # A fresh token is rejected after stop (permission is latched first).
        fresh = service.mint_helper_token(
            "s1",
            grant_id,
            launcher_pid=42,
            launcher_identity="helper@1.0:sha256:abc",
        )
        await service.stop("s1")
        with pytest.raises(CuaPermissionError) as revoked:
            service.authorize_helper_route(
                "s1", grant_id, token=fresh["token"], peer=_peer()
            )
        assert revoked.value.code == CUA_PERMISSION_REVOKED
        with pytest.raises(BrokerAuthError) as broker_revoked:
            service.verify_helper_token(fresh["token"], peer=_peer())
        assert broker_revoked.value.code == CUA_BROKER_UNAUTHORIZED
    finally:
        await service.close()


async def test_helper_route_without_broker_or_helper_driver_fails_closed() -> None:
    plain = CuaService(
        permission_mode="full_access",
        manual_approval=False,
        driver_factories={"windows": lambda: FakeCuaDriver()},
    )
    try:
        grant_id = await _grant(plain)
        with pytest.raises(CuaPermissionError) as unavailable:
            plain.mint_helper_token(
                "s1", grant_id, launcher_pid=1, launcher_identity="helper"
            )
        assert unavailable.value.code == "CUA_BROKER_UNAVAILABLE"
    finally:
        await plain.close()

    broker = _broker()
    service = CuaService(
        permission_mode="full_access",
        manual_approval=False,
        driver_factories={"windows": lambda: FakeCuaDriver()},
        helper_broker=broker,
    )
    try:
        grant_id = await _grant(service)
        token = service.mint_helper_token(
            "s1", grant_id, launcher_pid=42, launcher_identity="helper@1.0:sha256:abc"
        )

        async def action(_guard: Any, _driver: Any) -> dict[str, Any]:
            return {"ok": True}

        with pytest.raises(CuaDriverError) as no_driver:
            await service.run_helper_guarded(
                "s1",
                grant_id,
                action,
                token=token["token"],
                peer=_peer(),
            )
        assert no_driver.value.code == CUA_DRIVER_UNAVAILABLE
    finally:
        await service.close()


async def test_ax_tree_and_open_application_are_gated_actions() -> None:
    service = CuaService(
        permission_mode="full_access",
        manual_approval=False,
        reads_require_grant=True,
        driver_factories={"windows": lambda: FakeCuaDriver()},
    )
    try:
        with pytest.raises(CuaPermissionError) as read_gate:
            await service.execute("s1", None, "ax_tree", {})
        assert read_gate.value.code == CUA_PERMISSION_REQUIRED

        grant_id = await _grant(service)
        tree = await service.execute("s1", grant_id, "ax_tree", {"window_id": 101})
        assert tree["node_count"] == 3
        located = await service.execute(
            "s1", grant_id, "locate_element", {"automation_id": "ok-button"}
        )
        assert located["element"]["role"] == "Button"
        launched = await service.execute(
            "s1", grant_id, "open_application", {"application": "notepad"}
        )
        assert launched["pid"] == 4321
        assert launched["launch_method"] == "create_process"
    finally:
        await service.close()


# ---------------------------------------------------------------------------
# Helper lifecycle: the token is minted only for a verified helper
# ---------------------------------------------------------------------------
class FakeProcess:
    pid = 7777

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _signed_archive(tmp_path: Path) -> tuple[Path, HelperManifest]:
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    archive = tmp_path / "helper.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("helper.exe", b"fake-helper-binary")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    private = Ed25519PrivateKey.generate()
    public_pem = private.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    signature = base64.b64encode(private.sign(archive.read_bytes())).decode("ascii")
    manifest = HelperManifest(
        version="1.0.0",
        archive_sha256=digest,
        executable="helper.exe",
        public_key=public_pem,
        signature=signature,
    )
    return archive, manifest


def test_helper_lifecycle_mints_and_verifies_broker_token(tmp_path: Path) -> None:
    archive, manifest = _signed_archive(tmp_path)
    captured: dict[str, str] = {}

    def spawn(_command: list[str], *, cwd: str, env: dict[str, str]) -> FakeProcess:
        captured.update(env)
        return FakeProcess()

    broker = _broker()
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        archive_root=tmp_path,
        process_table=lambda: [],
        spawn=spawn,
        broker=broker,
        launcher_pid=42,
    )
    installed = lifecycle.install(archive, manifest=manifest)
    assert installed["signature_state"] == "verified"
    ensured = lifecycle.ensure()
    assert ensured["healthy"] is True
    assert ensured["broker"]["token_outstanding"] is True

    token = captured["ATLAS_CUA_HELPER_BROKER_TOKEN"]
    identity = captured["ATLAS_CUA_HELPER_BROKER_LAUNCHER_IDENTITY"]
    assert identity.startswith("atlas-cua-helper@1.0.0:sha256:")
    verified = lifecycle.verify_helper_peer(
        token,
        BrokerPeer(
            pid=7777,
            launcher_pid=42,
            launcher_identity=identity,
            launcher_verified=True,
            in_launcher_tree=True,
            uid=1000,
            helper_id="atlas-cua-helper",
        ),
    )
    assert verified.nonce
    with pytest.raises(BrokerAuthError) as replay:
        lifecycle.verify_helper_peer(
            token,
            BrokerPeer(
                pid=7777,
                launcher_pid=42,
                launcher_identity=identity,
                launcher_verified=True,
                in_launcher_tree=True,
                uid=1000,
                helper_id="atlas-cua-helper",
            ),
        )
    assert replay.value.code == CUA_BROKER_REPLAY

    stopped = lifecycle.stop()
    assert stopped["running"] is False
    assert stopped["broker"]["token_outstanding"] is False
    with pytest.raises(CuaError) as no_token:
        lifecycle.verify_helper_peer(token, None)
    assert no_token.value.code == CUA_BROKER_UNAUTHORIZED


def test_helper_lifecycle_refuses_unverified_helper_before_spawning(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "unsigned.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("helper.exe", b"unsigned")
    manifest = HelperManifest(
        version="1.0.0",
        archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        executable="helper.exe",
    )
    spawned: list[Any] = []
    lifecycle = HelperLifecycle(
        tmp_path / "helper",
        archive_root=tmp_path,
        process_table=lambda: [],
        spawn=lambda *args, **kwargs: spawned.append((args, kwargs)),
        broker=_broker(),
    )
    lifecycle.install(archive, manifest=manifest)
    result = lifecycle.ensure()
    assert result["healthy"] is False
    assert result["failure_kind"] == "unverified"
    assert spawned == []
    assert result["broker"]["tokens_minted"] == 0


# ---------------------------------------------------------------------------
# Tool facade / REST capabilities
# ---------------------------------------------------------------------------
async def test_tool_facade_exposes_ax_and_open_app_through_existing_tools() -> None:
    from atlas.tools.computer_use import ComputerUseRuntime

    runtime = ComputerUseRuntime()
    real_driver = runtime._driver
    fake = FakeCuaDriver()
    runtime._driver = fake
    run_id = "run-ax-open"
    try:
        refused = await runtime.call_tool(
            "computer_ax_tree", {"window_id": 101}, run_id=run_id
        )
        assert refused["is_error"]
        assert "approved grant_id" in refused["data"]["error"]
        assert fake.calls == []

        granted = await runtime.call_tool(
            "computer_request_access",
            {"reason": "ax facade", "scope": "desktop"},
            run_id=run_id,
        )
        assert not granted["is_error"], granted
        grant_id = granted["data"]["grant_id"]

        tree = await runtime.call_tool(
            "computer_ax_tree",
            {"window_id": 101, "max_depth": 3, "grant_id": grant_id},
            run_id=run_id,
        )
        assert not tree["is_error"], tree
        assert tree["data"]["node_count"] == 3

        located = await runtime.call_tool(
            "computer_window",
            {
                "action": "locate_element",
                "automation_id": "ok-button",
                "grant_id": grant_id,
            },
            run_id=run_id,
        )
        assert not located["is_error"], located
        assert located["data"]["element"]["role"] == "Button"

        launched = await runtime.call_tool(
            "computer_open_app",
            {"application": "notepad", "grant_id": grant_id},
            run_id=run_id,
        )
        assert not launched["is_error"], launched
        assert launched["data"]["launch_method"] == "create_process"

        observed = await runtime.call_tool(
            "computer_observe",
            {"target": "desktop", "include_ax_tree": True, "grant_id": grant_id},
            run_id=run_id,
        )
        assert not observed["is_error"], observed
        assert observed["data"]["ax_tree"]["node_count"] == 3

        capabilities = runtime.capabilities()
        assert "ax_tree" in capabilities["actions"]
        assert capabilities["official_helper"] is False
    finally:
        await runtime.shutdown()
        if real_driver is not None and real_driver is not fake:
            real_driver.close()


async def test_status_endpoint_advertises_capabilities_and_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import atlas.config
    import atlas.tools.x2.computer as x2_computer

    monkeypatch.setattr(atlas.config, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(
        x2_computer, "status_snapshot", lambda: {"ok": True, "ready": True}
    )
    from atlas.api.computer_router import router

    app = FastAPI()
    app.include_router(router)
    lifecycle = HelperLifecycle(
        tmp_path / "helper", process_table=lambda: [], broker=_broker()
    )
    app.state.cua_helper_lifecycle = lifecycle

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        status = await client.get("/api/computer/status")
        helper = await client.get("/api/computer/helper/status")

    payload = status.json()
    assert status.status_code == 200
    capabilities = payload["capabilities"]
    assert capabilities["official_helper"] is False
    assert capabilities["ax_tree"]["locator_strategies"] == [
        "automation_id",
        "name_role",
        "path",
    ]
    assert capabilities["open_application"]["shell"] is False
    assert capabilities["helper_broker"]["scheme"] == "hmac-sha256-one-time"

    helper_payload = helper.json()
    assert helper_payload["installed"] is False
    assert helper_payload["broker"]["enabled"] is True


# ---------------------------------------------------------------------------
# Real Windows probe (read-only, desktop lane)
# ---------------------------------------------------------------------------
@pytest.mark.desktop
def test_real_windows_uia_tree_smoke() -> None:
    if os.name != "nt":
        pytest.skip("real UIA probe requires Windows")
    from atlas.cua.drivers.windows import WindowsCuaDriver
    from atlas.cua.errors import CUA_AX_UNAVAILABLE

    driver = WindowsCuaDriver()
    try:
        hwnd = int(driver.user32.GetForegroundWindow() or 0)
        if not hwnd:
            pytest.skip("no foreground window is available")
        try:
            tree = driver.ax_tree(
                window_id=hwnd,
                max_depth=1,
                max_nodes=20,
                timeout_seconds=10.0,
            )
        except CuaError as exc:
            if exc.code == CUA_AX_UNAVAILABLE:
                pytest.skip(f"Windows UIA is unavailable: {exc.message}")
            raise
        assert tree["ok"] is True
        assert tree["node_count"] >= 1
        assert tree["root"]["role"]
        assert "locator" in tree["root"]
        assert tree["limits"]["max_depth"] == 1
    finally:
        driver.close()
