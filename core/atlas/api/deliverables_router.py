"""Conversation deliverables REST surface (``/api/conversations/{id}/deliverables``).

A deliverable is a file the agent produced for the user. This router is the
read/register/delete seam plus the one place that hands a file to a local
application. Opening is deliberately narrow: the target must resolve to an
existing regular file inside the conversation workspace, one of its trusted
roots, or exactly match a registry row. Executable file types are refused for
``default``/``vscode`` and only allowed for Explorer-style ``reveal``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services

router = APIRouter()


class DeliverableRegisterBody(BaseModel):
    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=4096)
    title: str = Field(default="", max_length=300)
    summary: str = Field(default="", max_length=4000)
    kind: str | None = Field(default=None, max_length=32)
    run_id: str = Field(default="", max_length=200)
    presented: bool = False
    source_tool: str = Field(default="", max_length=120)


class DeliverableOpenBody(BaseModel):
    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1, max_length=4096)
    mode: str = Field(default="default", max_length=16)
    conversation_id: str = Field(default="", max_length=200)
    deliverable_id: str = Field(default="", max_length=64)


def _registry(services: AppServices) -> Any:
    from atlas.deliverables.registry import get_registry

    value = getattr(services, "deliverables", None)
    return value if value is not None else get_registry()


async def _conversation_context(
    services: AppServices, conversation_id: str,
) -> tuple[str | None, list[str], dict[str, Any] | None]:
    memory = getattr(services, "memory", None)
    if memory is None:
        return None, [], None
    getter = getattr(memory, "get_conversation", None)
    if not callable(getter):
        return None, [], None
    try:
        conversation = await getter(conversation_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return None, [], None
    if not isinstance(conversation, dict):
        return None, [], None
    workspace = str(conversation.get("workspace") or "").strip() or None
    roots: list[str] = []
    for key in ("allowed_paths", "extra_roots"):
        values = conversation.get(key)
        if isinstance(values, list):
            roots.extend(str(value) for value in values if str(value or "").strip())
    return workspace, roots, conversation


def _error(exc: Any) -> HTTPException:
    return HTTPException(
        status_code=int(getattr(exc, "status_code", 400) or 400),
        detail={"code": str(getattr(exc, "code", "deliverable_error")), "message": str(exc)},
    )


@router.get("/api/conversations/{conversation_id}/deliverables")
async def list_deliverables(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
) -> dict[str, Any]:
    registry = _registry(services)
    workspace, _roots, _row = await _conversation_context(services, conversation_id)
    items = await asyncio.to_thread(
        registry.list, conversation_id, refresh=True, workspace=workspace,
    )
    return {"conversation_id": conversation_id, "count": len(items), "deliverables": items}


@router.post("/api/conversations/{conversation_id}/deliverables")
async def register_deliverable(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
    body: DeliverableRegisterBody,
) -> dict[str, Any]:
    from atlas.deliverables.registry import DeliverableError

    registry = _registry(services)
    workspace, _roots, _row = await _conversation_context(services, conversation_id)
    try:
        record = await asyncio.to_thread(
            registry.register,
            conversation_id,
            body.path,
            run_id=body.run_id,
            title=body.title,
            summary=body.summary,
            kind=body.kind,
            source_tool=body.source_tool,
            presented=body.presented,
            workspace=workspace,
        )
    except DeliverableError as exc:
        raise _error(exc) from exc
    if not record.get("exists_on_disk"):
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": f"文件不存在: {record.get('path')}"},
        )
    if body.presented:
        from atlas.api.live_events import emit_to_conversation

        await emit_to_conversation(
            services, conversation_id, "deliverable.presented", _event_payload(record),
        )
    return record


@router.delete("/api/conversations/{conversation_id}/deliverables/{deliverable_id}")
async def delete_deliverable(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
    deliverable_id: str,
) -> dict[str, Any]:
    registry = _registry(services)
    record = registry.get(deliverable_id)
    if record is None or str(record.get("conversation_id")) != conversation_id:
        raise HTTPException(status_code=404, detail={
            "code": "not_found", "message": "交付物不存在",
        })
    return {"deleted": bool(registry.delete(deliverable_id)), "deliverable_id": deliverable_id}


@router.post("/api/deliverables/open")
async def open_deliverable(
    services: Annotated[AppServices, Depends(get_app_services)],
    body: DeliverableOpenBody,
) -> dict[str, Any]:
    from atlas.deliverables.open_in_app import DeliverableOpenError, open_in_app

    registry = _registry(services)
    conversation_id = body.conversation_id.strip()
    entry: dict[str, Any] | None = None
    if body.deliverable_id.strip():
        entry = registry.get(body.deliverable_id.strip())
        if entry is None or (
            conversation_id and str(entry.get("conversation_id")) != conversation_id
        ):
            raise HTTPException(status_code=404, detail={
                "code": "not_found", "message": "交付物不存在",
            })
        conversation_id = str(entry.get("conversation_id") or conversation_id)
    workspace: str | None = None
    trusted: list[str] = []
    if conversation_id:
        workspace, trusted, _row = await _conversation_context(services, conversation_id)
        if entry is None:
            candidate = Path(body.path).expanduser()
            if not candidate.is_absolute() and workspace:
                candidate = Path(workspace) / candidate
            resolved = str(candidate.resolve(strict=False))
            entry = next(
                (
                    row for row in registry.list(conversation_id, refresh=False)
                    if str(row.get("path")) == resolved
                ),
                None,
            )
    try:
        return await asyncio.to_thread(
            open_in_app,
            body.path,
            body.mode,
            registry_entry=entry,
            workspace=workspace,
            trusted_roots=trusted,
        )
    except DeliverableOpenError as exc:
        raise _error(exc) from exc


def _event_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "deliverable_id": record.get("deliverable_id"),
        "conversation_id": record.get("conversation_id"),
        "run_id": record.get("run_id"),
        "path": record.get("path"),
        "title": record.get("title"),
        "summary": record.get("summary"),
        "kind": record.get("kind"),
        "mime": record.get("mime"),
        "size": record.get("size"),
        "sha256": record.get("sha256"),
        "exists_on_disk": bool(record.get("exists_on_disk")),
    }
