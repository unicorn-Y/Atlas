"""ZCode plugin manifest placeholders expand for plugin MCP servers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas import config
from atlas.plugins.runtime import PluginRuntime

pytestmark = pytest.mark.unit

MANIFEST = {
    "name": "demo-panel",
    "version": "0.1.0",
    "mcpServers": {
        "app": {
            "type": "stdio",
            "command": "node",
            "args": ["${ZCODE_PLUGIN_ROOT}/dist/server.mjs"],
            "cwd": "${ZCODE_PROJECT_DIR}",
            "env": {
                "ZCODE_WORKSPACE_ROOT": "${ZCODE_PROJECT_DIR}",
                "ZCODE_PLUGIN_DATA": "${ZCODE_PLUGIN_DATA}",
                "DEMO_TOKEN": "${user_config.token}",
            },
        }
    },
    "userConfig": {"token": {"type": "string", "default": "default-token"}},
}


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    return root


def test_zcode_placeholders_expand(tmp_path: Path, data_root: Path, monkeypatch) -> None:
    plugin_root = tmp_path / "installed" / "demo-panel"
    plugin_root.mkdir(parents=True)
    (plugin_root / "plugin.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
    project = tmp_path / "workspace"
    project.mkdir()
    monkeypatch.setenv("ZCODE_PROJECT_DIR", str(project))

    servers = PluginRuntime._mcp_configs(plugin_root, MANIFEST)
    app = servers["app"]

    assert app["args"] == [f"{plugin_root}/dist/server.mjs"]
    assert app["cwd"] == str(project)
    assert app["env"]["ZCODE_WORKSPACE_ROOT"] == str(project)
    data_dir = Path(app["env"]["ZCODE_PLUGIN_DATA"])
    assert data_dir.is_dir()
    assert data_dir.is_relative_to(data_root)
    assert app["env"]["DEMO_TOKEN"] == "default-token"


def test_plugin_data_dir_is_stable_and_sanitized(tmp_path: Path, data_root: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    unsafe = {"name": "../bad name/", "mcpServers": {"x": {
        "command": "node",
        "args": ["${ZCODE_PLUGIN_DATA}/state.json"],
    }}}
    first = PluginRuntime._mcp_configs(plugin_root, unsafe)["x"]["args"][0]
    second = PluginRuntime._mcp_configs(plugin_root, unsafe)["x"]["args"][0]
    assert first == second
    assert first.startswith(str(data_root / "engine" / "plugin-data"))
    assert ".." not in Path(first).name and "/bad name/" not in first


def test_unknown_user_config_key_becomes_empty(tmp_path: Path, data_root: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    manifest = {"name": "p", "mcpServers": {"x": {
        "command": "node",
        "args": ["--token", "${user_config.missing}"],
    }}}
    assert PluginRuntime._mcp_configs(plugin_root, manifest)["x"]["args"] == ["--token", ""]