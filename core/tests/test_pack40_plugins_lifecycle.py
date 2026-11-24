"""PACK-40: reversible plugin contributions, inventory and fail-closed trust.

The plugin runtime used to have three holes this suite pins shut:

* a plugin generation registered skills/commands/hooks/MCP rows without a
  per-row disposer, so disable and hot reload could leave the old generation
  running (duplicate capabilities, doubled hooks, orphan MCP children);
* an installed plugin's hooks executed commands and its ``.mcp.json`` servers
  were started with no recorded decision — merely being enabled was enough;
* ``/api/plugins/reload`` and the per-plugin route both ran a full reload, so
  a single reload disposed the generation it had just created.

Every test here drives the real runtime (and the real FastAPI routes for the
smoke flow); the only stubs are the side-effect transports Atlas does not own
(a recording capability registry, hook bus and MCP client).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.agent.capabilities import AgentCapabilityRegistry
from atlas.agent.enrichment import HookBus
from atlas.api import plugins_router
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.plugins import market_index, trust
from atlas.plugins.runtime import PluginRuntime

pytestmark = pytest.mark.unit

PYTHON = sys.executable


# ---------------------------------------------------------------------------
# Fixtures and doubles
# ---------------------------------------------------------------------------


class _FakeMCP:
    """Records connections; never starts a process."""

    def __init__(self) -> None:
        self.connected: list[str] = []
        self.disconnected: list[str] = []

    def get_server_names(self) -> list[str]:
        return list(self.connected)

    async def _connect_server(self, config: Any) -> None:
        self.connected.append(config.name)

    async def disconnect_server(self, name: str) -> None:
        self.disconnected.append(name)
        if name in self.connected:
            self.connected.remove(name)


class _OrderedCapabilities(AgentCapabilityRegistry):
    """Capability registry that records registration and release order."""

    def __init__(self, sink: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self.events = sink if sink is not None else []

    def register(self, name: str, **kwargs: Any) -> None:
        self.events.append(("register", name))
        super().register(name, **kwargs)

    def unregister(self, name: str) -> bool:
        self.events.append(("unregister", name))
        return super().unregister(name)

    def unregister_source(self, source: str) -> int:
        self.events.append(("unregister_source", source))
        return super().unregister_source(source)


class _OrderedHookBus(HookBus):
    def __init__(self, sink: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self.events = sink if sink is not None else []

    def register(self, point: str, handler: Any, *, mode: str = "serial") -> None:
        self.events.append(("hook_register", point))
        super().register(point, handler, mode=mode)

    def unregister(self, point: str, handler: Any) -> bool:
        self.events.append(("hook_unregister", point))
        return super().unregister(point, handler)


class _OrderedMCP(_FakeMCP):
    def __init__(self, sink: list[tuple[str, str]] | None = None) -> None:
        super().__init__()
        self.events = sink if sink is not None else []

    async def _connect_server(self, config: Any) -> None:
        self.events.append(("mcp_connect", config.name))
        await super()._connect_server(config)

    async def disconnect_server(self, name: str) -> None:
        self.events.append(("mcp_disconnect", name))
        await super().disconnect_server(name)


def _write_plugin(
    root: Path,
    *,
    name: str = "demo",
    version: str = "1.0.0",
    hooks_command: str = "python -c pass",
    include_hooks: bool = True,
    include_mcp: bool = True,
    skills: dict[str, str] | None = None,
    package: dict[str, Any] | None = None,
) -> Path:
    """A plugin with one contribution of every shape the loader understands."""
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "name": name,
        "version": version,
        "description": "pack40 lifecycle fixture",
        "tools": {"fixture-tool": {"description": "declared only, never executed"}},
        "outputStyles": {"plain": {"description": "declared only"}},
        "permissions": {"network": False},
    }
    if include_hooks:
        manifest["hooks"] = "./hooks/hooks.json"
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(manifest), encoding="utf-8",
    )
    for skill_name, body in (skills or {"greet": "---\nname: greet\n---\nSay hello."}).items():
        skill = root / "skills" / skill_name
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(body, encoding="utf-8")
    (root / "commands").mkdir(exist_ok=True)
    (root / "commands" / "standup.md").write_text(
        "---\ndescription: daily\n---\nSummarize yesterday.", encoding="utf-8",
    )
    (root / "agents").mkdir(exist_ok=True)
    (root / "agents" / "reviewer.md").write_text(
        "---\nname: reviewer\n---\nReview the diff.", encoding="utf-8",
    )
    if include_hooks:
        (root / "hooks").mkdir(exist_ok=True)
        (root / "hooks" / "hooks.json").write_text(json.dumps({
            "hooks": [{
                "point": "before_tool",
                "matcher": "run_checks",
                "command": [PYTHON, "-c", hooks_command],
            }],
        }), encoding="utf-8")
    if include_mcp:
        (root / ".mcp.json").write_text(json.dumps({
            "mcpServers": {
                "demo-mcp": {
                    "command": PYTHON,
                    "args": ["-c", "print('mcp')"],
                    "cwd": ".",
                },
            },
        }), encoding="utf-8")
    if package is not None:
        (root / "package.json").write_text(json.dumps(package), encoding="utf-8")
    return root


def _runtime(tmp_path: Path) -> tuple[PluginRuntime, Path, Path]:
    """``[bundled, installed]``: installed copies need an explicit trust grant."""
    bundled = tmp_path / "bundled-plugins"
    installed = tmp_path / "installed-plugins"
    bundled.mkdir()
    installed.mkdir()
    runtime = PluginRuntime([bundled, installed], tmp_path / "state.json")
    return runtime, bundled, installed


def _plugin_names(registry: AgentCapabilityRegistry) -> set[str]:
    return {item["name"] for item in registry.discover()}


def _inventory_entry(runtime: PluginRuntime, name: str) -> dict[str, Any]:
    return next(
        item for item in runtime.inventory()["entries"] if item["name"] == name
    )


# ---------------------------------------------------------------------------
# 1. Fail-closed executable contributions for installed plugins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_installed_plugin_skips_untrusted_hooks_and_mcp_by_default(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    _write_plugin(installed / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()

    report = await runtime.load_all(
        hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )

    assert report["loaded"] == ["demo"]
    # Text contributions load; executable ones are refused without a decision.
    assert "plugin.demo.skill.greet" in _plugin_names(capabilities)
    assert "plugin.demo.command.standup" in _plugin_names(capabilities)
    assert mcp.connected == []
    assert mcp.disconnected == []
    assert hook_bus._hooks["before_tool"] == []
    loaded = runtime._loaded["demo"]
    assert loaded["hooks"] == 0 and loaded["hooks_skipped"] == 1
    assert loaded["mcp"] == [] and loaded["mcp_skipped"] == 1
    codes = {item["code"] for item in loaded["diagnostics"]}
    assert codes == {"hooks_untrusted_skipped", "mcp_untrusted_skipped"}
    assert report["trust_skipped"] == [{
        "name": "demo", "hooks": 1, "mcp": 1,
        "diagnostics": loaded["diagnostics"],
    }]

    entry = _inventory_entry(runtime, "demo")
    assert entry["fiberPhase"] == "active"
    assert entry["enabled"] is True and entry["loaded"] is True
    assert entry["trust"]["hooks"] is False
    assert entry["trust"]["mcp"] is False
    assert entry["trust"]["state"] == "untrusted"
    assert entry["contributions"]["loaded"] == {
        "skill": 1, "command": 1, "hook": 0, "mcp": 0,
    }
    assert entry["contributions"]["declared"]["hooks"] == 1
    assert entry["contributions"]["declared"]["mcp"] == 1
    assert entry["contributions"]["declared"]["agents"] == 1
    assert entry["contributions"]["declared"]["tools"] == 1
    assert entry["contributions"]["declared"]["routes"] == 0
    assert entry["contributions"]["declared"]["panels"] == 0


@pytest.mark.asyncio
async def test_bundled_plugin_keeps_application_trust(tmp_path: Path) -> None:
    """The shipped ``plugins/`` tree is part of the distribution's trust."""
    runtime, bundled, _installed = _runtime(tmp_path)
    _write_plugin(bundled / "demo")
    hook_bus = HookBus()
    mcp = _FakeMCP()

    report = await runtime.load_all(hook_bus=hook_bus, mcp_client=mcp)

    assert report["loaded"] == ["demo"]
    assert report["trust_skipped"] == []
    assert mcp.connected == ["demo-mcp"]
    assert len(hook_bus._hooks["before_tool"]) == 1
    status = runtime.trust_status("demo")
    assert status["hooks"] is True and status["mcp"] is True
    assert status["hooksSource"] == "bundled"
    assert status["bundled"] is True


