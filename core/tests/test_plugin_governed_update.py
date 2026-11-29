"""Governed upgrade path for installed plugins (B-F09-PLUGIN-TOOLS-01).

An upgrade is not a file copy: it has to re-run the staged install so a new
lifecycle script is gated by the profile policy and a failed build restores the
version that was installed before.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from atlas.plugins.runtime import PluginRuntime

pytestmark = pytest.mark.unit


def _write_plugin(root: Path, *, version: str, package_name: str = "scripted-plugin",
                  postinstall: str = "node write-marker.js") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "scripted", "version": version}), encoding="utf-8",
    )
    (root / "package.json").write_text(json.dumps({
        "name": package_name, "version": version,
        "scripts": {"postinstall": postinstall},
    }), encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")


def _marketplace(tmp_path: Path) -> Path:
    market = tmp_path / "market"
    market.mkdir(parents=True)
    (market / "marketplace.json").write_text(json.dumps({
        "name": "fixture-market",
        "plugins": [{
            "name": "scripted", "description": "fixture",
            "source": "plugins/scripted",
        }],
    }), encoding="utf-8")
    _write_plugin(market / "plugins" / "scripted", version="1.0.0")
    return market


async def _wait_status(runtime: PluginRuntime, request_id: str, statuses: set[str],
                       *, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    while snapshot["status"] not in statuses:
        assert time.monotonic() < deadline, snapshot
        await asyncio.sleep(0.01)
        snapshot = await runtime.wait_install_operation(request_id, wait_seconds=0)
    return snapshot


def _runner(*, fail_versions: set[str] = frozenset()):
    async def run(_request_id: str, cwd: Path, _registry: str | None, _args: list[str]):
        package = json.loads((cwd / "package.json").read_text(encoding="utf-8"))
        version = str(package.get("version") or "")
        if version in fail_versions:
            return 1, "ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL postinstall failed"
        (cwd / "built.txt").write_text(version, encoding="utf-8")
        return 0, "postinstall executed"

    return run


def test_failed_upgrade_restores_the_previous_version(tmp_path: Path) -> None:
    market = _marketplace(tmp_path)
    state = tmp_path / "state.json"
    installed = tmp_path / "installed"
    runtime = PluginRuntime([installed], state)

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        started = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["pendingBuilds"] == ["scripted-plugin"], blocked
        runtime.approve_builds_for_operation(
            started["requestId"], ["scripted-plugin"], profile="work",
        )
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        target = installed / "scripted"
        assert json.loads((target / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
        assert (target / "built.txt").read_text(encoding="utf-8") == "1.0.0"

        # The upgrade ships a broken postinstall: the transaction must fail and
        # the previously installed version must still be complete and readable.
        _write_plugin(market / "plugins" / "scripted", version="2.0.0")
        runtime._run_package_manager = _runner(fail_versions={"2.0.0"})
        update = await runtime.start_update_operation("scripted", approval_profile="work")
        failed = await _wait_status(runtime, update["requestId"], {"failed", "cancelled"})
        assert failed["status"] == "failed", failed
        assert failed.get("rollback"), failed

        assert json.loads((target / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
        assert (target / "built.txt").read_text(encoding="utf-8") == "1.0.0"
        source = runtime._state["sources"]["scripted"]
        assert source["source"] == "marketplace"

        # A fixed 2.0.0 upgrade now lands, through the same transaction.
        runtime._run_package_manager = _runner()
        fixed = await runtime.start_update_operation("scripted", approval_profile="work")
        landed = await _wait_status(runtime, fixed["requestId"], {"completed", "failed"})
        assert landed["status"] == "completed", landed
        assert json.loads((target / "plugin.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
        assert (target / "built.txt").read_text(encoding="utf-8") == "2.0.0"
        assert runtime._enabled["scripted"] is True
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_upgrade_introducing_a_new_build_name_waits_for_that_profile(tmp_path: Path) -> None:
    market = _marketplace(tmp_path)
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        first = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        blocked = await _wait_status(runtime, first["requestId"], {"awaiting_approval"})
        assert blocked["pendingBuilds"] == ["scripted-plugin"], blocked
        runtime.approve_builds_for_operation(
            first["requestId"], ["scripted-plugin"], profile="work",
        )
        done = await _wait_status(runtime, first["requestId"], {"completed", "failed"})
        assert done["status"] == "completed", done

        # The approved name persists, so the same package upgrades directly...
        _write_plugin(market / "plugins" / "scripted", version="2.0.0")
        second = await runtime.start_update_operation("scripted", approval_profile="work")
        upgraded = await _wait_status(runtime, second["requestId"], {"completed", "failed"})
        assert upgraded["status"] == "completed", upgraded
        assert upgraded.get("approvalRequired", []) == [], upgraded

        # ...but a renamed package is a new build decision for this profile.
        _write_plugin(market / "plugins" / "scripted", version="3.0.0",
                      package_name="scripted-plugin-next")
        third = await runtime.start_update_operation("scripted", approval_profile="work")
        waiting = await _wait_status(runtime, third["requestId"], {"awaiting_approval"})
        assert waiting["pendingBuilds"] == ["scripted-plugin-next"], waiting
        pending = runtime.pending_builds("work")
        assert pending["pendingBuilds"] == ["scripted-plugin-next"], pending
        assert pending["approvedBuilds"] == ["scripted-plugin"], pending
        assert runtime.pending_builds("other")["pendingBuilds"] == [], "profiles stay isolated"

        runtime.approve_builds_for_operation(
            third["requestId"], ["scripted-plugin-next"], profile="work",
        )
        finished = await _wait_status(runtime, third["requestId"], {"completed", "failed"})
        assert finished["status"] == "completed", finished
        await runtime.close_install_operations()

    asyncio.run(scenario())

def test_model_scope_annotation_never_writes_the_policy(tmp_path: Path) -> None:
    """approvedBuilds from the model is a scope label, never a decision."""
    market = _marketplace(tmp_path)
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        started = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        blocked = await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        assert blocked["pendingBuilds"] == ["scripted-plugin"], blocked
        policy_before = runtime.build_approval_policy("work").path.read_text(encoding="utf-8")

        annotated = runtime.request_build_scope(
            started["requestId"], ["scripted-plugin"], profile="work",
        )
        assert annotated["requestedBuilds"] == ["scripted-plugin"], annotated
        assert annotated["status"] == "awaiting_approval", annotated
        policy_after = runtime.build_approval_policy("work").path.read_text(encoding="utf-8")
        assert policy_after == policy_before, policy_after
        assert runtime.build_approval_policy("work").is_approved("scripted-plugin") is False
        assert runtime._build_approved("work", "scripted-plugin") is False
        assert runtime.pending_builds("work")["approvedBuilds"] == []

        status = await runtime.wait_install_operation(started["requestId"], wait_seconds=0)
        assert status["status"] == "awaiting_approval", status

        # Only the user's bound decision may write the policy and settle it.
        runtime.approve_builds_for_operation(
            started["requestId"], ["scripted-plugin"], profile="work",
        )
        completed = await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        assert completed["status"] == "completed", completed
        assert runtime.build_approval_policy("work").is_approved("scripted-plugin") is True
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_bound_build_approval_rejects_wrong_profile_or_name(tmp_path: Path) -> None:
    from atlas.plugins.build_approval import StaleBuildApprovalError

    market = _marketplace(tmp_path)
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        started = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})
        policy_before = runtime.build_approval_policy("work").path.read_text(encoding="utf-8")

        for profile, names in (("other", ["scripted-plugin"]), ("work", ["not-pending"])):
            with pytest.raises(StaleBuildApprovalError):
                runtime.approve_builds_for_operation(
                    started["requestId"], names, profile=profile,
                )
        assert runtime.build_approval_policy("work").path.read_text(encoding="utf-8") == policy_before
        assert runtime.build_approval_policy("work").approved == []

        runtime.approve_builds_for_operation(
            started["requestId"], ["scripted-plugin"], profile="work",
        )
        await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_never_policy_cannot_auto_allow_plugin_build_scripts(tmp_path: Path) -> None:
    """A run mode that skips ordinary prompts still cannot skip this decision."""
    from atlas.safety.approval_service import ApprovalService

    market = _marketplace(tmp_path)
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        # "never" is the skip-mode preset: ordinary asks settle as rejected
        # without a card. A build script must fail closed the same way.
        runtime.set_approval_service(ApprovalService(default_policy="never"))
        started = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        result = await _wait_status(runtime, started["requestId"], {"failed", "cancelled"})
        assert result["status"] == "failed", result
        assert result.get("error") == "build_approval_denied", result
        assert runtime.build_approval_policy("work").approved == []
        assert runtime.build_approval_policy("work").is_approved("scripted-plugin") is False
        assert runtime._state.get("script_approvals", {}) == {}
        assert not (tmp_path / "installed" / "scripted").exists()
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_script_grant_is_profile_scoped_and_expires(tmp_path: Path) -> None:
    market = _marketplace(tmp_path)
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")

    async def scenario() -> None:
        runtime._run_package_manager = _runner()
        runtime.add_marketplace(market, name="fixture-market")
        started = await runtime.start_install_operation(
            "marketplace:fixture-market/scripted", source_type="marketplace",
            marketplace="fixture-market", plugin_name="scripted", approval_profile="work",
        )
        await _wait_status(runtime, started["requestId"], {"awaiting_approval"})

        with pytest.raises(ValueError):
            runtime.grant_script_approval(
                "scripted-plugin", expires_at="2099-01-01T00:00:00Z",
                request_id=started["requestId"], profile="other",
            )
        assert runtime._state.get("script_approvals", {}) == {}

        granted = runtime.grant_script_approval(
            "scripted-plugin", expires_at="2099-01-01T00:00:00Z",
            request_id=started["requestId"], profile="work",
        )
        assert granted["profile"] == "work"
        assert runtime.script_approval_status("scripted-plugin", profile="work") == "approved"
        assert runtime.script_approval_status("scripted-plugin", profile="other") == "not_approved"
        assert runtime.script_approval_status(
            "scripted-plugin", profile="work", now="2100-01-01T00:00:00Z",
        ) == "expired"
        assert runtime._build_approved("work", "scripted-plugin") is True
        assert runtime._build_approved("other", "scripted-plugin") is False
        await _wait_status(runtime, started["requestId"], {"completed", "failed"})
        await runtime.close_install_operations()

    asyncio.run(scenario())


def test_remove_marketplace_keeps_other_sources(tmp_path: Path) -> None:
    first = _marketplace(tmp_path)
    second = tmp_path / "market-two"
    second.mkdir(parents=True)
    (second / "marketplace.json").write_text(json.dumps({
        "name": "second-market", "plugins": [],
    }), encoding="utf-8")
    runtime = PluginRuntime([tmp_path / "installed"], tmp_path / "state.json")
    runtime.add_marketplace(first, name="first-market")
    runtime.add_marketplace(second, name="second-market")

    result = runtime.remove_marketplace("first-market")
    assert result == {"name": "first-market", "removed": True, "uninstalled": []}
    assert [item["name"] for item in runtime.list_marketplaces()] == ["second-market"]

    with pytest.raises(KeyError):
        runtime.remove_marketplace("missing")
