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
        runtime.approve_builds(["scripted-plugin"], profile="work")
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
        runtime.approve_builds(["scripted-plugin"], profile="work")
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

        runtime.approve_builds(["scripted-plugin-next"], profile="work")
        finished = await _wait_status(runtime, third["requestId"], {"completed", "failed"})
        assert finished["status"] == "completed", finished
        await runtime.close_install_operations()

    asyncio.run(scenario())