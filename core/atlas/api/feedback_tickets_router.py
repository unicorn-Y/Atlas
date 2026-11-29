"""HTTP surface for local feedback tickets.

These routes sit next to ``feedback_router`` under ``/api/feedback`` but are a
separate resource: message-level like/dislike lives at ``/api/feedback``;
issue-style tickets live at ``/api/feedback/tickets``. Storage and validation
live in :mod:`atlas.feedback.tickets`; this module only translates HTTP.

Mounting is deliberately not done here -- ``atlas.api.application`` owns the
router tuple, and the integration owner adds

    from atlas.api.feedback_tickets_router import router as feedback_tickets_router

and the router itself to that tuple.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, BackgroundTasks, HTTPException, Path, Query
from pydantic import BaseModel, Field, model_validator

from atlas.feedback import tickets

router = APIRouter(prefix="/api/feedback/tickets", tags=["feedback-tickets"])

TicketStatus = Literal[
    "open", "in_progress", "pending_confirmation", "planned", "deferred",
    "duplicate", "rejected", "resolved", "closed",
]
TicketCategory = Literal["bug", "feature", "performance", "usage"]

_T = TypeVar("_T")


class TicketCreate(BaseModel):
    """A new ticket always starts ``open``; status moves go through ``PUT``."""

    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=tickets.MAX_TITLE)
    body: str = Field(default="", max_length=tickets.MAX_BODY)
    category: TicketCategory = "bug"
    diagnostics: dict[str, Any] | None = None


class TicketUpdate(BaseModel):
    """Partial update; omitted fields are untouched, ``diagnostics: null`` clears."""

    model_config = {"extra": "forbid"}

    title: str | None = Field(default=None, max_length=tickets.MAX_TITLE)
    body: str | None = Field(default=None, max_length=tickets.MAX_BODY)
    category: TicketCategory | None = None
    status: TicketStatus | None = None
    diagnostics: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _at_least_one_field(self) -> TicketUpdate:
        if not self.model_fields_set:
            raise ValueError("至少提供一个要更新的字段")
        return self


class AttachmentAdd(BaseModel):
    """Reference a file that already exists inside ``DATA_ROOT``. No bytes travel."""

    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=4096)


class SubmitJobCreate(BaseModel):
    """A durable background submit: ticket fields plus pre-validated attachments."""

    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=tickets.MAX_TITLE)
    body: str = Field(default="", max_length=tickets.MAX_BODY)
    category: TicketCategory = "bug"
    attachments: list[str] = Field(
        default_factory=list, max_length=tickets.MAX_ATTACHMENTS
    )
    diagnostics: dict[str, Any] | None = None


class CommentCreate(BaseModel):
    """One local comment on a ticket; comments form the visible timeline."""

    model_config = {"extra": "forbid"}

    body: str = Field(min_length=1, max_length=tickets.MAX_COMMENT_BODY)
    author: str = Field(default="user", min_length=1, max_length=tickets.MAX_COMMENT_AUTHOR)


def _store() -> tickets.TicketStore:
    """Resolve the database path per request so a swapped ``DATA_ROOT`` applies."""
    return tickets.TicketStore()


def _run(action: Callable[[], _T]) -> _T:
    """Map expected store failures onto the HTTP contract."""
    try:
        return action()
    except tickets.TicketNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail={"code": "ticket-not-found", "id": exc.ticket_id}
        ) from exc
    except tickets.JobNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail={"code": "job-not-found", "id": exc.job_id}
        ) from exc
    except tickets.InvalidTicketTransitionError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "invalid-transition",
                "from": exc.current,
                "to": exc.target,
                "allowed": exc.allowed,
            },
        ) from exc
    except (tickets.InvalidTicketFieldError, tickets.InvalidAttachmentError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("")
async def list_tickets(
    status: TicketStatus | None = Query(default=None),
    category: TicketCategory | None = Query(default=None),
    q: str | None = Query(default=None, max_length=tickets.MAX_QUERY),
    limit: int = Query(default=tickets.DEFAULT_LIST_LIMIT, ge=1, le=tickets.MAX_LIST_LIMIT),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Newest first. ``count`` is the total matching row count before pagination."""
    return _run(
        lambda: _store().list_tickets(
            status=status, category=category, query=q, limit=limit, offset=offset
        )
    )