# ---------------------------------------------------------------------------
# 2. Explicit, fingerprint-pinned authorization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fingerprint_pinned_grant_enables_hooks_and_mcp(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    _write_plugin(installed / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()
    await runtime.load_all(hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities)

    status = runtime.trust_status("demo")
    assert status["state"] == "untrusted"

    with pytest.raises(ValueError, match="stale trust fingerprint"):
        runtime.grant_plugin_trust("demo", fingerprint="0" * 64, hooks=True, mcp=True)
    with pytest.raises(ValueError, match="authorize hooks or mcp"):
        runtime.grant_plugin_trust(
            "demo", fingerprint=status["fingerprint"], hooks=False, mcp=False,
        )

    granted = runtime.grant_plugin_trust(
        "demo", fingerprint=status["fingerprint"], hooks=True, mcp=True,
    )
    assert granted["hooks"] is True and granted["mcp"] is True
    assert granted["hooksSource"] == "explicit"

    applied = await runtime.apply_trust_state("demo")
    assert applied["ok"] is True
    assert mcp.connected == ["demo-mcp"]
    assert len(hook_bus._hooks["before_tool"]) == 1
    assert _inventory_entry(runtime, "demo")["trust"]["state"] == "trusted"

    # The granted handler is the real one: matcher enforced, command launched.
    calls: list[Any] = []

    def fake_run(argv: Any, **kwargs: Any) -> Any:
        calls.append((argv, kwargs.get("cwd")))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    import atlas.plugins.runtime as runtime_module

    original = runtime_module.subprocess.run
    runtime_module.subprocess.run = fake_run
    try:
        handler = hook_bus._hooks["before_tool"][0]
        await handler(tool_name="other")
        assert calls == []
        await handler(tool_name="run_checks")
    finally:
        runtime_module.subprocess.run = original
    assert len(calls) == 1
    assert calls[0][0][0] == PYTHON


