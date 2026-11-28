"""Plugin ``ui.surfaces`` parsing and the two read-only UI routes.

The runtime has no plugin route/panel/tool registry, so these tests pin the
narrow Atlas-native seam: a manifest declaration is projected with an
availability verdict, and one confined HTML entry is served for the sandboxed
read-only iframe. Path traversal, symlink escapes, unknown plugins and oversized
documents must fail closed.
"""

from __future__ import annotations

import json
import os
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


def _surfaces(*items: object) -> list[object]:
    return list(items)


@pytest.mark.unit
def test_parse_accepts_object_and_string_forms() -> None:
    manifest = {
        "ui": {
            "surfaces": [
                {
                    "id": "editor",
                    "title": {"zh-CN": "编辑器", "en": "Editor"},
                    "entry": "ui/editor.html",
                    "resourceUri": "ui://demo/editor.html",
                },
                "ui/notes.html",
                "map",
            ],
        },
    }

    surfaces = ui_surfaces.parse_ui_surfaces(manifest, "demo")

    assert [surface["id"] for surface in surfaces] == ["editor", "notes", "map"]
    assert surfaces[0]["title"] == "编辑器"
    assert surfaces[0]["resourceUri"] == "ui://demo/editor.html"
    assert surfaces[1]["entry"] == "ui/notes.html"
    assert surfaces[1]["title"] == "notes"
    assert surfaces[2]["entry"] == "ui/map.html"
    assert surfaces[2]["resourceUri"] == "ui://demo/map.html"


@pytest.mark.unit
def test_parse_accepts_mapping_keyed_by_surface_id_and_skips_invalid_rows() -> None:
    manifest = {
        "ui": {
            "surfaces": {
                "panel": {"title": "Panel", "entry": "ui/panel.html"},
                "bad id": {"entry": "ui/bad.html"},
            },
        },
    }

    surfaces = ui_surfaces.parse_ui_surfaces(manifest, "demo")

    assert [surface["id"] for surface in surfaces] == ["panel"]
    assert surfaces[0]["title"] == "Panel"


@pytest.mark.unit
def test_parse_accepts_ui_resource_uri_string() -> None:
    manifest = {"ui": {"surfaces": ["ui://demo/graph.html"]}}

    surfaces = ui_surfaces.parse_ui_surfaces(manifest, "demo")

    assert [surface["id"] for surface in surfaces] == ["graph"]
    assert surfaces[0]["entry"] == "ui/graph.html"
    assert surfaces[0]["resourceUri"] == "ui://demo/graph.html"


@pytest.mark.unit
def test_parse_keeps_per_surface_server_binding() -> None:
    manifest = {
        "ui": {
            "surfaces": [
                {"id": "single", "entry": "ui/single.html", "server": "demo-server"},
                {"id": "many", "entry": "ui/many.html", "server": ["alpha", "beta"]},
                {"id": "none", "entry": "ui/none.html"},
            ],
        },
    }

    surfaces = ui_surfaces.parse_ui_surfaces(manifest, "demo")

    assert [surface["id"] for surface in surfaces] == ["single", "many", "none"]
    assert surfaces[0]["server"] == "demo-server"
    assert surfaces[1]["server"] == ["alpha", "beta"]
    assert surfaces[2]["server"] == []


@pytest.mark.unit
def test_parse_server_accepts_only_strings_and_truncates() -> None:
    long_name = "s" * (ui_surfaces.MAX_SERVER_NAME + 40)
    manifest = {
        "ui": {
            "surfaces": [
                {"id": "scalar", "server": 42},
                {"id": "object", "server": {"name": "nested"}},
                {"id": "mixed", "server": ["  alpha  ", 7, "", "alpha", "beta", None]},
                {"id": "long", "server": long_name},
                {"id": "many", "server": [f"s{index}" for index in range(12)]},
            ],
        },
    }

    surfaces = {
        surface["id"]: surface for surface in ui_surfaces.parse_ui_surfaces(manifest, "demo")
    }

    assert surfaces["scalar"]["server"] == []
    assert surfaces["object"]["server"] == []
    assert surfaces["mixed"]["server"] == ["alpha", "beta"]
    assert surfaces["long"]["server"] == long_name[: ui_surfaces.MAX_SERVER_NAME]
    assert surfaces["many"]["server"] == [
        f"s{index}" for index in range(ui_surfaces.MAX_SERVERS_PER_SURFACE)
    ]


