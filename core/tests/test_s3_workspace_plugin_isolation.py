"""Workspace-scoped plugin switches, private config previews and host egress env."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.plugins.isolation_host.manager import PluginHostManager
from atlas.plugins.runtime import PluginRuntime
from atlas.plugins.storage import (
    PluginStorageError,
    plugin_config_options,
    preview_plugin_config_options,
    write_plugin_config_options,
)
from atlas.api.app_services import AppServices
from atlas.api.plugins_router import plugin_references


def _write_plugin(root: Path, name: str = "demo") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "defaultEnabled": True}),
        encoding="utf-8",
    )
    return root


@pytest.mark.unit
@pytest.mark.asyncio
async def test_plugin_reference_catalog_has_categories_and_disambiguates_names(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugins"
    for name in ("alpha", "beta"):
        plugin_root = _write_plugin(plugin_dir / name, name)
        skill = plugin_root / "skills" / "shared"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: shared\n---\n", encoding="utf-8")
    runtime = PluginRuntime([plugin_dir], tmp_path / "state.json")

    result = await plugin_references(AppServices(plugin_runtime=runtime))

    shared = [item for item in result["references"] if item["name"] == "shared"]
    assert len(shared) == 2
    assert {item["category"] for item in shared} == {"skill"}
    assert {item["displayName"] for item in shared} == {"alpha/shared", "beta/shared"}
    assert all(item["ambiguous"] is True for item in shared)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_workspace_plugin_enablement_is_isolated_and_can_inherit(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugins" / "demo"
    _write_plugin(plugin_root)
    runtime = PluginRuntime([tmp_path / "plugins"], tmp_path / "state.json")
    workspace_a = tmp_path / "project-a"
    workspace_b = tmp_path / "project-b"

    assert runtime.discover(str(workspace_a))[0]["enabled"] is True
    await runtime.set_enabled("demo", False, workspace=workspace_a)

    assert runtime.discover()[0]["enabled"] is True
    assert runtime.discover(str(workspace_a))[0]["enabled"] is False
    assert runtime.discover(str(workspace_a))[0]["enabled_inherited"] is False
    assert runtime.discover(str(workspace_b))[0]["enabled"] is True

    runtime.inherit_enabled("demo", str(workspace_a))
    resolved = runtime.discover(str(workspace_a))[0]
    assert resolved["enabled"] is True
    assert resolved["enabled_inherited"] is True


@pytest.mark.unit
def test_private_plugin_options_dry_run_does_not_write_and_scopes_are_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.config

    monkeypatch.setattr(atlas.config, "DATA_ROOT", tmp_path / "data")
    user = write_plugin_config_options("demo", options={"token": "user-secret", "theme": "dark"})
    assert user["dryRun"] is False
    assert plugin_config_options("demo") == {"token": "user-secret", "theme": "dark"}

    workspace = str(tmp_path / "workspace")
    dry = preview_plugin_config_options(
        "demo", scope="workspace", workspace=workspace,
        options={"token": "project-secret"}, clear_option_keys=["theme"],
    )
    assert dry["options"] == {"token": "project-secret"}
    assert dry["dryRun"] is True
    assert plugin_config_options("demo", scope="workspace", workspace=workspace) == {}

    applied = write_plugin_config_options(
        "demo", scope="workspace", workspace=workspace,
        options={"token": "project-secret"}, clear_option_keys=["theme"],
    )
    assert applied["options"] == {"token": "project-secret"}
    assert plugin_config_options("demo") == {"token": "user-secret", "theme": "dark"}
    assert plugin_config_options("demo", scope="workspace", workspace=workspace) == {"token": "project-secret"}


@pytest.mark.unit
def test_private_plugin_options_validate_scope_and_workspace(tmp_path: Path) -> None:
    with pytest.raises(PluginStorageError, match="workspace is required"):
        preview_plugin_config_options("demo", scope="workspace")
    with pytest.raises(PluginStorageError, match="clearOptionKeys"):
        preview_plugin_config_options("demo", clear_option_keys="token")


@pytest.mark.unit
def test_plugin_host_does_not_inherit_shell_proxy_or_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://shell-proxy.invalid:8080")
    monkeypatch.setenv("no_proxy", "shell.internal")
    monkeypatch.setenv("SSL_CERT_FILE", "shell-ca.pem")
    manager = PluginHostManager(env={"HTTPS_PROXY": "", "NO_PROXY": "", "REQUESTS_CA_BUNDLE": "host-ca.pem"})

    child_env = manager._child_env("test-token")

    assert "HTTPS_PROXY" not in child_env
    assert "no_proxy" not in child_env
    assert "SSL_CERT_FILE" not in child_env
    assert child_env["REQUESTS_CA_BUNDLE"] == "host-ca.pem"

