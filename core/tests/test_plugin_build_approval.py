"""Install-time build authorization ported from DSH's plugin manager.

Covers the acceptance surface: credentials in a spec are refused, a first
install with a lifecycle script is blocked until its profile approves it,
approval persists for the next install, profiles stay isolated, build approval
and hook trust never cross-grant, and concurrent approvals do not lose writes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atlas.plugins.build_approval import (
    UNDECIDED_BUILD,
    InvalidInstallSpecError,
    StaleBuildApprovalError,
    approve_builds,
    blocked_build_names,
    carries_credential,
    parse_install_spec,
    read_policy,
    record_pending_builds,
    with_next_step,
)
from atlas.plugins.runtime import PluginRuntime

pytestmark = pytest.mark.unit


def _scripted_package(
    tmp_path: Path,
    *,
    name: str = "scripted-plugin",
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


def test_parse_install_spec_forms_and_credential_detection(tmp_path: Path) -> None:
    registry = parse_install_spec("@scope/pkg@^1.2")
    assert (registry.kind, registry.name, registry.range) == ("registry", "@scope/pkg", "^1.2")
    plain = parse_install_spec("pkg@1")
    assert (plain.kind, plain.name, plain.range) == ("registry", "pkg", "1")
    assert parse_install_spec("github:owner/repo").kind == "git"
    assert parse_install_spec("owner/repo").kind == "git"
    assert parse_install_spec("git@github.com:owner/repo.git").kind == "git"
    assert parse_install_spec("https://example.invalid/plugin.git").kind == "git"
    assert parse_install_spec(str(tmp_path)).kind == "path"
    assert parse_install_spec("https://example.invalid/plugin.tgz").kind == "tarball"

    for invalid in ("", "   ", "./relative", "../relative", "bad name", "@scope/pkg@"):
        with pytest.raises(InvalidInstallSpecError):
            parse_install_spec(invalid)

    credentialed = (
        "https://user:pass@example.invalid/plugin.git",
        "git+https://ghp_token@github.com/owner/repo.git",
        "https://github.com/owner/repo.git?access_token=abc",
        "ssh://user:secret@example.invalid/repo.git",
        "user:pass@example.invalid/repo.git",
    )
    for spec in credentialed:
        assert carries_credential(spec), spec
    for spec in (
        "https://example.invalid/plugin.git",
        "https://example.invalid/plugin.git?ref=main",
        "git@github.com:owner/repo.git",
        "ssh://git@example.invalid/repo.git",
        "github:owner/repo",
        "owner/repo",
        "@scope/pkg@1.2.3",
    ):
        assert not carries_credential(spec), spec


def test_install_rejects_credential_bearing_git_spec_before_starting(tmp_path: Path) -> None:
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        with pytest.raises(InvalidInstallSpecError, match="credentials"):
            await runtime.start_install_operation(
                "https://user:pass@example.invalid/plugin.git", source_type="git",
            )
        assert runtime._install_operations == {}
        assert runtime._state["install_requests"] == {}

    asyncio.run(scenario())
    with pytest.raises(InvalidInstallSpecError, match="credentials"):
        runtime.install_git(
            "https://user:pass@example.invalid/plugin.git", name="credentialed",
        )


def test_first_install_blocks_postinstall_until_profile_approval_then_reinstall_allowed(
    tmp_path: Path,
) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})
    state = tmp_path / "state.json"

    async def scenario() -> None:
        runtime = PluginRuntime([tmp_path / "installed"], state)
        calls: list[str] = []

        async def runner(_request_id: str, cwd: Path, _registry: str | None, _args: list[str]):
            calls.append(str(cwd))
            return 0, "postinstall executed"

        runtime._run_package_manager = runner
        started = await runtime.start_install_operation(source, approval_profile="work")
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["phase"] == "build_approval", blocked
        assert blocked["pendingBuilds"] == ["scripted-plugin"], blocked
        assert blocked["approvalRequired"] == ["scripted-plugin"], blocked
        assert blocked["buildScripts"] == ["postinstall"], blocked
        assert "approve" in blocked["nextStep"].lower(), blocked
        assert calls == [], "pnpm must not run before approval"

        pending = runtime.pending_builds("work")
        assert pending["pendingBuilds"] == ["scripted-plugin"], pending
        assert runtime.pending_builds("other")["pendingBuilds"] == []
        policy_text = runtime.build_approval_policy("work").path.read_text(encoding="utf-8")
        assert UNDECIDED_BUILD in policy_text
        assert "scripted-plugin" in policy_text

        approved = runtime.approve_builds(["scripted-plugin"], profile="work")
        assert approved["approvedBuilds"] == ["scripted-plugin"], approved
        done = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert done["status"] == "completed", done
        assert calls and len(calls) == 1, calls
        assert done["executedBuildPackages"] == ["scripted-plugin"], done
        assert (tmp_path / "installed" / "scripted-plugin" / "plugin.json").is_file()
        await runtime.close_install_operations()

        # Re-entering the install in the same approved profile executes directly.
        rerun = PluginRuntime([tmp_path / "installed"], state)
        calls.clear()
        rerun._run_package_manager = runner
        second = await rerun.start_install_operation(source, approval_profile="work")
        result = await _wait_status(rerun, second["requestId"], {"completed", "failed"})
        assert result["status"] == "completed", result
        assert result.get("approvalRequired", []) == [], result
        assert len(calls) == 1, calls
        await rerun.close_install_operations()

    asyncio.run(scenario())


def test_build_approval_is_isolated_between_profiles(tmp_path: Path) -> None:
    source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

    async def scenario() -> None:
        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

        async def runner(_request_id: str, _cwd: Path, _registry: str | None, _args: list[str]):
            return 0, "ok"

        runtime._run_package_manager = runner
        alpha = await runtime.start_install_operation(source, approval_profile="alpha")
        await _wait_status(runtime, alpha["requestId"], {"awaiting_approval"})
        runtime.approve_builds(["scripted-plugin"], profile="alpha")
        assert (await _wait_status(
            runtime, alpha["requestId"], {"completed"},
        ))["status"] == "completed"

        beta = await runtime.start_install_operation(source, approval_profile="beta")
        beta_blocked = await _wait_status(runtime, beta["requestId"], {"awaiting_approval"})
        assert beta_blocked["pendingBuilds"] == ["scripted-plugin"], beta_blocked
        assert runtime.build_approval_policy("alpha").is_approved("scripted-plugin") is True
        assert runtime.build_approval_policy("beta").is_approved("scripted-plugin") is False
        assert runtime.pending_builds("beta")["pendingBuilds"] == ["scripted-plugin"]
        assert runtime.pending_builds("alpha")["pendingBuilds"] == []
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_hook_trust_and_build_approval_do_not_cross_grant(tmp_path: Path) -> None:
    from atlas.runtime.hooks import HookStore

    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "local_file", "hooks": [
            {"type": "command", "command": "python", "args": ["review-me.py"]},
        ]}],
        "PostToolUse": [{"hooks": [
            {"type": "command", "command": "python", "args": ["stay-unreviewed.py"]},
        ]}],
    }}), encoding="utf-8")
    store = HookStore(tmp_path / "hooks.toml")
    hooks = [
        hook for hook in store.list_all(str(project))
        if str(hook.get("source", "")).startswith("claude:project:")
    ]
    assert len(hooks) == 2, hooks
    reviewed = next(hook for hook in hooks if hook["event"] == "PreToolUse")
    unreviewed = next(hook for hook in hooks if hook["event"] == "PostToolUse")
    reviewed_status = store.trust_status(reviewed)
    assert reviewed_status["trust_state"] == "unreviewed"

    profile_dir = tmp_path / "profile-default"
    assert record_pending_builds(profile_dir, names=["scripted-plugin"]) == ["scripted-plugin"]

    store.set_hook_trust(
        reviewed["id"], True, fingerprint=reviewed_status["trust_fingerprint"],
        cwd=str(project),
    )
    # Hook trust is not build approval.
    policy = read_policy(profile_dir)
    assert policy.pending == ["scripted-plugin"]
    assert policy.is_approved("scripted-plugin") is False

    approve_builds(profile_dir, ["scripted-plugin"])
    # Build approval is not hook trust.
    assert policy.is_approved("scripted-plugin") is True
    assert store.trust_status(unreviewed)["trust_state"] == "unreviewed"
    assert store.trust_status(unreviewed)["trusted"] is False
    assert store.trust_status(reviewed)["trust_state"] == "approved"
    assert store._trust_path != policy.path


def test_concurrent_approvals_preserve_every_write_and_refuse_stale_names(
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile-concurrent"
    names = [f"@scope/plugin-{index}" for index in range(24)]
    assert record_pending_builds(profile_dir, names=names) == names

    def approve_one(name: str) -> list[str]:
        return approve_builds(profile_dir, [name])

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(approve_one, names))
    assert len(results) == len(names)

    policy = read_policy(profile_dir)
    assert policy.pending == []
    assert sorted(policy.approved) == sorted(names)
    assert not list(profile_dir.glob("*.tmp"))
    if os.name != "nt":
        mode = os.stat(policy.path).st_mode
        assert mode & 0o077 == 0, oct(mode)

    with pytest.raises(StaleBuildApprovalError) as stale:
        approve_builds(profile_dir, ["@scope/ghost"])
    assert stale.value.names == ["@scope/ghost"]
    assert sorted(read_policy(profile_dir).approved) == sorted(names)


def test_blocked_build_names_excludes_wildcards_versions_and_credentials(
    tmp_path: Path,
) -> None:
    output = (
        "ERR_PNPM_IGNORED_BUILDS\n"
        "Ignored build scripts: @scope/one@1.0.0, plain@2.0.0, *, bad-name? , "
        "https://u:p@example.invalid/x.git@1.0.0\n"
    )
    assert blocked_build_names(output) == ["@scope/one", "plain"]
    git_dep = (
        "ERR_PNPM_GIT_DEP_PREPARE_NOT_ALLOWED\n"
        "allowBuilds:\n"
        "  packages/native@git+https://example.invalid/owner/repo: true\n"
    )
    assert blocked_build_names(git_dep) == [
        "packages/native@git+https://example.invalid/owner/repo",
    ]
    with pytest.raises(ValueError, match="credentials"):
        record_pending_builds(
            tmp_path / "profile", names=["https://user:pass@example.invalid/repo.git"],
        )


def test_with_next_step_names_pending_builds_and_keeps_applied_results() -> None:
    blocked = with_next_step({"status": "awaiting_approval", "pendingBuilds": ["pkg-a", "pkg-b"]})
    assert blocked["application"] == "blocked"
    assert "pkg-a, pkg-b" in blocked["nextStep"]
    assert "approve" in blocked["nextStep"].lower()
    assert "nextStep" not in with_next_step({"status": "completed"})
    failed = with_next_step({"status": "failed", "error": "invalid-spec"})
    assert "Retry with an npm package name" in failed["nextStep"]


def test_install_build_approval_routes_are_separate_from_hook_trust(tmp_path: Path) -> None:
    from fastapi import HTTPException

    from atlas.api import hook_trust_router
    from atlas.api.app_services import AppServices
    from atlas.api.hook_trust_router import (
        InstallBuildApprovalRequest,
        approve_install_builds,
        list_install_build_approvals,
    )

    registered = {
        (getattr(route, "path", ""), method)
        for route in hook_trust_router.router.routes
        for method in (getattr(route, "methods", set()) or set())
    }
    assert ("/api/hooks/trust", "GET") in registered
    assert ("/api/hooks/{hook_id}/trust", "PUT") in registered
    assert ("/api/plugins/build-approvals", "GET") in registered
    assert ("/api/plugins/build-approvals/approve", "POST") in registered

    async def scenario() -> None:
        source = _scripted_package(tmp_path, scripts={"postinstall": "node write-marker.js"})

        async def runner(_request_id: str, _cwd: Path, _registry: str | None, _args: list[str]):
            return 0, "postinstall executed"

        runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
        runtime._run_package_manager = runner
        services = AppServices(plugin_runtime=runtime)
        started = await runtime.start_install_operation(source, approval_profile="default")
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})

        pending = await list_install_build_approvals(services)
        assert pending["pendingBuilds"] == ["scripted-plugin"], pending
        assert pending["waitingOperations"][0]["requestId"] == started["requestId"], pending

        async def expect(status: int, **body):
            with pytest.raises(HTTPException) as caught:
                await approve_install_builds(services, InstallBuildApprovalRequest(**body))
            assert caught.value.status_code == status, caught.value.detail

        await expect(422, requestId=started["requestId"], builds=["*"])
        await expect(409, requestId=started["requestId"], builds=["scripted-plugin"],
                     profile="other")
        await expect(409, requestId=started["requestId"], builds=["not-pending"])

        approved = await approve_install_builds(services, InstallBuildApprovalRequest(
            requestId=started["requestId"], builds=["scripted-plugin"],
        ))
        assert approved["pendingBuilds"] == [], approved
        assert approved["approvedBuilds"] == ["scripted-plugin"], approved
        done = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert done["status"] == "completed", done

        await expect(409, requestId=started["requestId"], builds=["scripted-plugin"])
        other_profile = await list_install_build_approvals(services, profile="other")
        assert other_profile["pendingBuilds"] == []
        with pytest.raises(HTTPException) as invalid:
            await list_install_build_approvals(services, profile="../escape")
        assert invalid.value.status_code == 422
        await runtime.close_install_operations()

    asyncio.run(scenario())
