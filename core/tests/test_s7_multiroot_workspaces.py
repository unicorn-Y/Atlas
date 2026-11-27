from __future__ import annotations

from pathlib import Path
import uuid

import pytest

from atlas.projects import ProjectStore
from atlas.api import projects_router


@pytest.fixture
async def projects(tmp_path: Path):
    store = ProjectStore(tmp_path / "projects.db")
    await store.init()
    try:
        yield store
    finally:
        await store.close()


async def test_local_project_supports_additional_roots(projects: ProjectStore, tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    additional = tmp_path / "additional"
    primary.mkdir()
    additional.mkdir()

    project = await projects.create_project(
        "multi-root", workspace_path=str(primary), workspace_paths=[str(additional), str(additional)],
    )

    assert project.workspace_path == str(primary)
    assert project.workspace_paths == [str(additional)]
    changed = await projects.update_project(project.project_id, workspace_paths=[str(additional)])
    assert changed is not None and changed.workspace_paths == [str(additional)]


async def test_remote_project_is_single_root_and_host_is_immutable(projects: ProjectStore) -> None:
    project = await projects.create_project("remote", workspace_path="ssh://build-host/srv/app")

    with pytest.raises(ValueError, match="exactly one workspace root"):
        await projects.update_project(project.project_id, workspace_paths=["/tmp/other"])
    with pytest.raises(ValueError, match="host is immutable"):
        await projects.update_project(project.project_id, workspace_path="ssh://other-host/srv/app")
    with pytest.raises(ValueError, match="host is immutable"):
        await projects.update_project(project.project_id, workspace_path="/tmp/app")


async def test_remote_extra_root_cannot_be_mixed_with_local_primary(projects: ProjectStore) -> None:
    with pytest.raises(ValueError, match="exactly one workspace root"):
        await projects.create_project(
            "mixed", workspace_path="/tmp/app", workspace_paths=["ssh://build-host/srv/app"],
        )


async def test_deleted_project_rejects_later_updates(projects: ProjectStore) -> None:
    project = await projects.create_project("deleted")
    assert await projects.delete_project(project.project_id)
    assert await projects.update_project(project.project_id, name="resurrected") is None


async def test_draft_workspace_allocation_is_stable_and_creates_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(projects_router, "DATA_ROOT", tmp_path)
    draft_id = str(uuid.uuid4())

    first = await projects_router.allocate_draft_workspace(draft_id)
    second = await projects_router.allocate_draft_workspace(draft_id)

    assert first == second
    assert Path(first["workspace_path"]).is_dir()
    assert Path(first["workspace_path"]).name == f"draft-{draft_id}"