@pytest.mark.asyncio
async def test_trust_is_version_pinned_and_stale_after_a_surface_edit(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    root = _write_plugin(installed / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()
    await runtime.load_all(hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities)
    runtime.grant_plugin_trust(
        "demo", fingerprint=runtime.trust_status("demo")["fingerprint"],
        hooks=True, mcp=True,
    )
    await runtime.apply_trust_state("demo")
    assert mcp.connected == ["demo-mcp"]
    assert len(hook_bus._hooks["before_tool"]) == 1

    # Editing the skill text must not disturb the approval...
    (root / "skills" / "greet" / "SKILL.md").write_text(
        "---\nname: greet\n---\nSay hello twice.", encoding="utf-8",
    )
    assert runtime.trust_status("demo")["state"] == "trusted"

    # ...but changing the executable surface must.
    (root / "hooks" / "hooks.json").write_text(json.dumps({
        "hooks": [{
            "point": "before_tool",
            "matcher": "run_checks",
            "command": [PYTHON, "-c", "print('changed')"],
        }],
    }), encoding="utf-8")
    status = runtime.trust_status("demo")
    assert status["state"] == "stale"
    result = await runtime.reload(
        "demo", hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )
    assert result["ok"] is True
    assert result["hooks_cleared"] == 1
    assert result["mcp_disconnected"] == 1
    assert mcp.connected == []
    assert hook_bus._hooks["before_tool"] == []
    assert runtime._loaded["demo"]["hooks_skipped"] == 1
    assert runtime._loaded["demo"]["mcp_skipped"] == 1
    assert _inventory_entry(runtime, "demo")["trust"]["state"] == "stale"

    # A fresh grant for the new surface restores both.
    runtime.grant_plugin_trust(
        "demo", fingerprint=runtime.trust_status("demo")["fingerprint"],
        hooks=True, mcp=True,
    )
    await runtime.apply_trust_state("demo")
    assert mcp.connected == ["demo-mcp"]
    assert len(hook_bus._hooks["before_tool"]) == 1


@pytest.mark.asyncio
async def test_revocation_disposes_authorized_side_effects_immediately(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    _write_plugin(installed / "demo")
    mcp = _FakeMCP()
    hook_bus = HookBus()
    await runtime.load_all(hook_bus=hook_bus, mcp_client=mcp)
    runtime.grant_plugin_trust(
        "demo", fingerprint=runtime.trust_status("demo")["fingerprint"],
        hooks=True, mcp=True,
    )
    await runtime.apply_trust_state("demo")
    assert mcp.connected == ["demo-mcp"]

    revoked = runtime.revoke_plugin_trust("demo")
    assert revoked["hooks"] is False and revoked["mcp"] is False
    applied = await runtime.apply_trust_state("demo")
    assert applied["released"]["mcp"] == 1
    assert applied["released"]["hooks"] == 1
    assert mcp.connected == []
    assert hook_bus._hooks["before_tool"] == []


@pytest.mark.asyncio
async def test_manifest_path_escape_is_skipped_without_crashing_or_executing(
    tmp_path: Path,
) -> None:
    """A hook path outside the plugin root is refused, not silently followed."""
    runtime, bundled, _installed = _runtime(tmp_path)
    root = _write_plugin(bundled / "demo", include_hooks=False)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": "demo", "version": "1.0.0",
        "hooks": "../../escape.json",
    }), encoding="utf-8")
    escaped = tmp_path / "escape.json"
    escaped.write_text(json.dumps({"hooks": {
        "PreToolUse": [{"hooks": [{"type": "command", "command": "must-not-run"}]}],
    }}), encoding="utf-8")

    report = await runtime.load_all()
    # The declaration is dropped at discovery time: the plugin still loads, but
    # the escaped hook contributes nothing and trust introspection answers.
    assert report["loaded"] == ["demo"]
    entry = _inventory_entry(runtime, "demo")
    assert entry["fiberPhase"] == "active"
    assert entry["contributions"]["declared"]["hooks"] == 0
    status = runtime.trust_status("demo")
    assert status["hooks"] is True  # bundled text plugin; nothing executable declared


