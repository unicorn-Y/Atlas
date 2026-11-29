"""Project-management API projection and bulk delete over a real ProjectStore."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import projects_router
from atlas.projects import ProjectStore

pytestmark = pytest.mark.asyncio


class _Memory:
    def __init__(self) -> None:
        self.rows = [
            {"id": "conv-1", "updated_at": "2026-11-20T00:00:00Z", "workspace": "C:/alpha"},
            {"id": "conv-2", "updated_at": "2026-11-21T00:00:00Z", "workspace": "C:/alpha"},
        ]

    async def list_conversations(self, limit: int | None = 50, **_kwargs):
        return self.rows if limit is None else self.rows[:limit]


@pytest.fixture()
async def store(tmp_path: Path) -> ProjectStore:
    value = ProjectStore(tmp_path / "projects.db")
    await value.init()
    try:
        yield value
    finally:
        await value.close()


async def test_management_projection_reports_usage_and_bulk_delete(store: ProjectStore) -> None:
    used = await store.create_project("Alpha", workspace_path="C:/alpha")
    unused = await store.create_project("Beta", workspace_path="C:/missing-beta")
    await store.attach_conversation(used.project_id, "conv-1")
    await store.attach_conversation(used.project_id, "conv-2")
    services = SimpleNamespace(projects=store, memory=_Memory())

    result = await projects_router.project_management(services, include_archived=True)
    rows = {row["project_id"]: row for row in result["projects"]}
    assert rows[used.project_id]["conversation_count"] == 2
    assert rows[used.project_id]["unused"] is False
    assert rows[unused.project_id]["unused"] is True
    # "C:/missing-beta" does not exist on this machine.
    assert rows[unused.project_id]["missing_directory"] is True
    assert result["summary"]["total"] == 2

    deleted = await projects_router.bulk_delete_projects(
        services, {"project_ids": [used.project_id, unused.project_id], "memory_action": "archive"},
    )
    assert sorted(deleted["deleted"]) == sorted([used.project_id, unused.project_id])
    assert deleted["failed"] == []
    assert await store.list_projects() == []