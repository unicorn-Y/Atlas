"""Backend mutation surface for the durable conversation inbox.

The kernel inbox is append-only over the session event journal; this router is
the HTTP editor over that journal, never a second store:

* ``GET    /api/conversations/{conversation_id}/inbox?lane=...``
* ``PUT    /api/conversations/{conversation_id}/inbox/{event_id}``
* ``DELETE /api/conversations/{conversation_id}/inbox/{event_id}?lane=...``
* ``POST   /api/conversations/{conversation_id}/inbox/{event_id}/reorder``

Every mutation goes through :class:`~atlas.engine.kernel.inbox.DurableInbox`.
When an active runtime run owns the conversation its shared inbox is reused, so
an edit is visible to the kernel immediately; otherwise a standalone instance
is restored from ``<DATA_ROOT>/engine`` and writes the same journal. No global
inbox singleton is created.

Status mapping: 404 for unknown items/anchors, 409 for started or
concurrent/stale mutations, 422 for malformed ids/content/lane/anchor shape.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.engine.kernel.inbox import (
    INBOX_LANES,
    MAX_INBOX_CONTENT_CHARS,
    DurableInbox,
    InboxItem,
    InboxItemNotFoundError,
    InboxItemStartedError,
    InboxLane,
    InboxLaneMismatchError,
    InboxMutationConflictError,
    InboxValidationError,
)

router = APIRouter(tags=["inbox"])

_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})


class InboxEditBody(BaseModel):
    """New content for one queued item; ``lane`` pins the item's lane."""

    content: str = Field(max_length=MAX_INBOX_CONTENT_CHARS)
    lane: InboxLane | None = None


class InboxReorderBody(BaseModel):
    """Move one item next to exactly one anchor in the same lane."""

    before: str | None = None
    after: str | None = None
    lane: InboxLane | None = None


def _engine_home() -> Path:
    """Resolved engine store; a function so tests can redirect it off DATA_ROOT."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "engine"


def _run_is_active(run: Any) -> bool:
    return str(getattr(run, "status", "") or "") not in _TERMINAL_RUN_STATUSES


def _conversation_runs(services: AppServices, conversation_id: str) -> list[Any]:
    manager = getattr(services, "runtime_mgr", None)
    runs = getattr(manager, "runs", None) if manager is not None else None
    values = getattr(runs, "values", None)
    if values is None:
        return []
    matches: list[Any] = []
    for run in values():
        if str(getattr(run, "conversation_id", "") or "") != conversation_id:
            continue
        if getattr(run, "ephemeral", False):
            continue
        matches.append(run)
    # A live run owns the inbox the kernel is currently draining; prefer it.
    matches.sort(key=lambda run: 0 if _run_is_active(run) else 1)
    return matches


async def _resolve_inbox(services: AppServices, conversation_id: str) -> DurableInbox:
    matches = _conversation_runs(services, conversation_id)
    for run in matches:
        inbox = getattr(run, "inbox", None)
        if inbox is not None:
            await inbox.restore()
            return inbox
    inbox = DurableInbox(_engine_home(), conversation_id)
    active = next((run for run in matches if _run_is_active(run)), None)
    if active is not None:
        # Attach to the live run so its kernel drains edits from this instance
        # instead of holding an independent snapshot.
        try:
            active.inbox = inbox
        except (AttributeError, TypeError):
            pass
    await inbox.restore()
    return inbox


def _item_payload(item: InboxItem) -> dict[str, Any]:
    return {
        "event_id": item.event_id,
        "lane": item.lane,
        "content": item.content,
        "seq": item.seq,
        "started": item.started_run_id is not None,
        "started_run_id": item.started_run_id,
        "request_id": item.request_id,
    }


def _raise_http(exc: Exception) -> None:
    """Translate kernel/domain errors into the documented HTTP statuses."""
    if isinstance(exc, InboxItemNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, InboxItemStartedError):
        raise HTTPException(status_code=409, detail={
            "code": "inbox_item_started", "message": str(exc),
        }) from exc
    if isinstance(exc, InboxLaneMismatchError):
        raise HTTPException(status_code=409, detail={
            "code": "inbox_lane_mismatch", "message": str(exc),
        }) from exc
    if isinstance(exc, InboxMutationConflictError):
        raise HTTPException(status_code=409, detail={
            "code": "inbox_conflict", "message": str(exc),
        }) from exc
    if isinstance(exc, InboxValidationError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise exc


def _conversation_key(conversation_id: str) -> str:
    value = str(conversation_id or "").strip()
    if not value:
        raise HTTPException(status_code=422, detail="conversation id must not be empty")
    return value


@router.get("/api/conversations/{conversation_id}/inbox")
async def get_inbox(
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    lane: Annotated[InboxLane | None, Query()] = None,
) -> dict[str, Any]:
    """List queued items (both lanes by default) in their durable order."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    items = await inbox.list_items(lane)
    return {
        "conversation_id": key,
        "lane": lane,
        "lanes": list(INBOX_LANES),
        "items": [_item_payload(item) for item in items],
    }


@router.put("/api/conversations/{conversation_id}/inbox/{event_id}")
async def put_inbox_item(
    conversation_id: str,
    event_id: str,
    body: InboxEditBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Edit an unstarted item's content (whitespace-trimmed, length-bounded)."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        item = await inbox.edit(event_id, body.content, lane=body.lane)
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    if item is None:
        raise HTTPException(status_code=404, detail="inbox item not found")
    return {"conversation_id": key, "item": _item_payload(item)}


@router.delete("/api/conversations/{conversation_id}/inbox/{event_id}")
async def delete_inbox_item(
    conversation_id: str,
    event_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    lane: Annotated[InboxLane | None, Query()] = None,
) -> dict[str, Any]:
    """Delete an unstarted item durably (a later restore does not revive it)."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        removed = await inbox.remove(event_id, lane=lane)
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    if not removed:
        raise HTTPException(status_code=404, detail="inbox item not found")
    return {"conversation_id": key, "event_id": str(event_id), "removed": True}


@router.post("/api/conversations/{conversation_id}/inbox/{event_id}/reorder")
async def post_inbox_reorder(
    conversation_id: str,
    event_id: str,
    body: InboxReorderBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Move an unstarted item before/after another item in the same lane."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        items = await inbox.reorder(
            event_id, before=body.before, after=body.after, lane=body.lane,
        )
    except (InboxValidationError, InboxMutationConflictError, InboxItemNotFoundError) as exc:
        _raise_http(exc)
    return {
        "conversation_id": key,
        "lane": items[0].lane if items else body.lane,
        "items": [_item_payload(item) for item in items],
    }
