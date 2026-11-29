"""Remote Source Server directory: probe, guarded listing/assets and ACL."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import remote_access as ra
from atlas.api.remote_router import router as remote_router
from atlas.remote import attachments as remote_attachments
from atlas.remote import source_server

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    source_server.reset_for_tests()
    yield
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    source_server.reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(remote_router)
    return TestClient(app)


def test_registry_lists_entries_and_assets_with_guarded_paths(tmp_path) -> None:
    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "readme.md").write_text("hello", encoding="utf-8")
    (root / "image.png").write_bytes(b"\x89PNG")
    registry = source_server.SourceServerRegistry()
    created = registry.register("素材", str(root))
    assert created["status"] == "ready"
    assert created["entryCount"] == 2
    assert created["workspaceKey"]

    listing = registry.list_entries(created["serverId"], "docs")
    assert [entry["name"] for entry in listing["entries"]] == ["readme.md"]
    assets = registry.list_assets(created["serverId"])
    kinds = {asset["relativePath"]: asset["kind"] for asset in assets["assets"]}
    assert kinds == {"docs/readme.md": "document", "image.png": "image"}

    for bad in ("../outside", "/etc/passwd", "C:/Windows", "a/../../b"):
        with pytest.raises(source_server.SourceServerError):
            registry.list_entries(created["serverId"], bad)


def test_source_server_routes_require_access_and_reject_traversal(tmp_path) -> None:
    root = tmp_path / "shared"
    root.mkdir()
    (root / "note.txt").write_text("note", encoding="utf-8")
    client = _client()
    created = client.post("/api/remote/source-servers", json={
        "label": "共享资料", "root": str(root),
    })
    assert created.status_code == 200, created.text
    server_id = created.json()["server"]["serverId"]

    owner_list = client.get("/api/remote/source-servers")
    assert owner_list.status_code == 200
    assert [row["serverId"] for row in owner_list.json()["servers"]] == [server_id]

    limited = ra.create_remote_session(
        600,
        grants=[{"resource": {"kind": "global"}, "actions": ["remote/tasks"]}],
    )
    headers = {"X-Atlas-Api-Token": limited["token"]}
    hidden = client.get(f"/api/remote/source-servers/{server_id}/entries", headers=headers)
    assert hidden.status_code == 403
    empty = client.get("/api/remote/source-servers", headers=headers)
    assert empty.status_code == 200
    assert empty.json()["servers"] == []

    lease = client.post("/api/remote/attachments", json={
        "workspace": str(root), "session_id": limited["session_id"],
    })
    assert lease.status_code == 200, lease.text
    visible = client.get("/api/remote/source-servers", headers=headers)
    assert [row["serverId"] for row in visible.json()["servers"]] == [server_id]
    entries = client.get(
        f"/api/remote/source-servers/{server_id}/entries", headers=headers,
    )
    assert entries.status_code == 200
    assert [entry["name"] for entry in entries.json()["entries"]] == ["note.txt"]

    escaped = client.get(
        f"/api/remote/source-servers/{server_id}/entries",
        params={"path": "../outside"}, headers=headers,
    )
    assert escaped.status_code == 400
    owner_escaped = client.get(
        f"/api/remote/source-servers/{server_id}/entries",
        params={"path": "..\\outside"},
    )
    assert owner_escaped.status_code == 400

    removed = client.delete(f"/api/remote/source-servers/{server_id}")
    assert removed.status_code == 200
    assert client.get(f"/api/remote/source-servers/{server_id}/entries").status_code == 404