# ---------------------------------------------------------------------------
# 3. Reverse-order disposal, no duplicate generation, uninstall leaves nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generation_swap_releases_everything_in_reverse_registration_order(
    tmp_path: Path,
) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    _write_plugin(bundled / "demo")
    events: list[tuple[str, str]] = []
    capabilities = _OrderedCapabilities(events)
    hook_bus = _OrderedHookBus(events)
    mcp = _OrderedMCP(events)

    await runtime.load_all(hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities)
    assert mcp.connected == ["demo-mcp"]
    assert len(hook_bus._hooks["before_tool"]) == 1
    assert _plugin_names(capabilities) == {
        "plugin.demo.skill.greet", "plugin.demo.command.standup",
    }

    events.clear()
    result = await runtime.reload(
        "demo", hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )

    assert result["ok"] is True
    assert result["capabilities_removed"] == 2
    assert result["hooks_cleared"] == 1
    assert result["mcp_disconnected"] == 1
    assert result["released"]["released"] == {"mcp": 1, "hook": 1, "command": 1, "skill": 1}
    # Registrations happen skills → commands → hooks → mcp; disposal reverses.
    disposal = [event for event in events
                if event[0] in {"unregister", "hook_unregister", "mcp_disconnect"}]
    assert disposal == [
        ("mcp_disconnect", "demo-mcp"),
        ("hook_unregister", "before_tool"),
        ("unregister", "plugin.demo.command.standup"),
        ("unregister", "plugin.demo.skill.greet"),
    ]
    # Exactly one generation remains: no duplicated capability or hook.
    assert _plugin_names(capabilities) == {
        "plugin.demo.skill.greet", "plugin.demo.command.standup",
    }
    assert len(hook_bus._hooks["before_tool"]) == 1
    assert mcp.connected == ["demo-mcp"]


