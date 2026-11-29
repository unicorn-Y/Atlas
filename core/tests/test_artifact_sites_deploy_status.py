"""Site deploy status and takedown keep local versions and delete only the hosted copy."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import artifact_sites_router as sites


@pytest.mark.unit
def test_deploy_status_publish_and_unpublish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sites, "DATA_ROOT", tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "index.html").write_text("<h1>deployed</h1>", encoding="utf-8")
    hosting_root = tmp_path / "host"
    app = FastAPI()
    app.include_router(sites.router)
    client = TestClient(app)

    created = client.post("/api/artifact-sites", json={
        "workspace": str(workspace), "source_path": str(workspace), "title": "Demo",
    })
    assert created.status_code == 201
    site_id = created.json()["site"]["id"]

    initial = client.get(f"/api/artifact-sites/{site_id}/status").json()
    assert initial["deployed"] is False
    assert initial["local_version"] == 1

    saved = client.put("/api/artifact-sites/hosting", json={
        "target_root": str(hosting_root), "public_base_url": "https://example.test/sites",
        "terms_text": "静态托管条款",
    })
    assert saved.status_code == 200
    terms_version = saved.json()["terms_version"]
    assert not hosting_root.exists()

    published = client.post(f"/api/artifact-sites/{site_id}/publish", json={
        "confirmed": True, "terms_version": terms_version,
    })
    assert published.status_code == 200
    assert (hosting_root / site_id / "index.html").is_file()

    status = client.get(f"/api/artifact-sites/{site_id}/status").json()
    assert status["deployed"] is True
    assert status["in_sync"] is True
    assert status["published_version"] == 1
    assert status["hosted_files"] == 1
    assert status["share_url"].endswith(f"/{site_id}/")

    # A newer local version makes the hosted copy out of sync but still deployed.
    (workspace / "index.html").write_text("<h1>v2</h1>", encoding="utf-8")
    client.post(f"/api/artifact-sites/{site_id}/versions", json={"source_path": str(workspace)})
    status = client.get(f"/api/artifact-sites/{site_id}/status").json()
    assert status["local_version"] == 2
    assert status["published_version"] == 1
    assert status["in_sync"] is False

    refused = client.post(f"/api/artifact-sites/{site_id}/unpublish", json={})
    assert refused.status_code == 428

    taken_down = client.post(f"/api/artifact-sites/{site_id}/unpublish", json={"confirmed": True})
    assert taken_down.status_code == 200
    assert taken_down.json()["removed"] is True
    assert taken_down.json()["unpublished_version"] == 1
    assert not (hosting_root / site_id).exists()
    assert (sites._root() / site_id / "versions" / "v0002" / "index.html").is_file()

    final = client.get(f"/api/artifact-sites/{site_id}/status").json()
    assert final["deployed"] is False
    assert final["published_version"] is None
    assert final["share_url"] is None
    assert final["local_version"] == 2