@pytest.mark.unit
def test_parse_accepts_servers_alias_for_surface_binding() -> None:
    manifest = {"ui": {"surfaces": [{"id": "editor", "servers": ["alpha"]}]}}

    surfaces = ui_surfaces.parse_ui_surfaces(manifest, "demo")

    assert surfaces[0]["server"] == ["alpha"]


@pytest.mark.unit
def test_manifest_without_ui_surfaces_is_empty() -> None:
    assert ui_surfaces.parse_ui_surfaces({"name": "demo"}, "demo") == []
    assert ui_surfaces.parse_ui_surfaces({}, "demo") == []
    assert ui_surfaces.parse_ui_surfaces(None, "demo") == []


@pytest.mark.unit
def test_list_reports_plugin_surface_with_availability(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({
            "id": "editor", "title": "Editor", "entry": "ui/editor.html",
            "server": ["alpha", "beta"],
        }),
        files={"ui/editor.html": "<h1>ready</h1>"},
    )

    response = _client(runtime).get("/api/plugins/ui-surfaces")

    assert response.status_code == 200
    surfaces = response.json()["surfaces"]
    assert len(surfaces) == 1
    row = surfaces[0]
    assert row["plugin"] == "demo"
    assert row["plugin_title"] == "demo"
    assert row["id"] == "editor"
    assert row["title"] == "Editor"
    assert row["entry"] == "ui/editor.html"
    assert row["server"] == ["alpha", "beta"]
    assert row["available"] is True
    assert row["reason"] == ""
    assert row["size"] == len(b"<h1>ready</h1>")
    assert row["url"] == "/api/plugins/demo/ui/editor"


@pytest.mark.unit
def test_detail_serves_confined_html_with_lockdown_headers(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "editor", "title": "Editor", "entry": "ui/editor.html"}),
        files={"ui/editor.html": "<!doctype html><h1>ready</h1>"},
    )

    response = _client(runtime).get("/api/plugins/demo/ui/editor")

    assert response.status_code == 200
    assert response.text == "<!doctype html><h1>ready</h1>"
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    csp = response.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'unsafe-inline'" in csp
    assert "connect-src 'none'" in csp


@pytest.mark.unit
def test_traversal_entry_is_rejected_at_parse_time(tmp_path: Path) -> None:
    (tmp_path / "secret.html").write_text("secret", encoding="utf-8")
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "leak", "entry": "../secret.html"}),
    )
    client = _client(runtime)

    detail = client.get("/api/plugins/demo/ui/leak")

    assert detail.status_code == 403
    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]
    assert row["id"] == "leak"
    assert row["available"] is False
    assert "根目录" in row["reason"]


@pytest.mark.unit
def test_absolute_entry_is_rejected(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "abs", "entry": "C:/Windows/win.ini"}),
    )

    response = _client(runtime).get("/api/plugins/demo/ui/abs")

    assert response.status_code == 403


@pytest.mark.unit
def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.html"
    outside.write_text("<h1>outside</h1>", encoding="utf-8")
    root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "link", "entry": "ui/link.html"}),
    )
    (root / "ui").mkdir()
    try:
        os.symlink(outside, root / "ui" / "link.html")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform")

    client = _client(runtime)
    response = client.get("/api/plugins/demo/ui/link")

    assert response.status_code == 403
    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]
    assert row["available"] is False
    assert "符号链接" in row["reason"]


@pytest.mark.unit
def test_unknown_plugin_and_unknown_surface_are_404(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "editor", "entry": "ui/editor.html"}),
        files={"ui/editor.html": "<h1>ok</h1>"},
    )
    client = _client(runtime)

    assert client.get("/api/plugins/nope/ui/editor").status_code == 404
    assert client.get("/api/plugins/demo/ui/missing").status_code == 404


@pytest.mark.unit
def test_oversized_html_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_surfaces, "MAX_SURFACE_HTML_BYTES", 64)
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "big", "entry": "ui/big.html"}),
        files={"ui/big.html": "<p>" + ("x" * 80) + "</p>"},
    )
    client = _client(runtime)

    detail = client.get("/api/plugins/demo/ui/big")

    assert detail.status_code == 413
    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]
    assert row["available"] is False
    assert "64" in row["reason"]


