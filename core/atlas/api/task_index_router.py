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
from pydantic import BaseModel, ConfigDict, StrictBool

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.task_index.repo import (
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
) -> dict[str, Any]:
    """One page of task summaries, optionally scoped/searched.

    Ordering is pinned first, then most recently updated. ``workspace`` is a
    path or ``ssh://`` URI and is hashed to its scope key server-side;
    ``workspace_key`` accepts an already-computed key.
    """
    repo = _repo_or_503(services)
    try:
        page = repo.list_tasks(
            _scope_key(workspace, workspace_key),
            q,
            limit,
            cursor,
            archived=archived,
            pinned=pinned,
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
) -> dict[str, Any]:
    """Remove one task from the index (the conversation itself is untouched)."""
    repo = _repo_or_503(services)
    try:
        deleted = repo.delete_task(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "ok", "task_id": task_id}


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
    except _UNAVAILABLE_ERRORS as exc:
        logger.warning("task index stats failed: %s", exc)
        raise HTTPException(status_code=503, detail="Task index is unavailable") from exc
    return {**counts, "workspace_key": key, "fts_enabled": bool(repo.fts_enabled)}
