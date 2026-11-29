"""HTTP surface for the independent task index (``/api/task-index``).

The repo is owned by the composition root and reached through
``AppServices``; this module never opens a database itself. When the app has no
task-index service wired, every endpoint answers 503 instead of pretending an
empty index is authoritative.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.task_index.repo import (
    LIST_KINDS,
    SORT_FIELDS,
    InvalidTaskCursor,
    TaskIndexRepo,
    workspace_key_for,
)
from atlas.task_index.sync import resolve_task_index_repo

logger = logging.getLogger("atlas.api.task_index")

router = APIRouter(prefix="/api/task-index", tags=["task-index"])

_TASK_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,128}$"

#: Failures that mean "the index cannot serve this build right now" rather
#: than "the request is malformed": mapped to 503, like other optional stores.
_UNAVAILABLE_ERRORS: tuple[type[Exception], ...] = (
    sqlite3.Error,
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    LookupError,
    ImportError,
)

TaskId = Annotated[str, Path(min_length=1, max_length=128, pattern=_TASK_ID_PATTERN)]
WorkspaceParam = Annotated[str | None, Query(min_length=1, max_length=1024)]
WorkspaceKeyParam = Annotated[str | None, Query(min_length=1, max_length=128)]


class TaskFlagsRequest(BaseModel):
    """Partial flag update; at least one field must be present."""

    model_config = ConfigDict(extra="forbid")

    pinned: StrictBool | None = None
    archived: StrictBool | None = None
    unread: StrictBool | None = None


class TaskGroupRequest(BaseModel):
    """Create/rename one task group; ``members`` replaces membership."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str | None, Field(max_length=300)] = None
    workspace: Annotated[str | None, Field(min_length=1, max_length=1024)] = None
    workspace_key: Annotated[str | None, Field(min_length=1, max_length=128)] = None
    position: Annotated[int | None, Field(ge=0, le=100_000)] = None
    members: Annotated[list[str] | None, Field(max_length=500)] = None


class TaskGroupMembersRequest(BaseModel):
    """Replace the ordered membership of one group."""

    model_config = ConfigDict(extra="forbid")

    members: Annotated[list[str], Field(max_length=500)]


def _repo_or_503(services: AppServices) -> TaskIndexRepo:
    try:
        repo = resolve_task_index_repo(services)
    except _UNAVAILABLE_ERRORS as exc:
        logger.warning("task index could not be resolved: %s", exc)
        raise HTTPException(status_code=503, detail="Task index is unavailable") from exc
    if repo is None:
        raise HTTPException(
            status_code=503,
            detail="Task index is not wired in this build",
        )
    return repo


def _scope_key(workspace: str | None, workspace_key: str | None) -> str | None:
    if workspace_key is not None:
        return workspace_key
    if workspace is not None:
        return workspace_key_for(workspace)
    return None


@router.get("/tasks")
async def list_task_index_tasks(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: WorkspaceParam = None,
    workspace_key: WorkspaceKeyParam = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    archived: Annotated[bool | None, Query()] = None,
    pinned: Annotated[bool | None, Query()] = None,
    task_status: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    provider: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    mode: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    sort_by: Annotated[str, Query()] = "updated",
    kind: Annotated[str, Query()] = "all",
    snippet: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """One page of task summaries, optionally scoped/searched.

    Ordering is pinned first, then the requested ``sort_by`` field
    (``updated`` by default, or ``created``). ``kind`` is the ZCode list view
    (``all`` / ``pinned`` / ``archived``); the explicit ``archived`` and
    ``pinned`` filters still work and are overridden by ``kind`` when it names
    a flag view. ``snippet=true`` adds a bounded excerpt around the search hit.
    ``workspace`` is a path or ``ssh://`` URI and is hashed to its scope key
    server-side; ``workspace_key`` accepts an already-computed key.
    """
    repo = _repo_or_503(services)
    if sort_by not in SORT_FIELDS:
        raise HTTPException(
            status_code=422, detail=f"sort_by must be one of: {', '.join(SORT_FIELDS)}"
        )
    if kind not in LIST_KINDS:
        raise HTTPException(
            status_code=422, detail=f"kind must be one of: {', '.join(LIST_KINDS)}"
        )
    try:
        page = repo.list_tasks(
            _scope_key(workspace, workspace_key),
            q,
            limit,
            cursor,
            archived=archived,
            pinned=pinned,
            task_status=task_status,
            provider=provider,
            mode=mode,
            sort_by=sort_by,
            kind=kind,
            snippet=snippet,
        )
    except InvalidTaskCursor as exc:
        raise HTTPException(status_code=422, detail="invalid cursor") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=str(exc) or "invalid task index query",
        ) from exc
    page["workspace_key"] = _scope_key(workspace, workspace_key)
    return page


