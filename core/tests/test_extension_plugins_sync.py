"""Plugin userConfig, official seed catalog, reference catalog and sync categories."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import settings_export_router as transfer
from atlas.api.app_services import AppServices
from atlas.api.plugins_router import official_plugin_catalog, plugin_references
from atlas.mcp.client import MCPClient, MCPServerSpec as ClientSpec
from atlas.mcp.manager import McpServerSpec
from atlas.mcp.startup import load_server_specs
from atlas.plugins.official_catalog import official_catalog
from atlas.plugins.runtime import PluginRuntime, _expand_root
from atlas.plugins.storage import write_plugin_config_options

pytestmark = pytest.mark.unit


class _ModelManager:
    def list_models(self) -> list[dict[str, str]]:
        return [{"id": "model-a"}]


def _make_plugin(root: Path, name: str, *, user_config: dict | None = None,
                 mcp: dict | None = None, skills: tuple[str, ...] = ()) -> Path:
    plugin = root / name
    plugin.mkdir(parents=True)
    manifest = {
        "name": name,
        "version": "1.0.0",
        "description": f"{name} plugin",
        "userConfig": user_config or {},
    }
    (plugin / ".zcode-plugin").mkdir()
    (plugin / ".zcode-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    if mcp:
        (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": mcp}), encoding="utf-8")
    for skill in skills:
        folder = plugin / "skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: {skill}\nversion: 1.0.0\n---\n", encoding="utf-8",
        )
    return plugin


def test_user_config_schema_is_projected_without_sensitive_defaults(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugin = _make_plugin(plugins, "demo-config", user_config={
        "token": {"type": "string", "title": "API Token", "sensitive": True, "default": "do-not-echo"},
        "region": {"type": "enum", "title": "Region", "options": [{"value": "us", "label": "US"}]},
    })
    runtime = PluginRuntime([plugins], tmp_path / "state.json", bundled_plugin_dirs=[])
    row = runtime.discover()[0]
    fields = {field["key"]: field for field in row["user_config"]}
    assert fields["token"]["sensitive"] is True
    assert "default" not in fields["token"]
    assert fields["region"]["options"] == [{"value": "us", "label": "US"}]
    assert runtime.user_config_schema("demo-config")["fields"][0]["key"] == "token"

    write_plugin_config_options("demo-config", options={"token": "saved-token"})
    expanded = _expand_root("Bearer ${user_config.token}", plugin, {
        "name": "demo-config", "userConfig": {"token": {"default": "manifest-default"}},
    })
    assert expanded == "Bearer saved-token"


def test_official_catalog_merges_seed_and_installed_state(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    _make_plugin(plugins, "pdf", skills=("pdf", "pdf-viewer"))
    runtime = PluginRuntime([plugins], tmp_path / "state.json", bundled_plugin_dirs=[])
    catalog = official_catalog(runtime)
    rows = {row["name"]: row for row in catalog["plugins"]}
    assert rows["pdf"]["installed"] is True
    assert rows["pdf"]["complete"] is True
    assert rows["pdf"]["verified"] is False
    assert rows["documents"]["installed"] is False
    assert catalog["counts"]["seeds"] == 7
    assert catalog["cdnUrl"] == ""

    services = AppServices(plugin_runtime=runtime)
    routed = asyncio.run(official_plugin_catalog(services))
    assert routed["counts"]["installed"] == 1


def test_reference_catalog_flags_disabled_untrusted_and_conflicts() -> None:
    class Runtime:
        def discover(self, workspace=None):
            return [
                {"name": "alpha", "enabled": False, "source": "local", "skills": ["shared"]},
                {"name": "beta", "enabled": True, "source": "bundled", "skills": ["shared"]},
            ]

        _revision = 4

    result = asyncio.run(plugin_references(AppServices(plugin_runtime=Runtime()), workspace=None, include_disabled=True))
    rows = {(row["plugin"], row["name"]): row for row in result["references"]}
    assert rows[("alpha", "shared")]["disabled_in_session"] is True
    assert rows[("alpha", "shared")]["untrusted_source"] is True
    assert rows[("alpha", "shared")]["conflict"] is True
    assert rows[("beta", "shared")]["untrusted_source"] is False
    assert result["catalogRevision"] == 4


def test_sync_snapshot_has_extension_resource_categories(monkeypatch) -> None:
    monkeypatch.setattr(transfer, "load_user_settings", lambda: {"selected_model": "model-a"})
    services = SimpleNamespace(model_mgr=_ModelManager(), plugin_runtime=None)
    snapshot = transfer._safe_sync_snapshot(services)
    assert set(snapshot) == set(transfer._SYNC_CATEGORIES)
    assert {"mcp_servers", "hooks", "subagents"} <= set(snapshot)
    exported = asyncio.run(transfer.export_sync_selection(
        transfer.SyncExportRequest(categories=["mcp_servers"]), services,
    ))
    assert exported["format"] == "atlas-sync"
    assert "mcp_servers" in exported["categories"]


def test_protocol_version_is_configurable_on_both_specs(tmp_path: Path) -> None:
    config = SimpleNamespace(get=lambda key, default=None: {
        "tools.servers": {
            "pinned": {"command": "run", "protocol_version": "2026-07-28"},
        },
    }.get(key, default))
    loaded = load_server_specs(config)
    assert loaded.specs[0].protocol_version == "2026-07-28"
    assert loaded.specs[0].public_config()["protocol_version"] == "2026-07-28"

    spec = ClientSpec(name="pinned", transport="stdio", command="run", protocol_version="2026-07-28")
    client = MCPClient("pinned", lambda headers: None, spec=spec)
    assert client._initialize_params()["protocolVersion"] == "2026-07-28"

    default_client = MCPClient("plain", lambda headers: None, spec=ClientSpec(name="plain", command="run"))
    assert default_client._initialize_params()["protocolVersion"] == "2025-06-18"
