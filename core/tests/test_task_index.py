"""Task-index (conversation metadata index) unit tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.service_registry import ServiceRegistry
from atlas.api.task_index_router import router as task_index_router
from atlas.task_index import (
    InvalidTaskCursor,
    TaskIndexRepo,
    build_task_index_repo,
    sync_task_index,
    workspace_identity_for,
    workspace_key_for,
)
from atlas.task_index.repo import SERVICE_NAME
from atlas.task_index.sync import resolve_task_index_repo


def _repo(tmp_path: Path, name: str = "task-index.db", **kwargs) -> TaskIndexRepo:
    return TaskIndexRepo(tmp_path / name, **kwargs)


def _services(repo: TaskIndexRepo) -> AppServices:
    """Mirror the server lifespan: populate the ``task_index`` field."""
    services = AppServices()
    services.task_index = repo
    return services


def _registry_services(repo: TaskIndexRepo) -> AppServices:
    services = AppServices()
    services.service_registry.register(SERVICE_NAME, lambda: repo)
    return services


def _client(services: AppServices) -> TestClient:
    app = FastAPI()
    app.state.services = services
    app.include_router(task_index_router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# schema / path
# ---------------------------------------------------------------------------


def test_schema_has_required_columns_indexes_and_wal(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task(
        "task-1", title="first", workspace=str(tmp_path), updated_at="2026-01-01T00:00:00Z",
    )
    assert (tmp_path / "task-index.db").is_file()

    db = sqlite3.connect(tmp_path / "task-index.db")
    try:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "task_index" in tables
        columns = {row[1] for row in db.execute("PRAGMA table_info(task_index)")}
        assert {
            "task_id", "title", "workspace_key", "workspace_identity", "updated_at",
            "created_at", "pinned", "archived", "unread", "searchable_text", "message_count",
        } <= columns
        indexes = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_task_index_workspace_updated" in indexes
        assert "idx_task_index_pinned_archived" in indexes
        assert db.execute("PRAGMA journal_mode").fetchone()[0].casefold() == "wal"
        if repo.fts_enabled:
            assert "task_index_fts" in tables
        else:
            assert "task_index_fts" not in tables
    finally:
        db.close()


def test_env_and_config_database_path_override(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "custom" / "tasks.db"
    monkeypatch.setenv("ATLAS_TASK_INDEX_DB", str(target))
    repo = build_task_index_repo()
    assert Path(repo.database) == target.resolve()
    repo.upsert_task("t1", title="x")
    assert target.is_file()

    monkeypatch.delenv("ATLAS_TASK_INDEX_DB")
    configured = build_task_index_repo({"task_index.db_path": str(tmp_path / "cfg.db")})
    assert configured.database == (tmp_path / "cfg.db").resolve()


# ---------------------------------------------------------------------------
# workspace isolation
# ---------------------------------------------------------------------------


def test_workspace_key_and_identity_normalization(tmp_path: Path) -> None:
    workspace = tmp_path / "alpha"
    workspace.mkdir()
    key = workspace_key_for(str(workspace))
    assert len(key) == 64
    # Trailing separator and ".." traversal normalize to the same scope.
    assert workspace_key_for(str(workspace) + "/") == key
    assert workspace_key_for(str(workspace / ".." / "alpha")) == key
    assert workspace_identity_for(str(workspace)).endswith("alpha")
    assert workspace_key_for("") == ""
    assert workspace_key_for(None) == ""

    ssh_key = workspace_key_for("ssh://Host.Example:2222/Repo/")
    assert ssh_key == workspace_key_for("ssh://host.example:2222/Repo")
    identity = workspace_identity_for("ssh://User:SuperSecret@Host/Repo")
    assert identity == "ssh://User@host/Repo"
    assert "SuperSecret" not in identity
    assert workspace_key_for("ssh://User:SuperSecret@Host/Repo") == (
        workspace_key_for("ssh://User@Host/Repo")
    )


def test_workspace_isolation_in_list_and_counts(tmp_path: Path) -> None:
    ws_a = tmp_path / "alpha"
    ws_b = tmp_path / "beta"
    ws_a.mkdir()
    ws_b.mkdir()
    repo = _repo(tmp_path)
    repo.upsert_task("a1", title="alpha task", workspace=str(ws_a),
                     updated_at="2026-01-03T00:00:00+00:00")
    repo.upsert_task("b1", title="beta task", workspace=str(ws_b),
                     updated_at="2026-01-02T00:00:00+00:00")
    repo.upsert_task("loose", title="no workspace", updated_at="2026-01-01T00:00:00+00:00")

    key_a = workspace_key_for(str(ws_a))
    key_b = workspace_key_for(str(ws_b))
    assert key_a != key_b

    scoped_a = repo.list_tasks(key_a)["items"]
    assert [item["task_id"] for item in scoped_a] == ["a1"]
    assert scoped_a[0]["workspace_key"] == key_a
    assert scoped_a[0]["workspace_identity"] == workspace_identity_for(str(ws_a))
    assert [item["task_id"] for item in repo.list_tasks()["items"]] == ["a1", "b1", "loose"]
    assert repo.counts(key_b)["total"] == 1
    assert repo.counts()["total"] == 3
    assert repo.counts()["workspaces"] == 2  # tasks without a workspace are not a scope


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


def test_search_matches_title_preview_and_escapes_like(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("deploy", title="Alpha deploy plan", preview="rollout checklist")
    repo.upsert_task("research", title="Beta 调研笔记", preview="market notes")
    repo.upsert_task("percent", title="100% rollout", preview="")

    assert [i["task_id"] for i in repo.list_tasks(query="deploy")["items"]] == ["deploy"]
    assert [i["task_id"] for i in repo.list_tasks(query="checklist")["items"]] == ["deploy"]
    assert [i["task_id"] for i in repo.list_tasks(query="调研")["items"]] == ["research"]
    # "%" is a LIKE wildcard unless escaped; it must match literally here.
    assert [i["task_id"] for i in repo.list_tasks(query="100%")["items"]] == ["percent"]
    assert repo.list_tasks(query="no-such-term")["items"] == []


def test_search_degrades_to_like_without_fts(tmp_path: Path) -> None:
    repo = _repo(tmp_path, enable_fts=False)
    assert repo.fts_enabled is False
    repo.upsert_task("deploy", title="Alpha deploy plan", preview="rollout checklist")
    repo.upsert_task("research", title="Beta 调研笔记")
    assert [i["task_id"] for i in repo.list_tasks(query="deploy")["items"]] == ["deploy"]
    assert [i["task_id"] for i in repo.list_tasks(query="调研")["items"]] == ["research"]
    assert repo.list_tasks(query="missing")["items"] == []


# ---------------------------------------------------------------------------
# flags / counts / ordering
# ---------------------------------------------------------------------------


def test_flags_pinned_archived_unread_and_ordering(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("old", title="old", updated_at="2026-01-01T00:00:00+00:00")
    repo.upsert_task("new", title="new", updated_at="2026-01-03T00:00:00+00:00")
    repo.upsert_task("mid", title="mid", updated_at="2026-01-02T00:00:00+00:00")

    assert repo.set_flags("old", pinned=True)["pinned"] is True
    assert repo.set_flags("mid", archived=True)["archived"] is True
    assert repo.set_flags("new", unread=True)["unread"] is True

    # Pinned first regardless of MRU; archived still listed unless filtered.
    assert [i["task_id"] for i in repo.list_tasks()["items"]] == ["old", "new", "mid"]
    assert [i["task_id"] for i in repo.list_tasks(archived=False)["items"]] == ["old", "new"]
    assert [i["task_id"] for i in repo.list_tasks(pinned=True)["items"]] == ["old"]
    assert repo.counts() == {
        "total": 3, "pinned": 1, "archived": 1, "unread": 1, "workspaces": 0,
    }

    unpinned = repo.set_flags("old", pinned=False)
    assert unpinned is not None and unpinned["pinned"] is False
    assert [i["task_id"] for i in repo.list_tasks()["items"]] == ["new", "mid", "old"]
    assert repo.set_flags("missing", pinned=True) is None
    with pytest.raises(ValueError):
        repo.set_flags("old")


def test_flags_preserved_by_partial_upsert(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("t1", title="First")
    repo.set_flags("t1", pinned=True, unread=True)
    refreshed = repo.upsert_task("t1", title="Renamed")
    assert refreshed["title"] == "Renamed"
    assert refreshed["pinned"] is True
    assert refreshed["unread"] is True
    assert refreshed["archived"] is False
    # An empty title never erases the stored one.
    assert repo.upsert_task("t1", title="")["title"] == "Renamed"


# ---------------------------------------------------------------------------
# pagination
# ---------------------------------------------------------------------------


def test_keyset_pagination_with_pinned_rows(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(1, 8):
        repo.upsert_task(f"t{index}", title=f"task {index}",
                         updated_at=f"2026-01-01T00:00:0{index}+00:00")
    repo.set_flags("t1", pinned=True)

    expected = [item["task_id"] for item in repo.list_tasks(limit=100)["items"]]
    assert expected == ["t1", "t7", "t6", "t5", "t4", "t3", "t2"]

    collected: list[str] = []
    page_sizes: list[int] = []
    cursor = None
    while True:
        page = repo.list_tasks(limit=2, cursor=cursor)
        collected.extend(item["task_id"] for item in page["items"])
        page_sizes.append(len(page["items"]))
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert collected == expected
    assert page_sizes == [2, 2, 2, 1]

    with pytest.raises(InvalidTaskCursor):
        repo.list_tasks(cursor="not-a-cursor")
    with pytest.raises(ValueError):
        repo.list_tasks(limit=0)
    with pytest.raises(ValueError):
        repo.list_tasks(limit=501)


# ---------------------------------------------------------------------------
# body text never lands in the index
# ---------------------------------------------------------------------------


def test_only_truncated_title_and_preview_are_stored(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    preview = "first line\n" + ("body " * 2000) + "TAIL-MARKER-9000"
    repo.upsert_task(
        "t1",
        title="  Secret\x00 title\n\n second line ",
        preview=preview,
        message_count=42,
    )
    db = sqlite3.connect(tmp_path / "task-index.db")
    try:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT title, preview, searchable_text, message_count "
            "FROM task_index WHERE task_id='t1'"
        ).fetchone()
    finally:
        db.close()
    assert row["title"] == "Secret title second line"
    assert "\x00" not in row["title"]
    assert len(row["preview"]) <= 500
    assert len(row["searchable_text"]) <= 800
    assert "TAIL-MARKER-9000" not in row["searchable_text"]
    assert "TAIL-MARKER-9000" not in row["preview"]
    assert row["message_count"] == 42


# ---------------------------------------------------------------------------
# sync seam
# ---------------------------------------------------------------------------


def test_sync_task_index_upserts_and_deletes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    registry = ServiceRegistry()
    registry.register(SERVICE_NAME, lambda: repo)
    services = SimpleNamespace(service_registry=registry)
    conversation = {
        "id": "conv-1",
        "title": "Indexed task",
        "workspace": str(tmp_path),
        "created_at": "2026-01-01 10:00:00",
        "updated_at": "2026-01-02 11:30:00",
        "pinned": True,
        "archived": False,
        "message_count": 7,
        "preview": "last message",
    }
    assert sync_task_index(services, conversation) is True
    item = repo.list_tasks()[ "items"][0]
    assert item["task_id"] == "conv-1"
    assert item["title"] == "Indexed task"
    assert item["pinned"] is True
    assert item["message_count"] == 7
    assert item["workspace_identity"] == workspace_identity_for(str(tmp_path))
    assert "last message" in item["searchable_text"]
    assert item["updated_at"].startswith("2026-01-02T11:30:00")

    assert sync_task_index(services, {"id": "conv-1"}, deleted=True) is True
    assert repo.list_tasks()["items"] == []
    assert sync_task_index(SimpleNamespace(), conversation) is False
    assert resolve_task_index_repo(SimpleNamespace()) is None


def test_sync_task_index_swallows_index_failures(tmp_path: Path) -> None:
    class BrokenRepo:
        def upsert_task(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        def delete_task(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

    registry = ServiceRegistry()
    registry.register(SERVICE_NAME, BrokenRepo)
    services = SimpleNamespace(service_registry=registry)
    assert sync_task_index(services, {"id": "conv-1", "title": "x"}) is False
    assert sync_task_index(services, {"id": "conv-1"}, deleted=True) is False


def test_repo_resolution_field_first_then_registry(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("t1", title="task")
    field_services = AppServices()
    field_services.task_index = repo
    assert resolve_task_index_repo(field_services) is repo
    assert _client(field_services).get("/api/task-index/tasks").status_code == 200

    registry_services = _registry_services(repo)
    assert resolve_task_index_repo(registry_services) is repo
    assert _client(registry_services).get("/api/task-index/tasks").status_code == 200
    assert resolve_task_index_repo(AppServices()) is None


# ---------------------------------------------------------------------------
# router
# ---------------------------------------------------------------------------


def test_router_endpoints_happy_path(tmp_path: Path) -> None:
    ws_a = tmp_path / "alpha"
    ws_b = tmp_path / "beta"
    ws_a.mkdir()
    ws_b.mkdir()
    repo = _repo(tmp_path)
    repo.upsert_task("a1", title="alpha deploy", workspace=str(ws_a),
                     updated_at="2026-01-02T00:00:00+00:00", preview="release")
    repo.upsert_task("b1", title="beta notes", workspace=str(ws_b),
                     updated_at="2026-01-01T00:00:00+00:00")
    client = _client(_services(repo))

    response = client.get("/api/task-index/tasks", params={"workspace": str(ws_a)})
    assert response.status_code == 200
    body = response.json()
    assert [item["task_id"] for item in body["items"]] == ["a1"]
    assert body["workspace_key"] == workspace_key_for(str(ws_a))
    assert body["next_cursor"] is None

    assert client.get("/api/task-index/tasks", params={"q": "beta"}).json()[
        "items"
    ][0]["task_id"] == "b1"
    assert client.get("/api/task-index/tasks", params={
        "workspace_key": workspace_key_for(str(ws_b)),
    }).json()["items"][0]["task_id"] == "b1"

    stats = client.get("/api/task-index/stats").json()
    assert stats["total"] == 2
    assert stats["fts_enabled"] is True

    updated = client.put("/api/task-index/tasks/a1/flags", json={"pinned": True})
    assert updated.status_code == 200
    assert updated.json()["task"]["pinned"] is True
    assert client.get("/api/task-index/tasks", params={"pinned": "true"}).json()[
        "items"
    ][0]["task_id"] == "a1"

    archived = client.put(
        "/api/task-index/tasks/a1/flags", json={"archived": True, "unread": False},
    )
    assert archived.status_code == 200
    assert archived.json()["task"]["archived"] is True
    assert client.get("/api/task-index/tasks", params={"archived": "false"}).json()[
        "items"
    ][0]["task_id"] == "b1"

    deleted = client.delete("/api/task-index/tasks/b1")
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "ok", "task_id": "b1"}
    assert client.delete("/api/task-index/tasks/b1").status_code == 404
    assert client.put("/api/task-index/tasks/missing/flags",
                      json={"pinned": True}).status_code == 404
    assert client.get("/api/task-index/stats").json()["total"] == 1


def test_router_validation_errors(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("t1", title="task")
    client = _client(_services(repo))

    assert client.get("/api/task-index/tasks", params={"limit": 0}).status_code == 422
    assert client.get("/api/task-index/tasks", params={"limit": 201}).status_code == 422
    assert client.get("/api/task-index/tasks", params={"q": "x" * 201}).status_code == 422
    assert client.get("/api/task-index/tasks", params={"cursor": "%%%"}).status_code == 422
    assert client.put("/api/task-index/tasks/t1/flags", json={}).status_code == 422
    assert client.put(
        "/api/task-index/tasks/t1/flags", json={"bogus": True},
    ).status_code == 422
    assert client.put(
        "/api/task-index/tasks/t1/flags", json={"pinned": "yes"},
    ).status_code == 422
    assert client.put(
        "/api/task-index/tasks/bad id/flags", json={"pinned": True},
    ).status_code == 422
    assert client.delete("/api/task-index/tasks/bad id").status_code == 422


def test_router_returns_503_when_repo_is_not_wired() -> None:
    client = _client(AppServices())
    assert client.get("/api/task-index/tasks").status_code == 503
    assert client.get("/api/task-index/stats").status_code == 503
    assert client.put(
        "/api/task-index/tasks/t1/flags", json={"pinned": True},
    ).status_code == 503
    assert client.delete("/api/task-index/tasks/t1").status_code == 503
    detail = client.get("/api/task-index/tasks").json()["detail"]
    assert "not wired" in detail
