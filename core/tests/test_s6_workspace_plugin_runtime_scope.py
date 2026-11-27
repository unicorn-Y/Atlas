"""Workspace filters for plugin runtime consumers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.plugins.runtime import PluginRuntime
from atlas.api.app_services import AppServices
from atlas.api.plugins_router import active_plugin_tools, effective_plugins


def _write_plugin(root: Path, name: str) -> None:
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "defaultEnabled": True}),
        encoding="utf-8",
    )
    skill = root / "skills" / "guide"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: guide\n---\nHelp text", encoding="utf-8")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_effective_plugins_and_active_tools_are_workspace_scoped(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    _write_plugin(plugins / "alpha", "alpha")
    _write_plugin(plugins / "beta", "beta")
    state_path = tmp_path / "plugin-state.json"
    runtime = PluginRuntime([plugins], state_path)
    workspace_a = tmp_path / "project-a"
    workspace_b = tmp_path / "project-b"

    # Simulate the normal startup loader's record of runtime contributions.
    runtime._loaded["alpha"] = {"skills": ["guide"], "commands": [], "hooks": 0, "mcp": []}
    runtime._loaded["beta"] = {"skills": ["guide"], "commands": [], "hooks": 0, "mcp": []}
    await runtime.set_enabled("alpha", False, workspace=workspace_a)

    assert [item["name"] for item in runtime.get_effective_plugins(workspace_a)] == ["beta"]
    assert [item["name"] for item in runtime.enabled_contributions(workspace_a)] == ["beta"]
    assert {item["plugin"] for item in runtime.get_active_tools(workspace_a)} == {"beta"}
    assert [item["name"] for item in (await effective_plugins(AppServices(plugin_runtime=runtime), str(workspace_a)))["plugins"]] == ["beta"]
    assert {item["plugin"] for item in (await active_plugin_tools(AppServices(plugin_runtime=runtime), str(workspace_a)))["tools"]} == {"beta"}
    assert {item["name"] for item in runtime.get_effective_plugins(workspace_b)} == {"alpha", "beta"}
    assert {item["plugin"] for item in runtime.get_active_tools(workspace_b)} == {"alpha", "beta"}

    # Workspace overrides persist and do not alter the user-level inventory.
    reloaded = PluginRuntime([plugins], state_path)
    assert [item["name"] for item in reloaded.get_effective_plugins(workspace_a)] == ["beta"]
    assert {item["name"] for item in reloaded.get_effective_plugins()} == {"alpha", "beta"}

