"""Wave 5 W5-5: the plugin installer waits on ApprovalService, not on its own event.

The contract under test is a single decision source for install-time build
scripts: the profile policy is a pre-authorization cache, every undecided build
is registered as one native approval ask, and allow / deny / timeout / session
cancellation each settle the installer's real wait path. No second wait loop
exists, so a withdrawn ask can never leave an install task hanging.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from atlas.plugins.runtime import PluginRuntime
from atlas.safety.approval_service import ApprovalService

pytestmark = pytest.mark.unit


def _scripted_package(
    tmp_path: Path,
    *,
    name: str = "native-approval-plugin",
    scripts: dict[str, str] | None = None,
    dependencies: dict[str, str] | None = None,
) -> Path:
    root = tmp_path / "source" / name
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8",
    )
    package: dict[str, object] = {"name": name, "version": "1.0.0"}
    if scripts:
        package["scripts"] = scripts
    if dependencies:
        package["dependencies"] = dependencies
    (root / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    return root


async def _wait_status(
    runtime: PluginRuntime, request_id: str, statuses: set[str], *, timeout: float = 10.0,
) -> dict:
    deadline = time.monotonic() + timeout
    snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    while snapshot["status"] not in statuses:
        assert time.monotonic() < deadline, snapshot
        await asyncio.sleep(0.01)
        snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    return snapshot


async def _pending_ask(service: ApprovalService, session: str):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        requests = service.pending_requests(session)
        if requests:
            return requests[0]
        await asyncio.sleep(0.01)
    raise AssertionError(f"no pending approval ask for {session}")


def _runner(calls: list[str], *, output: str = "ok"):
    async def run(_request_id: str, cwd: Path, _registry: str | None, _args: list[str]):
        calls.append(str(cwd))
        return 0, output

    return run


def test_build_ask_is_a_native_approval_and_allow_once_completes(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        records: list[dict] = []
        service = ApprovalService(audit=records.append)
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["phase"] == "build_approval", blocked
        assert blocked["approvalService"] == "injected", blocked
        assert blocked["approvalRequired"] == ["native-approval-plugin"], blocked
        assert blocked["buildScripts"] == ["postinstall"], blocked
        assert calls == [], "pnpm must not run before the native decision"

        request = await _pending_ask(service, "plugin-install:w5")
        assert request.tool_name == "plugin_install", request
        assert request.operation == "plugin_install", request
        assert request.risk.value == "high", request
        assert request.session_id == "plugin-install:w5"
        assert request.arguments["plugin"] == "native-approval-plugin"
        assert request.arguments["buildScripts"] == ["postinstall"]
        assert request.arguments["source"] == str(source)
        # The id published on the operation is the id the decision surface settles.
        assert blocked["approvalRequestId"] == str(request.id)
        assert blocked["approvalRequestIds"] == {"native-approval-plugin": str(request.id)}
        # The policy file stays the pre-authorization cache, not the decision.
        assert runtime.build_approval_policy("w5").pending == ["native-approval-plugin"]

        outcome = await service.decide(request.id, "allow")
        assert outcome.value == "allowed-once"
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        assert len(calls) == 1, calls
        assert completed["executedBuildPackages"] == ["native-approval-plugin"], completed
        assert (tmp_path / "installed" / "native-approval-plugin" / "plugin.json").is_file()
        assert service.pending_ids("plugin-install:w5") == ()
        assert [record["event"] for record in records if record["request_id"] == str(request.id)] == [
            "requested", "decided",
        ]
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_rejected_build_ask_fails_install_and_cleans_the_stage(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        request = await _pending_ask(service, "plugin-install:w5")
        assert blocked["approvalRequestId"] == str(request.id)

        outcome = await service.decide(request.id, "deny", reason="no install scripts")
        assert outcome.value == "rejected"
        failed = await _wait_status(runtime, started["requestId"], {"failed", "completed", "cancelled"})
        assert failed["status"] == "failed", failed
        assert failed["error"] == "build_approval_denied", failed
        assert failed["approvalOutcome"] == "rejected", failed
        assert calls == [], "a rejected install must never run pnpm"
        base = tmp_path / "installed"
        assert not (base / "native-approval-plugin").exists()
        # The transaction and staging directories are removed with the install.
        assert not (base / ".transactions").exists()
        assert not list(base.glob(".prepared-*"))
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_build_ask_timeout_cancels_the_install(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        runtime.install_approval_timeout = 0.2
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        cancelled = await _wait_status(
            runtime, started["requestId"], {"cancelled", "failed"}, timeout=10,
        )
        assert cancelled["status"] == "cancelled", cancelled
        assert cancelled["approvalOutcome"] == "cancelled", cancelled
        assert calls == []
        assert service.pending_ids("plugin-install:w5") == ()
        assert not (tmp_path / "installed" / "native-approval-plugin").exists()
        assert runtime._install_tasks[started["requestId"]].done()
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_session_cancellation_terminates_the_registered_process_and_task(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        request = await _pending_ask(service, "plugin-install:w5")

        # A real child process stands in for pnpm: withdrawal must terminate the
        # process tree through the same code path a package-manager run uses.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        runtime._install_processes[started["requestId"]] = process

        cancelled_ids = await service.cancel_session("plugin-install:w5")
        assert cancelled_ids == (request.id,)
        cancelled = await _wait_status(
            runtime, started["requestId"], {"cancelled", "failed"}, timeout=10,
        )
        assert cancelled["status"] == "cancelled", cancelled
        assert runtime._install_tasks[started["requestId"]].done()
        await asyncio.wait_for(process.wait(), timeout=10)
        assert process.returncode is not None
        assert service.pending_ids("plugin-install:w5") == ()
        assert calls == []
        if process.returncode is None:  # pragma: no cover - defensive cleanup
            process.kill()
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_cancel_install_operation_withdraws_the_native_ask(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        runtime._run_package_manager = _runner([])
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert len(service.pending_ids("plugin-install:w5")) == 1

        result = await runtime.cancel_install_operation(started["requestId"])
        assert result["status"] == "cancelled", result
        assert service.pending_ids("plugin-install:w5") == ()
        assert runtime._install_tasks[started["requestId"]].done()
        assert runtime._install_approval_requests.get(started["requestId"], {}) == {}
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_blocked_transitive_scripts_use_the_same_native_ask(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, dependencies={"direct-dep": "1.0.0"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls = 0

        async def pnpm(_request_id: str, _cwd: Path, _registry: str | None, _args: list[str]):
            nonlocal calls
            calls += 1
            if calls == 1:
                return 1, "ERR_PNPM_IGNORED_BUILDS\nIgnored build scripts: @fixture/native-build@1.0.0"
            return 0, "approved build completed"

        runtime._run_package_manager = pnpm
        started = await runtime.start_install_operation(source, approval_profile="w5")
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["phase"] == "script_approval", blocked
        assert blocked["approvalRequired"] == ["@fixture/native-build"], blocked
        request = await _pending_ask(service, "plugin-install:w5")
        assert request.arguments["build"] == "@fixture/native-build", request
        assert request.arguments["plugin"] == "native-approval-plugin", request
        assert calls == 1
        assert not (tmp_path / "installed" / "native-approval-plugin").exists()

        await service.decide(request.id, "allow-session")
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        assert calls == 2
        assert completed["executedBuildPackages"] == ["@fixture/native-build"], completed
        # allow-session records a scoped grant for the profile's install session.
        grants = service.grants("plugin-install:w5")
        assert [(grant.tool_name, grant.path_prefix) for grant in grants] == [("plugin_install", None)]
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_legacy_approve_builds_feeds_the_native_ask(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        request = await _pending_ask(service, "plugin-install:w5")

        runtime.approve_builds(["native-approval-plugin"], profile="w5")
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        assert service.outcome_of(request.id).value == "allowed-once"
        assert calls
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_approvals_router_reuses_the_native_ask_instead_of_mirroring_it(tmp_path: Path) -> None:
    """One build decision must surface as one card in /api/approvals."""
    from atlas.api.app_services import AppServices
    from atlas.api.approval_router import _sync_build_approvals

    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        native = await _pending_ask(service, "plugin-install:w5")

        services = AppServices(plugin_runtime=runtime, approval_service=service)
        surfaced = await _sync_build_approvals(services, service, "w5")
        assert [request.id for request in surfaced] == [native.id], surfaced
        assert service.pending_ids("plugin-build:w5") == (), "mirror ask must not duplicate"

        await service.decide(surfaced[0].id, "allow")
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_grant_revoke_route_really_withdraws_a_session_grant(tmp_path: Path) -> None:
    """The Inspector's undo calls a literal route that mutates the real service."""
    import httpx
    from fastapi import FastAPI

    from atlas.api.app_services import AppServices
    from atlas.api.approval_router import router as approval_router

    async def scenario() -> None:
        service = ApprovalService()
        published: list[str] = []
        task = asyncio.create_task(service.request(
            tool_name="files_write", session_id="grant-session",
            arguments={"path": "C:/ws/a.txt"},
            on_pending=lambda request: published.append(str(request.id)),
        ))
        while not published:
            await asyncio.sleep(0.01)
        await service.decide(published[0], "allow-session")
        await task
        grants = service.grants("grant-session")
        assert [(grant.tool_name, grant.path_prefix) for grant in grants] == [
            ("files_write", "C:\\ws\\a.txt"),
        ]

        app = FastAPI()
        app.state.services = AppServices(approval_service=service)
        app.include_router(approval_router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://atlas.test") as client:
            listed = await client.get("/api/approvals/grants")
            assert listed.status_code == 200, listed.text
            assert len(listed.json()["grants"]) == 1

            revoked = await client.delete(
                "/api/approvals/grants",
                params={"session_id": "grant-session", "tool": "files_write",
                        "path_prefix": grants[0].path_prefix},
            )
            assert revoked.status_code == 200, revoked.text
            assert revoked.json()["revoked"] is True, revoked.json()
            assert service.grants("grant-session") == ()
            assert (await client.get("/api/approvals/grants")).json()["grants"] == []

            missing = await client.delete(
                "/api/approvals/grants",
                params={"session_id": "grant-session", "tool": "files_write",
                        "path_prefix": grants[0].path_prefix},
            )
            assert missing.status_code == 404, missing.text
            assert missing.json()["detail"] == "grant not found"
            # The literal route answered; the request-id catch-all did not.
            assert "unknown approval request" not in missing.text

    asyncio.run(scenario())


def test_unbound_service_degrades_visibly_and_strict_mode_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def degraded() -> None:
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="w5")
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["approvalService"] == "degraded", blocked
        assert runtime.approval_service is None
        assert runtime._isolated_approval_service is not None
        runtime.approve_builds(["native-approval-plugin"], profile="w5")
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        await runtime.close_install_operations()

    asyncio.run(degraded())

    monkeypatch.setenv("ATLAS_REQUIRE_APPROVAL_SERVICE", "1")

    async def strict() -> None:
        runtime = PluginRuntime([tmp_path / "strict-installed"], tmp_path / "strict-state.json")
        calls: list[str] = []
        runtime._run_package_manager = _runner(calls)
        started = await runtime.start_install_operation(source, approval_profile="strict")
        failed = await _wait_status(runtime, started["requestId"], {"failed", "completed", "cancelled"})
        assert failed["status"] == "failed", failed
        assert failed["error"] == "approval_service_unavailable", failed
        assert calls == []
        assert not (tmp_path / "strict-installed" / "native-approval-plugin").exists()
        await runtime.close_install_operations()

    asyncio.run(strict())


def test_install_approval_never_grants_runtime_hook_trust(tmp_path: Path) -> None:
    """Approving a build must not write hook trust; the two stores stay apart."""
    from atlas.runtime.hooks import HookStore

    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        service = ApprovalService()
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime.set_approval_service(service)
        runtime._run_package_manager = _runner([])
        hook_store = HookStore(tmp_path / "hooks.toml")
        started = await runtime.start_install_operation(source, approval_profile="w5")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        request = await _pending_ask(service, "plugin-install:w5")
        await service.decide(request.id, "allow-session")
        await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert not hook_store._trust_path.exists(), "build approval leaked hook trust"
        stored = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        assert "hooks" not in stored and "hook_trust" not in stored
        policy = runtime.build_approval_policy("w5")
        assert policy.is_approved("native-approval-plugin") is False, (
            "allow-session must not rewrite the static policy cache"
        )
        await runtime.close_install_operations()

    asyncio.run(scenario())