@router.post("", status_code=201)
async def create_ticket(payload: TicketCreate) -> dict[str, Any]:
    return _run(
        lambda: _store().create_ticket(
            title=payload.title,
            body=payload.body,
            category=payload.category,
            diagnostics=payload.diagnostics,
        )
    )


async def _run_submit_job(job_id: str) -> None:
    """Background task executing one durable submit job off the event loop."""
    await asyncio.to_thread(tickets.TicketStore().process_submit_job, job_id)


@router.post("/jobs", status_code=202)
async def create_submit_job(
    payload: SubmitJobCreate,
    background: BackgroundTasks,
) -> dict[str, Any]:
    """Queue a recoverable ticket submission (SQLite state machine).

    The response is the queued job; the ticket row appears only after the
    background runner advances. A client polls ``GET …/jobs/{id}`` for
    phase/progress and can cancel before the ticket is created.
    """
    job = _run(
        lambda: _store().create_submit_job(
            title=payload.title,
            body=payload.body,
            category=payload.category,
            attachment_paths=payload.attachments,
            diagnostics=payload.diagnostics,
        )
    )
    background.add_task(_run_submit_job, job["id"])
    return job


@router.get("/jobs")
async def list_submit_jobs(
    phase: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=tickets.MAX_SUBMIT_JOBS),
) -> dict[str, Any]:
    """Recent submission jobs, newest first; filter by phase when given."""
    return _run(lambda: _store().list_submit_jobs(phase=phase, limit=limit))


@router.post("/jobs/resume")
async def resume_submit_jobs(
    limit: int = Query(default=20, ge=1, le=tickets.MAX_SUBMIT_JOBS),
) -> dict[str, Any]:
    """Continue jobs left non-terminal by a crash or restart."""
    def resume() -> list[dict[str, Any]]:
        return _store().resume_submit_jobs(limit=limit)

    resumed = await asyncio.to_thread(resume)
    return {"resumed": resumed, "count": len(resumed)}


@router.get("/jobs/{job_id}")
async def get_submit_job(
    job_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    return _run(lambda: _store().get_submit_job(job_id))


@router.post("/jobs/{job_id}/cancel")
async def cancel_submit_job(
    job_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    return _run(lambda: _store().cancel_submit_job(job_id))


@router.get("/{ticket_id}")
async def get_ticket(
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    return _run(lambda: _store().get_ticket(ticket_id))


@router.put("/{ticket_id}")
async def update_ticket(
    payload: TicketUpdate,
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    """Field edits plus a validated status move (``409`` when not allowed)."""
    changes = payload.model_dump(exclude_unset=True)
    return _run(lambda: _store().update_ticket(ticket_id, changes))


@router.delete("/{ticket_id}")
async def delete_ticket(
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    """Hard delete of a local record; the response is the ticket that was removed."""
    return _run(lambda: _store().delete_ticket(ticket_id))


@router.post("/{ticket_id}/attachments")
async def add_attachment(
    payload: AttachmentAdd,
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    """Record an existing DATA_ROOT-local file path; nothing is uploaded or copied."""
    return _run(lambda: _store().add_attachment(ticket_id, payload.path))


@router.delete("/{ticket_id}/attachments")
async def remove_attachment(
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    path: str = Query(min_length=1, max_length=4096),
) -> dict[str, Any]:
    """Remove one path reference; the file on disk is never deleted."""
    return _run(lambda: _store().remove_attachment(ticket_id, path))


@router.get("/{ticket_id}/comments")
async def list_comments(
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    """Comments in creation order; the UI renders ticket creation/status around them."""
    return _run(lambda: _store().list_comments(ticket_id))


@router.post("/{ticket_id}/comments", status_code=201)
async def add_comment(
    payload: CommentCreate,
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
) -> dict[str, Any]:
    """Append one local comment; it also appears in ``GET …/events``."""
    return _run(
        lambda: _store().add_comment(ticket_id, payload.body, author=payload.author)
    )


@router.get("/{ticket_id}/events")
async def list_events(
    ticket_id: str = Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    limit: int = Query(default=tickets.MAX_EVENTS, ge=1, le=tickets.MAX_EVENTS),
) -> dict[str, Any]:
    """Durable creation/status/attachment/diagnostics/comment timeline."""
    return _run(lambda: _store().list_events(ticket_id, limit=limit))