@pytest.mark.unit
def test_disabled_plugin_reports_unavailable_and_detail_is_409(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "editor", "entry": "ui/editor.html"}),
        files={"ui/editor.html": "<h1>ok</h1>"},
    )
    runtime._enabled["demo"] = False
    client = _client(runtime)

    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]

    assert row["enabled"] is False
    assert row["available"] is False
    assert row["reason"] == "插件已停用"
    assert client.get("/api/plugins/demo/ui/editor").status_code == 409


@pytest.mark.unit
def test_missing_entry_is_listed_but_not_served(tmp_path: Path) -> None:
    _root, runtime = _plugin(
        tmp_path,
        surfaces=_surfaces({"id": "ghost", "entry": "ui/ghost.html"}),
    )
    client = _client(runtime)

    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]

    assert row["available"] is False
    assert client.get("/api/plugins/demo/ui/ghost").status_code == 404


class _FakeMcpManager:
    def __init__(self, html: str = "<html><body>page from MCP</body></html>") -> None:
        self.html = html
        self.calls: list[tuple[str, str]] = []

    async def read_resource(self, server: str, uri: str) -> dict[str, object]:
        self.calls.append((server, uri))
        return {
            "server": server,
            "uri": uri,
            "contents": [
                {"uri": uri, "mimeType": "text/html;profile=mcp-app", "text": self.html},
            ],
        }


def _zcode_plugin(tmp_path: Path) -> tuple[Path, PluginRuntime]:
    installed = tmp_path / "plugins"
    installed.mkdir()
    root = installed / "editor"
    (root / ".zcode-plugin").mkdir(parents=True)
    manifest = {
        "name": "editor",
        "version": "1.0.0",
        "description": "ZCode-style editor",
        "description_i18n": {"en": "Editor", "zh-CN": "编辑器"},
        "mcpServers": {"app": {"command": "node", "args": ["server.mjs"]}},
        "ui": {
            "surfaces": [{
                "id": "editor",
                "title": {"zh-CN": "编辑器", "en": "Editor"},
                "server": "app",
                "resourceUri": "ui://editor/editor.html",
                "availability": "session",
                "icon": "assets/icon.png",
            }],
        },
    }
    (root / ".zcode-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root, PluginRuntime([installed], tmp_path / "state.json")


@pytest.mark.unit
def test_zcode_plugin_manifest_is_discovered_and_surface_metadata_kept(tmp_path: Path) -> None:
    _root, runtime = _zcode_plugin(tmp_path)
    plugins = runtime.discover()

    assert [plugin["name"] for plugin in plugins] == ["editor"]
    assert plugins[0]["version"] == "1.0.0"

    services = AppServices(plugin_runtime=runtime, mcp_manager=_FakeMcpManager())
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_ui_router)
    client = TestClient(app)

    row = client.get("/api/plugins/ui-surfaces").json()["surfaces"][0]
    assert row["title"] == "编辑器"
    assert row["titleI18n"] == {"zh-CN": "编辑器", "en": "Editor"}
    assert row["availability"] == "session"
    assert row["icon"] == "assets/icon.png"
    assert row["server"] == "app"
    assert row["available"] is True
    assert row["source"] == "mcp"

    response = client.get("/api/plugins/editor/ui/editor")
    assert response.status_code == 200, response.text
    assert "page from MCP" in response.text
    assert response.headers["content-security-policy"] == __import__(
        "atlas.api.plugins_ui_router", fromlist=["SURFACE_CSP"]
    ).SURFACE_CSP


@pytest.mark.unit
def test_mcp_surface_falls_back_to_second_bound_server(tmp_path: Path) -> None:
    _root, runtime = _zcode_plugin(tmp_path)
    services = AppServices(plugin_runtime=runtime, mcp_manager=_FakeMcpManager())
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_ui_router)
    client = TestClient(app)
    manifest_path = tmp_path / "plugins" / "editor" / ".zcode-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["ui"]["surfaces"][0]["server"] = ["missing", "app"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    class _PartialMcp:
        async def read_resource(self, server: str, uri: str) -> dict[str, object]:
            if server == "missing":
                raise RuntimeError("not running")
            return {"contents": [{"text": "<html>ok</html>", "mimeType": "text/html"}]}

    services.mcp_manager = _PartialMcp()
    response = client.get("/api/plugins/editor/ui/editor")
    assert response.status_code == 200
    assert "ok" in response.text
