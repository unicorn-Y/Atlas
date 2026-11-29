"""Task-index list views, purge tombstones, and same-database task groups."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.task_index_router import router as task_index_router
from atlas.task_index import InvalidTaskCursor, TaskIndexRepo, TaskIndexTombstoned


def _repo(tmp_path: Path, **kwargs) -> TaskIndexRepo:
    return TaskIndexRepo(tmp_path / "task-index.db", **kwargs)


def _services(repo: TaskIndexRepo) -> AppServices:
    services = AppServices()
    services.task_index = repo
    return services


def _client(repo: TaskIndexRepo) -> TestClient:
    app = FastAPI()
    app.state.services = _services(repo)
    app.include_router(task_index_router)
    return TestClient(app)


def _seed(repo: TaskIndexRepo, tmp_path: Path) -> None:
    repo.upsert_task(
        "old-but-hot", title="alpha deploy", workspace=str(tmp_path),
        created_at="2026-01-01T00:00:00Z", updated_at="2026-03-01T00:00:00Z",
        preview="release train " + "x" * 400 + " needle deep inside the preview",
    )
    repo.upsert_task(
        "new-cold", title="beta notes", workspace=str(tmp_path),
        created_at="2026-02-01T00:00:00Z", updated_at="2026-02-02T00:00:00Z",
    )
    repo.upsert_task(
        "pinned-one", title="pinned plan", created_at="2025-12-01T00:00:00Z",
        updated_at="2025-12-02T00:00:00Z", pinned=True,
    )
    repo.upsert_task(
        "archived-one", title="archived plan", created_at="2025-11-01T00:00:00Z",
        updated_at="2025-11-02T00:00:00Z", archived=True, task_status="archived",
    )


# ---------------------------------------------------------------------------
# sortBy / kind / total / snippet
# ---------------------------------------------------------------------------


def test_sort_by_created_and_total_has_more(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, tmp_path)

    by_updated = repo.list_tasks(limit=10)
    assert by_updated["sort_by"] == "updated"
    assert by_updated["total"] == 4
    assert by_updated["has_more"] is False
    assert [item["task_id"] for item in by_updated["items"]][:3] == [
        "pinned-one", "old-but-hot", "new-cold",
    ]

    by_created = repo.list_tasks(limit=10, sort_by="created")
    assert [item["task_id"] for item in by_created["items"]] == [
        "pinned-one", "new-cold", "old-but-hot", "archived-one",
    ]

    page = repo.list_tasks(limit=2, sort_by="created", kind="all")
    assert page["total"] == 4
    assert page["has_more"] is True
    assert len(page["items"]) == 2
    with pytest.raises(InvalidTaskCursor):
        # A cursor issued for one sort order cannot be replayed against another.
        repo.list_tasks(limit=2, sort_by="updated", cursor=page["next_cursor"])


def test_kind_views_cover_pinned_archived_and_all(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, tmp_path)

    pinned = repo.list_tasks(kind="pinned")
    assert [item["task_id"] for item in pinned["items"]] == ["pinned-one"]
    archived = repo.list_tasks(kind="archived")
    assert [item["task_id"] for item in archived["items"]] == ["archived-one"]
    all_rows = repo.list_tasks(kind="all")
    assert all_rows["total"] == 4
    assert [item["task_id"] for item in all_rows["items"]][0] == "pinned-one"


def test_snippet_is_bounded_and_derived_from_indexed_text(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, tmp_path)

    result = repo.list_tasks(query="needle", snippet=True)
    assert result["total"] == 1
    snippet = result["items"][0]["snippet"]
    assert snippet is not None
    assert "needle" in snippet
    assert len(snippet) <= 200
    assert "x" * 200 not in snippet

    assert repo.list_tasks(query="needle")["items"][0].get("snippet") is None
    without_query = {item["task_id"]: item for item in repo.list_tasks(snippet=True)["items"]}
    assert without_query["old-but-hot"]["snippet"] is not None
    # Without a query the snippet is the bounded preview excerpt of the row.
    assert without_query["new-cold"]["snippet"] == "beta notes"


def test_invalid_sort_and_kind_are_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(ValueError):
        repo.list_tasks(sort_by="title")
    with pytest.raises(ValueError):
        repo.list_tasks(kind="deleted")


# ---------------------------------------------------------------------------
# purge tombstones
# ---------------------------------------------------------------------------


def test_purge_tombstone_blocks_resurrection_until_explicit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("task-1", title="kept")

    assert repo.delete_task("task-1", reason="user deleted") is True
    assert repo.is_tombstoned("task-1") is True
    assert repo.tombstone_count() == 1
    assert repo.list_tasks()["items"] == []

    with pytest.raises(TaskIndexTombstoned):
        repo.upsert_task("task-1", title="replayed by a reindex")
    assert repo.is_tombstoned("task-1") is True

    restored = repo.upsert_task("task-1", title="recreated", resurrect=True)
    assert restored["title"] == "recreated"
    assert repo.is_tombstoned("task-1") is False
    assert repo.tombstone_count() == 0


def test_purge_tombstones_by_cutoff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("task-1", title="one")
    repo.upsert_task("task-2", title="two")
    repo.delete_task("task-1")
    repo.delete_task("task-2")
    assert repo.purge_tombstones(before="2999-01-01T00:00:00Z") == 2
    assert repo.tombstone_count() == 0


# ---------------------------------------------------------------------------
# task groups in the same database
# ---------------------------------------------------------------------------


def test_task_groups_live_in_the_same_sqlite_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("task-1", title="one")
    repo.upsert_task("task-2", title="two")

    group = repo.upsert_group(
        "grp-1", name="Release", workspace=str(tmp_path),
        members=["task-2", "task-1"],
    )
    assert group["name"] == "Release"
    assert group["members"] == ["task-2", "task-1"]
    assert group["member_count"] == 2

    db = sqlite3.connect(tmp_path / "task-index.db")
    try:
        tables = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        db.close()
    assert {"task_index", "task_groups", "task_group_members", "task_index_tombstones"} <= tables

    assert [item["group_id"] for item in repo.list_groups()] == ["grp-1"]
    assert repo.groups_for_task("task-1") == ["grp-1"]

    replaced = repo.set_group_members("grp-1", ["task-1"])
    assert replaced is not None
    assert replaced["members"] == ["task-1"]

    # Deleting a task removes its memberships but keeps the group.
    repo.delete_task("task-1")
    remaining = repo.list_groups()[0]
    assert remaining["members"] == []

    assert repo.delete_group("grp-1") is True
    assert repo.list_groups() == []
    assert repo.set_group_members("grp-1", ["task-2"]) is None


def test_task_group_validation(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(ValueError):
        repo.upsert_group("", name="x")
    with pytest.raises(ValueError):
        repo.upsert_group("grp-1", position=-1)
    # A membership edit for a group that does not exist is a no-op (API maps it to 404).
    assert repo.set_group_members("missing", ["task-1"]) is None


# ---------------------------------------------------------------------------
# router surface
# ---------------------------------------------------------------------------


def test_router_exposes_sort_kind_snippet_and_groups(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, tmp_path)
    client = _client(repo)

    body = client.get(
        "/api/task-index/tasks", params={"sort_by": "created", "kind": "all", "snippet": "true"},
    ).json()
    assert body["sort_by"] == "created"
    assert body["total"] == 4
    assert body["kind"] == "all"
    assert [item["task_id"] for item in body["items"]][0] == "pinned-one"

    assert client.get(
        "/api/task-index/tasks", params={"kind": "pinned"},
    ).json()["items"][0]["task_id"] == "pinned-one"
    assert client.get(
        "/api/task-index/tasks", params={"sort_by": "title"},
    ).status_code == 422
    assert client.get(
        "/api/task-index/tasks", params={"kind": "deleted"},
    ).status_code == 422

    created = client.put("/api/task-index/groups/grp-1", json={
        "name": "Release", "workspace": str(tmp_path), "members": ["old-but-hot"],
    })
    assert created.status_code == 200
    assert created.json()["group"]["members"] == ["old-but-hot"]

    listed = client.get("/api/task-index/groups", params={"workspace": str(tmp_path)})
    assert listed.status_code == 200
    assert listed.json()["items"][0]["group_id"] == "grp-1"

    members = client.put(
        "/api/task-index/groups/grp-1/members", json={"members": ["new-cold", "old-but-hot"]},
    )
    assert members.status_code == 200
    assert members.json()["group"]["members"] == ["new-cold", "old-but-hot"]

    stats = client.get("/api/task-index/stats").json()
    assert stats["groups"] == 1
    assert stats["tombstones"] == 0

    assert client.delete("/api/task-index/tasks/new-cold").status_code == 200
    tombstones = client.get("/api/task-index/tombstones").json()
    assert tombstones["count"] == 1
    assert client.post("/api/task-index/tombstones/purge", json={}).json()["removed"] == 1
    assert client.get("/api/task-index/tombstones").json()["count"] == 0

    assert client.delete("/api/task-index/groups/grp-1").status_code == 200
    assert client.delete("/api/task-index/groups/grp-1").status_code == 404