@pytest.mark.asyncio
async def test_loading_twice_does_not_stack_generations(tmp_path: Path) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    _write_plugin(bundled / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()

    first = await runtime.load_all(
        hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )
    assert first["loaded"] == ["demo"]
    second = await runtime.load_all(
        hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )

    assert second["loaded"] == ["demo"]
    assert second["errors"] == {}
    assert second["capabilities_removed"] == 2
    assert second["hooks_cleared"] == 1
    assert second["mcp_disconnected"] == 1
    assert _plugin_names(capabilities) == {
        "plugin.demo.skill.greet", "plugin.demo.command.standup",
    }
    assert len(hook_bus._hooks["before_tool"]) == 1
    assert mcp.connected == ["demo-mcp"]
    assert second["disposed"]["demo"]["released"] == {
        "mcp": 1, "hook": 1, "command": 1, "skill": 1,
    }


@pytest.mark.asyncio
async def test_uninstall_releases_generation_and_removes_trust(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    _write_plugin(installed / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()
    await runtime.load_all(
        hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
    )
    runtime.grant_plugin_trust(
        "demo", fingerprint=runtime.trust_status("demo")["fingerprint"],
        hooks=True, mcp=True,
    )
    await runtime.apply_trust_state("demo")
    assert mcp.connected == ["demo-mcp"]

    removed = await runtime.uninstall_plugin("demo")

    assert removed is True
    assert _plugin_names(capabilities) == set()
    assert hook_bus._hooks["before_tool"] == []
    assert mcp.connected == []
    assert not (installed / "demo").exists()
    assert "demo" not in runtime._state.get(trust.TRUST_RECORD_KEY, {})
    assert runtime.discover() == []
    assert runtime.inventory()["entries"] == []
    release = runtime._release_reports["demo"]
    assert release["released"]["mcp"] == 1
    assert release["released"]["hook"] == 1
    assert release["released"]["skill"] + release["released"]["command"] == 2


# ---------------------------------------------------------------------------
# 4. Reload rollback: previous generation restored from memory
# ---------------------------------------------------------------------------


class _BrokenSkillRegistry(AgentCapabilityRegistry):
    """Refuses one capability name, simulating an application-time failure."""

    def register(self, name: str, **kwargs: Any) -> None:
        if name.endswith(".broken"):
            raise RuntimeError("capability registration failed")
        super().register(name, **kwargs)


@pytest.mark.asyncio
async def test_failed_reload_restores_previous_generation_from_memory(tmp_path: Path) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    root = _write_plugin(bundled / "demo", skills={"one": "---\nname: one\n---\nversion one"})
    capabilities = _BrokenSkillRegistry()
    hook_bus = HookBus()
    await runtime.load_all(hook_bus=hook_bus, capabilities=capabilities)
    assert (await capabilities.invoke("plugin.demo.skill.one")) == {"content": "---\nname: one\n---\nversion one"}

    # The edit removes the working skill and ships a name the registry refuses.
    import shutil

    shutil.rmtree(root / "skills" / "one")
    broken = root / "skills" / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\nnew", encoding="utf-8")

    result = await runtime.reload("demo", capabilities=capabilities, hook_bus=hook_bus)

    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert result["rollback_source"] == "previous-generation"
    # Old contribution is back even though the disk no longer contains it.
    assert (await capabilities.invoke("plugin.demo.skill.one"))["content"].endswith("version one")
    assert "plugin.demo.skill.broken" not in _plugin_names(capabilities)
    assert runtime._loaded["demo"]["version"] == "1.0.0"
    assert _inventory_entry(runtime, "demo")["fiberPhase"] == "active"


@pytest.mark.asyncio
async def test_broken_manifest_never_disposes_the_live_generation(tmp_path: Path) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    root = _write_plugin(bundled / "demo")
    capabilities = AgentCapabilityRegistry()
    await runtime.load_all(capabilities=capabilities)
    before = set(_plugin_names(capabilities))

    (root / ".claude-plugin" / "plugin.json").write_text("{not json", encoding="utf-8")
    result = await runtime.reload("demo", capabilities=capabilities)

    assert result["ok"] is False
    assert "清单无法解析" in result["error"]
    assert _plugin_names(capabilities) == before
    assert runtime._loaded["demo"]["version"] == "1.0.0"


# ---------------------------------------------------------------------------
# 5. Inventory contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inventory_entry_id_is_stable_across_reloads_and_versions(tmp_path: Path) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    root = _write_plugin(bundled / "demo")
    await runtime.load_all()
    first = _inventory_entry(runtime, "demo")
    assert first["entryId"] == "plugin:demo"
    assert first["moduleName"] == str(root)
    assert first["fiberPhase"] == "active"
    assert first["meta"]["title"] == "demo"

    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({
        "name": "demo", "version": "2.0.0", "description": "pack40 lifecycle fixture",
        "permissions": {"network": False},
    }), encoding="utf-8")
    result = await runtime.reload("demo")
    assert result["ok"] is True
    assert result["previous_version"] == "1.0.0"
    assert result["version"] == "2.0.0"
    second = _inventory_entry(runtime, "demo")
    assert second["entryId"] == first["entryId"]
    assert second["version"] == "2.0.0"
    assert second["fiberPhase"] == "active"


@pytest.mark.asyncio
async def test_disabled_plugin_reports_no_phase_and_no_rows(tmp_path: Path) -> None:
    runtime, bundled, _installed = _runtime(tmp_path)
    _write_plugin(bundled / "demo")
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    await runtime.load_all(hook_bus=hook_bus, capabilities=capabilities)

    await runtime.set_enabled("demo", False)
    report = await runtime.load_all(hook_bus=hook_bus, capabilities=capabilities)

    assert report["skipped"] == [{"name": "demo", "reason": "disabled"}]
    entry = _inventory_entry(runtime, "demo")
    assert entry["enabled"] is False
    assert entry["loaded"] is False
    assert entry["fiberPhase"] is None
    assert entry["contributions"]["loaded"] == {}
    assert _plugin_names(capabilities) == set()
    assert hook_bus._hooks["before_tool"] == []

    # Neither could a reload nor a trust apply work as a side door around the
    # disable switch.
    disabled_reload = await runtime.reload("demo", hook_bus=hook_bus, capabilities=capabilities)
    assert disabled_reload["ok"] is False
    assert disabled_reload.get("disabled") is True
    disabled_apply = await runtime.apply_trust_state("demo")
    assert disabled_apply.get("disabled") is True
    assert disabled_apply["loaded"] is None
    assert _plugin_names(capabilities) == set()


# ---------------------------------------------------------------------------
# 6. Upgrade rollback restores the old version *and* its contributions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_upgrade_restores_previous_files_and_contributions(tmp_path: Path) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    source = _write_plugin(
        tmp_path / "source" / "demo", version="1.0.0",
        package={"name": "demo-plugin", "version": "1.0.0"},
    )
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    runtime.install_local(source)
    await runtime.load_all(capabilities=capabilities, hook_bus=hook_bus)
    assert "plugin.demo.skill.greet" in _plugin_names(capabilities)

    # Version 2 exists on disk, but the post-install refresh fails hard.
    _write_plugin(
        source, version="2.0.0",
        package={"name": "demo-plugin", "version": "2.0.0"},
    )

    async def failing_refresh() -> dict[str, Any]:
        await runtime._forget_plugin(
            "demo", capabilities=capabilities, hook_bus=hook_bus,
        )
        runtime._loaded.pop("demo", None)
        raise RuntimeError("refresh failed")

    operation = await runtime.start_update_operation(
        "demo", on_complete=failing_refresh, approval_profile="default",
    )
    snapshot = await runtime.wait_install_operation(
        operation["requestId"], wait_seconds=10,
    )

    assert snapshot["status"] == "failed", snapshot
    assert snapshot["previousVersion"] == "1.0.0"
    target = installed / "demo"
    assert json.loads((target / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"
    assert snapshot.get("rollbackContributions") == "restored"
    assert "plugin.demo.skill.greet" in _plugin_names(capabilities)
    assert runtime._loaded["demo"]["version"] == "1.0.0"
    await runtime.close_install_operations()


# ---------------------------------------------------------------------------
# 7. Build approval and model arguments never cross-grant
# ---------------------------------------------------------------------------


def test_script_approval_still_requires_the_waiting_operation(tmp_path: Path) -> None:
    runtime, _bundled, _installed = _runtime(tmp_path)

    with pytest.raises(ValueError, match="stale or not requested"):
        runtime.grant_script_approval(
            "demo-plugin", expires_at="2099-01-01T00:00:00+00:00", request_id="ghost",
        )
    assert runtime._state["script_approvals"] == {}

    runtime._install_operations["req-1"] = {
        "profile": "work", "status": "awaiting_approval",
        "approvalRequired": ["demo-plugin"], "pendingBuilds": ["demo-plugin"],
    }
    with pytest.raises(ValueError, match="different profile"):
        runtime.grant_script_approval(
            "demo-plugin", expires_at="2099-01-01T00:00:00+00:00",
            request_id="req-1", profile="other",
        )
    with pytest.raises(ValueError, match="stale or not requested"):
        runtime.grant_script_approval(
            "@scope/unrequested", expires_at="2099-01-01T00:00:00+00:00",
            request_id="req-1", profile="work",
        )
    assert runtime._state["script_approvals"] == {}

    granted = runtime.grant_script_approval(
        "demo-plugin", expires_at="2099-01-01T00:00:00+00:00",
        request_id="req-1", profile="work",
    )
    assert granted["profile"] == "work"
    assert runtime.script_approval_status("demo-plugin", profile="work") == "approved"
    assert runtime.script_approval_status("demo-plugin", profile="default") == "not_approved"


class _ScopeOnlyRuntime:
    """Fake runtime: the model may *name* a scope, never persist a decision."""

    def __init__(self) -> None:
        self.scopes: list[tuple[str, list[str]]] = []
        self.calls: list[str] = []

    def discover(self) -> list[dict[str, Any]]:
        return [{"name": "demo", "description": "demo", "version": "1.0.0"}]

    def list_marketplaces(self) -> list[dict[str, Any]]:
        return []

    def request_build_scope(self, request_id: str, names: list[str], *, profile: str | None = None) -> dict[str, Any]:
        self.scopes.append((request_id, list(names)))
        return {"status": "awaiting_approval", "pendingBuilds": list(names)}

    def pending_builds(self, profile: str | None = None) -> dict[str, Any]:
        return {"pendingBuilds": ["demo-plugin"], "approvedBuilds": []}

    async def start_install_operation(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("start_install_operation")
        return {"requestId": "req-1", "status": "awaiting_approval"}

    async def wait_install_operation(self, request_id: str, *, wait_seconds: float = 0) -> dict[str, Any]:
        return {"requestId": request_id, "status": "awaiting_approval", "pendingBuilds": ["demo-plugin"]}

    def approve_builds(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover - must not be called
        raise AssertionError("model arguments must never approve a build")

    def approve_builds_for_operation(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
        raise AssertionError("model arguments must never approve a build")


@pytest.mark.asyncio
async def test_model_approved_builds_are_a_scope_only(tmp_path: Path) -> None:
    from atlas.tools.plugin_marketplace import execute_plugin_manager_tool

    runtime = _ScopeOnlyRuntime()
    agent = SimpleNamespace(_plugin_runtime=runtime)

    result = await execute_plugin_manager_tool(
        "request_plugin_install",
        {
            "marketplace": "official", "plugin_name": "demo",
            "approvedBuilds": ["demo-plugin"], "requestId": "req-1",
        },
        agent=agent,
        permission_mode="danger-full-access",
    )

    assert result.get("is_error") is not True
    assert runtime.scopes == [("req-1", ["demo-plugin"])]

    # Without a request id there is nothing to scope, so the model gets the
    # stale-approval diagnostic instead of a written decision.
    runtime.scopes.clear()
    stale = await execute_plugin_manager_tool(
        "request_plugin_install",
        {"marketplace": "official", "plugin_name": "demo",
         "approvedBuilds": ["demo-plugin"]},
        agent=agent,
        permission_mode="danger-full-access",
    )
    assert stale["is_error"] is True
    assert stale["data"]["code"] == "stale-approval"
    assert runtime.scopes == []


# ---------------------------------------------------------------------------
# 8. Market index: format-1 validation, trust and pinned targets
# ---------------------------------------------------------------------------


def _format_one_index() -> dict[str, Any]:
    return {
        "format": 1,
        "title": "Fixture Market",
        "metadata": {
            "categories": {"tools": {"title": "Tools"}},
            "labels": {"beta": {"title": {"en": "Beta"}}},
            "sortKeys": {"stars": {"title": "Stars", "order": "desc"}},
        },
        "plugins": [{
            "name": "indexed-plugin",
            "title": {"en": "Indexed"},
            "description": {"en": "From the format-1 index"},
            "metadata": {"category": "tools", "labels": ["beta"], "keywords": ["fixture"],
                          "sortKeys": {"stars": 10}},
            "versions": [
                {"version": "1.0.0", "publishTimestamp": 1_700_000_000,
                 "source": {"type": "npm", "registry": "https://registry.example/"},
                 "engines": {"dsh": "^1.0.0"}},
                {"version": "2.0.0", "publishTimestamp": 1_700_100_000,
                 "source": {"type": "git", "url": "https://example.com/org/repo",
                            "commit": "a" * 40, "path": "packages/plugin"},
                 "engines": {}},
            ],
        }],
    }


def test_format_one_index_is_validated_sorted_and_pinned(tmp_path: Path) -> None:
    index = market_index.parse_market_index(_format_one_index(), "https://example.com/index.json")
    plugin = index["plugins"][0]
    assert [item["version"] for item in plugin["versions"]] == ["2.0.0", "1.0.0"]
    row = market_index.marketplace_rows(
        {"dshIndex": index, "claude": None}, "fixture", trusted=True,
    )[0]
    assert row["version"] == "2.0.0"
    assert row["versions"] == ["2.0.0", "1.0.0"]
    assert row["installTarget"]["spec"] == f"git+https://example.com/org/repo.git#{'a' * 40}&path:/packages/plugin"
    assert row["trusted"] is True
    assert row["installable"] is False  # pinned DSH source uses the governed route

    broken = _format_one_index()
    broken["plugins"][0]["versions"][1]["version"] = "1.0.0"
    with pytest.raises(market_index.MarketIndexError) as error:
        market_index.parse_market_index(broken, "https://example.com/index.json")
    assert error.value.path == "$.plugins[0].versions[1].version"
    assert "duplicates" in error.value.reason


def test_marketplace_add_validates_and_refuses_a_broken_index(tmp_path: Path) -> None:
    runtime, _bundled, _installed = _runtime(tmp_path)
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": "fixture-market", "plugins": [],
    }), encoding="utf-8")
    (market / "index.json").write_text(json.dumps(_format_one_index()), encoding="utf-8")

    added = runtime.add_marketplace(market)
    assert added["indexFormat"] == "claude-marketplace+dsh-market-index-1"
    assert added["trusted"] is True
    status = runtime.market_index_status("fixture-market")
    assert status["valid"] is True
    assert status["trusted"] is True
    assert status["plugins"] == 1

    broken = _format_one_index()
    broken["format"] = 2
    broken_market = tmp_path / "broken-market"
    (broken_market / ".claude-plugin").mkdir(parents=True)
    (broken_market / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": "broken", "plugins": []}), encoding="utf-8",
    )
    (broken_market / "index.json").write_text(json.dumps(broken), encoding="utf-8")
    with pytest.raises(ValueError, match="market index .* is invalid"):
        runtime.add_marketplace(broken_market)

    # A revoked/never-trusted record cannot install anything.
    runtime._state["marketplaces"]["fixture-market"]["trust"] = "revoked"
    runtime._save_state()
    rows = runtime.list_marketplace_plugins("fixture-market")
    assert rows[0]["trusted"] is False
    with pytest.raises(ValueError, match="not trusted"):
        runtime.install_marketplace_plugin("fixture-market", "indexed-plugin")


# ---------------------------------------------------------------------------
# 9. Real HTTP smoke: install → refusal → user approval/trust → upgrade → uninstall
# ---------------------------------------------------------------------------


def _smoke_app(runtime: PluginRuntime, capabilities: AgentCapabilityRegistry,
               hook_bus: HookBus, mcp: _FakeMCP) -> tuple[FastAPI, Any]:
    class _Server:
        def __init__(self) -> None:
            self.reloads = 0
            self.refreshes = 0

        async def _reload_extensions(self) -> dict[str, Any]:
            self.reloads += 1
            return await runtime.load_all(
                hook_bus=hook_bus, mcp_client=mcp, capabilities=capabilities,
            )

        def _refresh_extension_sources(self) -> None:
            self.refreshes += 1

    server = _Server()
    services = AppServices(plugin_runtime=runtime)
    app = FastAPI()
    app.state.services = services
    app.state.server = server
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_router.router)
    from atlas.api.hook_trust_router import router as hook_trust_router

    app.include_router(hook_trust_router)
    return app, server


def test_http_smoke_install_gate_trust_upgrade_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _bundled, installed = _runtime(tmp_path)
    capabilities = AgentCapabilityRegistry()
    hook_bus = HookBus()
    mcp = _FakeMCP()
    app, server = _smoke_app(runtime, capabilities, hook_bus, mcp)
    monkeypatch.setattr(plugins_router, "_server", lambda: server)
    with TestClient(app) as client:

        runner_calls: list[str] = []

        async def fake_package_manager(
            request_id: str, cwd: Path, registry: str | None, args: list[str],
        ) -> tuple[int, str]:
            runner_calls.append(str(cwd))
            package = json.loads((cwd / "package.json").read_text(encoding="utf-8"))
            (cwd / "built.txt").write_text(str(package.get("version")), encoding="utf-8")
            return 0, "postinstall executed"

        runtime._run_package_manager = fake_package_manager

        source = _write_plugin(
            tmp_path / "sample-source" / "demo",
            package={
                "name": "demo-plugin", "version": "1.0.0",
                "scripts": {"postinstall": f"{PYTHON} -c \"open('built.txt','w').write('built')\""},
            },
        )

        # -- install: the build script must wait for a real user decision ----------
        started = client.post("/api/plugins/install", json={
            "source": str(source), "sourceType": "local", "approvalProfile": "smoke",
        })
        assert started.status_code == 200, started.text
        request_id = started.json()["requestId"]
        pending = client.get(f"/api/plugins/install/{request_id}?wait_ms=5000").json()
        assert pending["status"] == "awaiting_approval"
        assert pending["pendingBuilds"] == ["demo-plugin"]
        assert runner_calls == [], "a build script ran without a user decision"
        assert not (installed / "demo" / "built.txt").exists()
        approvals = client.get("/api/plugins/build-approvals", params={"profile": "smoke"}).json()
        assert approvals["pendingBuilds"] == ["demo-plugin"]

        # A stale/other-profile approval is refused before any policy write.
        stale = client.post("/api/plugins/build-approvals/approve", json={
            "requestId": request_id, "builds": ["demo-plugin"], "profile": "other",
        })
        assert stale.status_code == 409
        user_approved = client.post("/api/plugins/build-approvals/approve", json={
            "requestId": request_id, "builds": ["demo-plugin"], "profile": "smoke",
        })
        assert user_approved.status_code == 200, user_approved.text
        completed = client.get(f"/api/plugins/install/{request_id}?wait_ms=20000").json()
        assert completed["status"] == "completed", completed
        assert len(runner_calls) == 1, "the approved build should run exactly once"
        assert (installed / "demo" / "built.txt").read_text(encoding="utf-8") == "1.0.0"

        # -- loaded, but executable contributions are still denied -----------------
        inventory = client.get("/api/plugins/inventory").json()
        assert inventory["managementAvailable"] is True
        entry = next(item for item in inventory["entries"] if item["name"] == "demo")
        assert entry["fiberPhase"] == "active"
        assert entry["trust"]["hooks"] is False and entry["trust"]["mcp"] is False
        assert entry["contributions"]["loaded"]["hook"] == 0
        assert mcp.connected == [] and hook_bus._hooks["before_tool"] == []
        assert server.reloads >= 1

        # -- explicit user trust makes the contributions visible -------------------
        status = client.get("/api/plugins/demo/trust").json()
        assert status["state"] == "untrusted"
        wrong = client.put("/api/plugins/demo/trust", json={
            "trusted": True, "fingerprint": "0" * 64, "hooks": True, "mcp": True,
        })
        assert wrong.status_code == 409
        granted = client.put("/api/plugins/demo/trust", json={
            "trusted": True, "fingerprint": status["fingerprint"], "hooks": True, "mcp": True,
        })
        assert granted.status_code == 200, granted.text
        assert granted.json()["applied"]["ok"] is True
        assert mcp.connected == ["demo-mcp"]
        assert len(hook_bus._hooks["before_tool"]) == 1
        trusted_entry = next(
            item for item in client.get("/api/plugins/inventory").json()["entries"]
            if item["name"] == "demo"
        )
        assert trusted_entry["contributions"]["loaded"] == {
            "skill": 1, "command": 1, "hook": 1, "mcp": 1,
        }

        # -- upgrade: old generation released, new version pinned trust is stale ---
        _write_plugin(
            source, version="1.1.0",
            package={
                "name": "demo-plugin", "version": "1.1.0",
                "scripts": {"postinstall": f"{PYTHON} -c \"pass\""},
            },
        )
        updated = client.post("/api/plugins/demo/update", json={"approvalProfile": "smoke"})
        assert updated.status_code == 200, updated.text
        update_body = updated.json()
        assert update_body["status"] == "completed", update_body
        assert update_body["previousVersion"] == "1.0.0"
        assert json.loads(
            (installed / "demo" / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )["version"] == "1.1.0"
        assert mcp.disconnected, "the previous generation's MCP server must be released"
        assert mcp.connected == [], "an upgrade must not keep trust for a new surface"
        assert hook_bus._hooks["before_tool"] == []
        stale_entry = next(
            item for item in client.get("/api/plugins/inventory").json()["entries"]
            if item["name"] == "demo"
        )
        assert stale_entry["trust"]["state"] == "stale"

        # Re-approving the new surface restores it with exactly one generation.
        new_status = client.get("/api/plugins/demo/trust").json()
        re_granted = client.put("/api/plugins/demo/trust", json={
            "trusted": True, "fingerprint": new_status["fingerprint"],
            "hooks": True, "mcp": True,
        })
        assert re_granted.status_code == 200, re_granted.text
        assert mcp.connected == ["demo-mcp"]
        assert len(hook_bus._hooks["before_tool"]) == 1

        # -- per-plugin reload: reverse release, then one fresh generation --------
        before_plugin_reload = server.reloads
        reloaded = client.post("/api/plugins/demo/reload")
        assert reloaded.status_code == 200, reloaded.text
        body = reloaded.json()
        assert body["ok"] is True
        assert body["capabilities_removed"] == 2
        assert body["hooks_cleared"] == 1
        assert body["mcp_disconnected"] == 1
        assert body["version"] == "1.1.0"
        assert len(hook_bus._hooks["before_tool"]) == 1
        assert mcp.connected == ["demo-mcp"]
        # The single plugin route must not run the full reload (that would dispose
        # the generation it just created and run it twice).
        assert server.reloads == before_plugin_reload

        # -- full reload route is the authoritative all-plugin path ----------------
        before_full = server.reloads
        full = client.post("/api/plugins/reload")
        assert full.status_code == 200, full.text
        assert server.reloads == before_full + 1
        assert full.json()["report"]["loaded"] == ["demo"]
        assert full.json()["inventory"]["entries"][0]["fiberPhase"] == "active"

        # -- uninstall: every disposer runs, zero residue -------------------------
        removed = client.delete("/api/plugins/demo")
        assert removed.status_code == 200, removed.text
        assert removed.json()["removed"] is True
        assert removed.json()["released"]["released"]["mcp"] == 1
        assert removed.json()["released"]["released"]["hook"] == 1
        assert _plugin_names(capabilities) == set()
        assert hook_bus._hooks["before_tool"] == []
        assert mcp.connected == []
        assert not (installed / "demo").exists()
        assert client.get("/api/plugins/inventory").json()["entries"] == []
        assert client.get("/api/plugins/demo/trust").status_code == 404
