# ruff: noqa: E501
"""Contract tests for the Gen UI HTTP router.

A bare FastAPI app with only this router keeps the lane independent of
``application.py`` while exercising the exact transport the renderer uses.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import gen_ui_router as router_module
from atlas.api.gen_ui_router import router
from atlas.genui.runtime import GenUiRuntime
from atlas.genui.state import GenUiStateStore

pytestmark = pytest.mark.unit

FRAGMENT = '<section><h1>Demo</h1><div id="chart"></div><script>document.title = "ready";</script></section>'


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "demo-chart.html").write_text(FRAGMENT, encoding="utf-8")
    return workspace


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    runtime = GenUiRuntime(GenUiStateStore(tmp_path / "state"))
    monkeypatch.setattr(router_module, "_runtime", lambda: runtime)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as test_client:
        yield test_client


def _path(workspace: Path) -> str:
    return str(workspace / "demo-chart.html")


def test_config_exposes_bounds(client: TestClient) -> None:
    body = client.get("/api/gen-ui/config").json()
    assert body["supported"] is True
    assert body["height"] == {"default": 240, "max": 10_000}
    assert body["stateMaxBytes"] == 16 * 1024


def test_resolve_returns_sandbox_document_and_state(client: TestClient, workspace: Path) -> None:
    response = client.post(
        "/api/gen-ui/resolve",
        json={
            "workspace_path": str(workspace),
            "session_id": "s1",
            "reference": {"path": _path(workspace), "title": "Demo Chart"},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "Demo Chart"
    assert body["html"] == FRAGMENT
    assert "Content-Security-Policy" in body["sandboxHtml"]
    assert body["state"] == {"modelContent": None, "privateContent": None}
    assert body["height"]["default"] == 240


def test_resolve_accepts_flat_path_payload(client: TestClient, workspace: Path) -> None:
    response = client.post(
        "/api/gen-ui/resolve",
        json={"workspace_path": str(workspace), "session_id": "s1", "path": _path(workspace)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["reference"]["path"].endswith("demo-chart.html")


def test_resolve_errors_are_typed(client: TestClient, workspace: Path) -> None:
    outside = workspace.parent / "outside.html"
    outside.write_text("<div>outside</div>", encoding="utf-8")
    traversal = client.post(
        "/api/gen-ui/resolve",
        json={"workspace_path": str(workspace), "session_id": "s1", "path": str(outside)},
    )
    assert traversal.status_code == 400

    missing = client.post(
        "/api/gen-ui/resolve",
        json={"workspace_path": str(workspace), "session_id": "s1", "path": str(workspace / "missing.html")},
    )
    assert missing.status_code == 404

    bad = client.post(
        "/api/gen-ui/resolve",
        json={"workspace_path": str(workspace), "session_id": "s1", "path": "relative.html"},
    )
    assert bad.status_code == 400


def test_state_put_get_list_and_context(client: TestClient, workspace: Path) -> None:
    path = _path(workspace)
    put = client.put(
        "/api/gen-ui/state",
        json={
            "workspace_path": str(workspace),
            "session_id": "s1",
            "path": path,
            "state": {"modelContent": {"mode": "wide"}, "privateContent": {"scroll": 10}},
        },
    )
    assert put.status_code == 200, put.text
    assert put.json()["state"]["modelContent"] == {"mode": "wide"}

    got = client.get(
        "/api/gen-ui/state",
        params={"workspace_path": str(workspace), "session_id": "s1", "path": path},
    )
    assert got.json()["state"]["privateContent"] == {"scroll": 10}

    listed = client.get(
        "/api/gen-ui/states",
        params={"workspace_path": str(workspace), "session_id": "s1"},
    )
    assert listed.json()["entries"][0]["path"] == path

    context = client.post(
        "/api/gen-ui/context",
        json={"workspace_path": str(workspace), "session_id": "s1"},
    )
    assert context.json()["entries"] == [{"path": path, "state": {"mode": "wide"}}]


def test_put_state_rejects_oversized_payload(client: TestClient, workspace: Path) -> None:
    response = client.put(
        "/api/gen-ui/state",
        json={
            "workspace_path": str(workspace),
            "session_id": "s1",
            "path": _path(workspace),
            "state": {"modelContent": "x" * (16 * 1024)},
        },
    )
    assert response.status_code == 400


def test_project_endpoint_matches_server_projection(client: TestClient) -> None:
    text = 'Before\n::visualize{"path":"C:\\\\work\\\\demo-chart.html","mode":"wide"}\nAfter'
    body = client.post("/api/gen-ui/project", json={"text": text, "completed": True}).json()
    kinds = [part["kind"] for part in body["parts"]]
    assert kinds == ["text", "ui", "text"]
    assert body["parts"][1]["reference"]["mode"] == "wide"


def test_export_endpoint_returns_standalone_html(client: TestClient, workspace: Path) -> None:
    response = client.post(
        "/api/gen-ui/export",
        json={"workspace_path": str(workspace), "path": _path(workspace), "title": "Demo Chart"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filename"] == "Demo-Chart.html"
    assert body["html"].startswith("<!doctype html>")
    assert FRAGMENT in body["html"]


def test_router_does_not_expose_mutating_document_routes(client: TestClient) -> None:
    routes = {(route.path, method) for route in router.routes for method in getattr(route, "methods", set())}
    assert ("/api/gen-ui/resolve", "POST") in routes
    assert ("/api/gen-ui/export", "POST") in routes
    assert not any(path.endswith("/documents") for path, _method in routes)