@router.put("/tasks/{task_id}/flags")
async def update_task_index_flags(
    body: TaskFlagsRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: TaskId,
) -> dict[str, Any]:
    """Pin/archive/mark-unread one task. Only supplied fields change."""
    if body.pinned is None and body.archived is None and body.unread is None:
        raise HTTPException(status_code=422, detail="at least one flag is required")
    repo = _repo_or_503(services)
    try:
        task = repo.set_flags(
            task_id, pinned=body.pinned, archived=body.archived, unread=body.unread,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "ok", "task": task}


@router.delete("/tasks/{task_id}")
async def delete_task_index_entry(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: TaskId,
    reason: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    """Purge one task and leave a tombstone (the conversation itself is untouched).

    The tombstone makes the deletion durable: a later reindex/sync of the same
    conversation id is refused unless it is an explicit resurrect.
    """
    repo = _repo_or_503(services)
    try:
        deleted = repo.delete_task(task_id, reason=reason or "")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "ok", "task_id": task_id}


@router.get("/tombstones")
async def list_task_index_tombstones(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Tombstone count plus whether the store can purge them."""
    repo = _repo_or_503(services)
    try:
        count = repo.tombstone_count()
    except _UNAVAILABLE_ERRORS as exc:
        logger.warning("task index tombstone read failed: %s", exc)
        raise HTTPException(status_code=503, detail="Task index is unavailable") from exc
    return {"count": count}


@router.post("/tombstones/purge")
async def purge_task_index_tombstones(
    services: Annotated[AppServices, Depends(get_app_services)],
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Drop tombstones older than ``before`` (ISO-8601), or all when omitted.

    This is the maintenance escape hatch: purging the tombstones permits a
    later reindex to bring the task ids back.
    """
    repo = _repo_or_503(services)
    before = (body or {}).get("before")
    if before is not None and not isinstance(before, str):
        raise HTTPException(status_code=422, detail="before must be an ISO-8601 string")
    try:
        removed = repo.purge_tombstones(before=before)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "ok", "removed": removed}


@router.get("/stats")
async def task_index_stats(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: WorkspaceParam = None,
    workspace_key: WorkspaceKeyParam = None,
) -> dict[str, Any]:
    """Index totals for sidebar badges, plus whether FTS5 is active."""
    repo = _repo_or_503(services)
    key = _scope_key(workspace, workspace_key)
    try:
        counts = repo.counts(key)
        tombstones = repo.tombstone_count()
        groups = len(repo.list_groups(key))
    except _UNAVAILABLE_ERRORS as exc:
        logger.warning("task index stats failed: %s", exc)
        raise HTTPException(status_code=503, detail="Task index is unavailable") from exc
    return {
        **counts,
        "workspace_key": key,
        "fts_enabled": bool(repo.fts_enabled),
        "tombstones": tombstones,
        "groups": groups,
    }


# ---------------------------------------------------------------------------
# task groups (same database as the index)
# ---------------------------------------------------------------------------


@router.get("/groups")
async def list_task_groups(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: WorkspaceParam = None,
    workspace_key: WorkspaceKeyParam = None,
) -> dict[str, Any]:
    """Groups in this workspace scope, each with its ordered member ids."""
    repo = _repo_or_503(services)
    key = _scope_key(workspace, workspace_key)
    try:
        groups = repo.list_groups(key)
    except _UNAVAILABLE_ERRORS as exc:
        logger.warning("task groups could not be read: %s", exc)
        raise HTTPException(status_code=503, detail="Task index is unavailable") from exc
    return {"items": groups, "workspace_key": key}


@router.put("/groups/{group_id}")
async def upsert_task_group(
    body: TaskGroupRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
    group_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_TASK_ID_PATTERN)],
) -> dict[str, Any]:
    """Create or update one group; ``members`` replaces membership when given."""
    repo = _repo_or_503(services)
    try:
        group = repo.upsert_group(
            group_id,
            name=body.name,
            workspace=body.workspace,
            workspace_key=body.workspace_key,
            position=body.position,
            members=body.members,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "ok", "group": group}


@router.put("/groups/{group_id}/members")
async def set_task_group_members(
    body: TaskGroupMembersRequest,
    services: Annotated[AppServices, Depends(get_app_services)],
    group_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_TASK_ID_PATTERN)],
) -> dict[str, Any]:
    """Replace the ordered membership of one group."""
    repo = _repo_or_503(services)
    try:
        group = repo.set_group_members(group_id, body.members)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return {"status": "ok", "group": group}


@router.delete("/groups/{group_id}")
async def delete_task_group(
    services: Annotated[AppServices, Depends(get_app_services)],
    group_id: Annotated[str, Path(min_length=1, max_length=128, pattern=_TASK_ID_PATTERN)],
) -> dict[str, Any]:
    """Delete one group and its memberships."""
    repo = _repo_or_503(services)
    try:
        deleted = repo.delete_group(group_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Group not found")
    return {"status": "ok", "group_id": group_id}
