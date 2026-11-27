"""ATZ-36 local site packaging, version history, runtime and workspace scope."""

from __future__ import annotations

import socket
from urllib.request import urlopen
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import artifact_sites_router as sites


@pytest.mark.unit
def test_site_versions_scope_rollback_and_local_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sites, "DATA_ROOT", tmp_path / "data")
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    source = workspace_a / "index.html"
    source.write_text("<h1>first</h1>", encoding="utf-8")
    (workspace_a / ".env").write_text("SECRET=never-package", encoding="utf-8")
    (workspace_a / ".env.example").write_text("EXAMPLE=value", encoding="utf-8")
    app = FastAPI()
    app.include_router(sites.router)

    with TestClient(app) as client:
        created = client.post("/api/artifact-sites", json={"workspace": str(workspace_a), "source_path": str(workspace_a)})
        assert created.status_code == 201
        site = created.json()["site"]
        site_id = site["id"]
        root = sites._root() / site_id / "versions" / "v0001"
        assert not (root / ".env").exists()
        assert (root / ".env.example").exists()

        source.write_text("<h1>second</h1>", encoding="utf-8")
        update = client.post(f"/api/artifact-sites/{site_id}/versions", json={"workspace": str(workspace_a), "source_path": str(workspace_a)})
        assert update.status_code == 200
        versions = client.get(f"/api/artifact-sites/{site_id}/versions").json()["versions"]
        assert [item["version"] for item in versions] == [2, 1]

        scoped_a = client.get("/api/artifact-sites", params={"workspace": str(workspace_a)}).json()["sites"]
        scoped_b = client.get("/api/artifact-sites", params={"workspace": str(workspace_b)}).json()["sites"]
        assert [item["id"] for item in scoped_a] == [site_id]
        assert scoped_b == []

        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            preferred_port = occupied.getsockname()[1]
            occupied.listen()
            runtime = client.post(f"/api/artifact-sites/{site_id}/run", json={"port": preferred_port})
            assert runtime.status_code == 200
            runtime_info = runtime.json()
            assert runtime_info["port"] != preferred_port
            with urlopen(runtime_info["url"], timeout=3) as response:
                assert response.status == 200

        rollback = client.post(f"/api/artifact-sites/{site_id}/rollback/1")
        assert rollback.status_code == 200
        assert rollback.json()["site"]["version"] == 3
        assert rollback.json()["rolled_back_from"] == 1
        refreshed_runtime = client.get("/api/artifact-sites", params={"workspace": str(workspace_a)}).json()["sites"][0]["runtime"]
        assert refreshed_runtime["running"]
        with urlopen(refreshed_runtime["url"], timeout=3) as response:
            assert response.status == 200 and "first" in response.read().decode("utf-8")
        stopped = client.post(f"/api/artifact-sites/{site_id}/stop")
        assert stopped.json() == {"running": False, "stopped": True}


@pytest.mark.unit
def test_site_packaging_rejects_unsafe_relative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sites, "DATA_ROOT", tmp_path / "data")
    from atlas.engine.tools.website_policy import website_package_path_allowed

    assert website_package_path_allowed("assets/logo.svg")
    assert not website_package_path_allowed("../outside.html")
    assert not website_package_path_allowed(".env")
    assert website_package_path_allowed(".env.example")
    assert not website_package_path_allowed("node_modules/pkg/index.js")
    assert not website_package_path_allowed("/absolute/index.html")
