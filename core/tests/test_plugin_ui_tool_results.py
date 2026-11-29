"""Tool-result ``_meta.ui.resourceUri`` parsing and surface resolution.

The conversation host receives an MCP tool result and must decide whether it
carries a plugin page. These tests pin the accepted result shapes, the
plugin-scoped surface matching rules, and the read-only resolver route used by
the renderer before it mounts ``PluginUiToolCallBlock``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.plugins_ui_router import router as plugins_ui_router
from atlas.plugins import ui_surfaces
from atlas.plugins.runtime import PluginRuntime


def _plugin(
    tmp_path: Path,
    *,
    name: str = "demo",
    surfaces: object = None,
    files: dict[str, str] | None = None,
) -> tuple[Path, PluginRuntime]:
    installed = tmp_path / "plugins"
    installed.mkdir()
    root = installed / name
    root.mkdir()
    manifest: dict[str, object] = {"name": name, "version": "1.0.0", "description": "demo plugin"}
    if surfaces is not None:
        manifest["ui"] = {"surfaces": surfaces}
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    for relative, content in (files or {}).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root, PluginRuntime([installed], tmp_path / "state.json")


def _client(runtime: PluginRuntime) -> TestClient:
    services = AppServices(plugin_runtime=runtime)
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_ui_router)
    return TestClient(app)


@pytest.mark.unit
def test_extract_reads_result_object_content_blocks_and_json_strings() -> None:
    expected = {"resourceUri": "ui://demo/editor.html"}

    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            {
                "_meta": {"ui": {"resourceUri": "ui://demo/editor.html"}},
            }
        )
        == expected
    )
    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            {
                "content": [
                    {"type": "text", "text": "ok"},
                    {
                        "type": "text",
                        "text": "page",
                        "_meta": {"ui": {"resourceUri": "ui://demo/editor.html"}},
                    },
                ],
            }
        )
        == expected
    )
    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            json.dumps({"result": {"_meta": {"ui": {"resourceUri": "ui://demo/editor.html"}}}}),
        )
        == expected
    )


@pytest.mark.unit
def test_extract_reads_zcode_display_metadata_and_optional_fields() -> None:
    assert ui_surfaces.extract_tool_result_ui_meta(
        {
            "display": {
                "kind": "mcp_tool",
                "serverName": "demo-server",
                "ui": {
                    "pluginId": "demo",
                    "resourceUri": "ui://demo/editor.html",
                    "surface": "editor",
                    "preferredDisplayMode": "side",
                    "showInline": True,
                    "isError": False,
                },
            },
        }
    ) == {
        "resourceUri": "ui://demo/editor.html",
        "pluginId": "demo",
        "serverName": "demo-server",
        "surface": "editor",
        "preferredDisplayMode": "side",
        "showInline": True,
        "isError": False,
    }


@pytest.mark.unit
def test_extract_rejects_non_ui_traversal_and_unrelated_fields() -> None:
    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            {
                "_meta": {"ui": {"resourceUri": "https://example.com/editor.html"}},
            }
        )
        is None
    )
    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            {
                "_meta": {"ui": {"resourceUri": "ui://demo/../secret.html"}},
            }
        )
        is None
    )
    assert (
        ui_surfaces.extract_tool_result_ui_meta(
            {
                "unrelated": {"resourceUri": "ui://demo/editor.html"},
            }
        )
        is None
    )
    assert ui_surfaces.extract_tool_result_ui_meta("plain tool output") is None


@pytest.mark.unit
def test_extract_is_bounded_for_deep_payloads() -> None:
    payload: dict[str, object] = {"_meta": {"ui": {"resourceUri": "ui://demo/editor.html"}}}
    for _ in range(ui_surfaces.MAX_TOOL_RESULT_UI_META_DEPTH + 2):
        payload = {"result": payload}
    assert ui_surfaces.extract_tool_result_ui_meta(payload) is None


@pytest.mark.unit
def test_match_surface_exact_id_basename_and_plugin_scope() -> None:
    surfaces = [
        {
            "id": "editor",
            "resourceUri": "ui://demo/editor.html",
            "entry": "ui/editor.html",
            "server": "app",
        },
        {
            "id": "board",
            "resourceUri": "ui://demo/board.html",
            "entry": "ui/board.html",
            "server": [],
        },
    ]

    assert (
        ui_surfaces.match_surface_for_ui_meta(
            surfaces,
            {"resourceUri": "ui://demo/board.html"},
        )["id"]
        == "board"
    )
    assert (
        ui_surfaces.match_surface_for_ui_meta(
            surfaces,
            {"resourceUri": "ui://other/board.html", "surface": "board"},
        )["id"]
        == "board"
    )
    assert (
        ui_surfaces.match_surface_for_ui_meta(
            surfaces,
            {"resourceUri": "ui://other/board.html"},
        )["id"]
        == "board"
    )
    assert (
        ui_surfaces.match_surface_for_ui_meta(
            surfaces,
            {"resourceUri": "ui://demo/editor.html", "pluginId": "other"},
            plugin="demo",
        )
        is None
    )


@pytest.mark.unit
def test_resolve_route_returns_surface_and_metadata(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=[
            {
                "id": "editor",
                "title": "Editor",
                "entry": "ui/editor.html",
                "resourceUri": "ui://demo/editor.html",
                "server": "app",
                "availability": "session",
            }
        ],
        files={"ui/editor.html": "<h1>ready</h1>"},
    )

    response = _client(runtime).get(
        "/api/plugins/ui-surfaces/resolve",
        params={"resourceUri": "ui://demo/editor.html"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"] == {"resourceUri": "ui://demo/editor.html"}
    assert body["surface"]["plugin"] == "demo"
    assert body["surface"]["id"] == "editor"
    assert body["surface"]["available"] is True
    assert body["surface"]["availability"] == "session"


@pytest.mark.unit
def test_resolve_route_returns_null_for_unknown_or_invalid_uri(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=[{"id": "editor", "entry": "ui/editor.html"}],
        files={"ui/editor.html": "<h1>ready</h1>"},
    )
    client = _client(runtime)

    unknown = client.get(
        "/api/plugins/ui-surfaces/resolve", params={"resourceUri": "ui://demo/missing.html"}
    )
    assert unknown.status_code == 200
    assert unknown.json()["surface"] is None

    invalid = client.get(
        "/api/plugins/ui-surfaces/resolve", params={"resourceUri": "https://example.com/x"}
    )
    assert invalid.status_code == 422
