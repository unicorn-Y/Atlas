"""Backend mutation surface for the durable conversation inbox.

The kernel inbox is append-only over the session event journal; this router is
the HTTP editor over that journal, never a second store:

* ``GET    /api/conversations/{conversation_id}/inbox?lane=...``
* ``PUT    /api/conversations/{conversation_id}/inbox/{event_id}``
* ``DELETE /api/conversations/{conversation_id}/inbox/{event_id}?lane=...``
* ``POST   /api/conversations/{conversation_id}/inbox/{event_id}/reorder``
* ``GET    /api/conversations/{conversation_id}/inbox/state`` - auto-drain gate
* ``PUT    /api/conversations/{conversation_id}/inbox/state`` - pause/resume
* ``POST   /api/conversations/{conversation_id}/inbox/admit`` - guide vs queue
* ``POST   /api/conversations/{conversation_id}/inbox/promote`` - ordered claim
* ``POST   /api/conversations/{conversation_id}/inbox/disposition`` - held policy
* ``POST/DELETE /api/conversations/{conversation_id}/inbox/{event_id}/edit-lock``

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
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.engine.kernel.inbox import (
    DEFAULT_EDIT_LOCK_TTL_S,
    INBOX_LANES,
    MAX_INBOX_CONTENT_CHARS,
    DurableInbox,
    InboxEditLockedError,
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


class InboxAdmitBody(BaseModel):
    """Guide (steer the running turn) or queue (wait for a new turn)."""

    content: str = Field(max_length=MAX_INBOX_CONTENT_CHARS)
    mode: Literal["guide", "queue"] = "queue"
    request_id: str | None = Field(default=None, max_length=256)


class InboxQueueStateBody(BaseModel):
    """Auto-drain gate; a pause reason is required when disabling drain."""

    autoDrain: bool | None = None
    pauseReason: Literal["manual", "error", "stopped"] | None = None


class InboxDispositionBody(BaseModel):
    """What happens to held queue items when the active task stops."""

    action: Literal["keep", "clear"]
    pauseReason: Literal["manual", "error", "stopped"] = "stopped"


class InboxPromoteBody(BaseModel):
    """Claim the next ordered batch for one worker run."""

    target: Literal["next-turn", "next-step"] = "next-turn"
    runId: str = Field(min_length=1, max_length=256)
    busy: bool = False
    targetState: str | None = None


class InboxEditLockBody(BaseModel):
    """Advisory edit lease; auto-drain refuses while a lease is live."""

    owner: str = Field(min_length=1, max_length=256)
    ttlSeconds: float = Field(default=DEFAULT_EDIT_LOCK_TTL_S, gt=0, le=3600)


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
    if isinstance(exc, InboxEditLockedError):
        raise HTTPException(status_code=409, detail={
            "code": "inbox_edit_locked", "message": str(exc),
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


async def _inbox_state_payload(
    services: AppServices, conversation_id: str, inbox: DurableInbox,
) -> dict[str, Any]:
    state = await inbox.queue_state()
    items = await inbox.list_items()
    busy = any(_run_is_active(run) for run in _conversation_runs(services, conversation_id))
    decision = await inbox.auto_drain_decision(busy=busy)
    return {
        "conversation_id": conversation_id,
        "state": state.as_dict(),
        "items": [_item_payload(item) for item in items],
        "counts": {
            "total": len(items),
            "queued": sum(1 for item in items if item.started_run_id is None),
            "started": sum(1 for item in items if item.started_run_id is not None),
            "next-turn": sum(1 for item in items if item.lane == "next-turn"),
            "next-step": sum(1 for item in items if item.lane == "next-step"),
        },
        "busy": busy,
        "gate": {"allowed": decision.allowed, "reason": decision.reason},
        "editLocks": inbox.edit_locks(),
    }


@router.get("/api/conversations/{conversation_id}/inbox/state")
async def get_inbox_state(
    conversation_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Auto-drain gate, held queue and edit leases for one conversation."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    return await _inbox_state_payload(services, key, inbox)


@router.put("/api/conversations/{conversation_id}/inbox/state")
async def put_inbox_state(
    conversation_id: str,
    body: InboxQueueStateBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Pause/resume auto-drain durably (optionally with a display reason)."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        await inbox.set_queue_state(
            auto_drain=body.autoDrain, pause_reason=body.pauseReason,
        )
    except InboxValidationError as exc:
        _raise_http(exc)
    return await _inbox_state_payload(services, key, inbox)


@router.post("/api/conversations/{conversation_id}/inbox/admit")
async def post_inbox_admit(
    conversation_id: str,
    body: InboxAdmitBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Admit input as a guide (steer now) or a queued turn."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    from atlas.engine.prompt_admission import PromptAdmission, get_reservation_ledger

    busy = any(_run_is_active(run) for run in _conversation_runs(services, key))
    try:
        decision = await PromptAdmission(get_reservation_ledger()).admit(
            inbox, session_id=key, mode=body.mode, content=body.content,
            request_id=body.request_id, busy=busy, reserve_when_idle=False,
        )
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    if decision.action == "reject":
        raise HTTPException(status_code=422, detail={
            "code": f"prompt_admission_{decision.reason}",
            "reason": decision.reason,
            "message": f"prompt was not admitted: {decision.reason}",
        })
    return {
        "conversation_id": key,
        "mode": body.mode,
        "created": decision.created,
        "item": _item_payload(decision.item),
        "decision": decision.as_dict(),
    }


@router.post("/api/conversations/{conversation_id}/inbox/promote")
async def post_inbox_promote(
    conversation_id: str,
    body: InboxPromoteBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Claim the ordered next batch for a worker; 409 while the gate is closed."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        plan = await inbox.promote(
            target=body.target, run_id=body.runId, busy=body.busy,
            target_state=body.targetState,
        )
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    if not plan.ready:
        raise HTTPException(status_code=409, detail={
            "code": "inbox_gate_closed",
            "reason": plan.reason,
            "message": f"queue auto-drain is not ready: {plan.reason}",
        })
    return {
        "conversation_id": key,
        "target": plan.target,
        "reason": plan.reason,
        "items": [_item_payload(item) for item in plan.items],
    }


@router.post("/api/conversations/{conversation_id}/inbox/disposition")
async def post_inbox_disposition(
    conversation_id: str,
    body: InboxDispositionBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Keep (paused) or durably clear held queue items when a task stops."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        result = await inbox.disposition_held(
            action=body.action, pause_reason=body.pauseReason,
        )
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    return {"conversation_id": key, **result}


@router.post("/api/conversations/{conversation_id}/inbox/{event_id}/edit-lock")
async def post_inbox_edit_lock(
    conversation_id: str,
    event_id: str,
    body: InboxEditLockBody,
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Acquire an expiring edit lease; auto-drain is blocked while it lives."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        lease = await inbox.begin_edit(
            event_id, owner=body.owner, ttl_seconds=body.ttlSeconds,
        )
    except (InboxValidationError, InboxMutationConflictError, InboxItemNotFoundError) as exc:
        _raise_http(exc)
    return {"conversation_id": key, "lock": lease}


@router.delete("/api/conversations/{conversation_id}/inbox/{event_id}/edit-lock")
async def delete_inbox_edit_lock(
    conversation_id: str,
    event_id: str,
    services: Annotated[AppServices, Depends(get_app_services)],
    owner: str = Query(min_length=1, max_length=256),
) -> dict[str, Any]:
    """Release an edit lease; only the owner can release it."""
    key = _conversation_key(conversation_id)
    inbox = await _resolve_inbox(services, key)
    try:
        released = await inbox.end_edit(event_id, owner=owner)
    except (InboxValidationError, InboxMutationConflictError) as exc:
        _raise_http(exc)
    return {"conversation_id": key, "event_id": str(event_id), "released": released}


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
    state = await inbox.queue_state()
    busy = any(_run_is_active(run) for run in _conversation_runs(services, key))
    decision = await inbox.auto_drain_decision(busy=busy)
    return {
        "conversation_id": key,
        "lane": lane,
        "lanes": list(INBOX_LANES),
        "items": [_item_payload(item) for item in items],
        "state": state.as_dict(),
        "busy": busy,
        "gate": {"allowed": decision.allowed, "reason": decision.reason},
        "editLocks": inbox.edit_locks(),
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
