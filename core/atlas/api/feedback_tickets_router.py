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

from collections.abc import Callable
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field, model_validator

from atlas.feedback import tickets

router = APIRouter(prefix="/api/feedback/tickets", tags=["feedback-tickets"])

TicketStatus = Literal["open", "in_progress", "resolved", "closed"]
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
