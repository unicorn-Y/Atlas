"""Agent-team REST surface (``/api/teams``).

The coordinator owns validation and persistence; this router is a thin,
JSON-shaped seam for the Phase G multi-agent panel. Every mutation emits the
``team.updated`` desktop frame through the coordinator's installed emitter.
"""

from __future__ import annotations

import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.team.coordinator import TeamError

router = APIRouter()

_TEAM_ERRORS = (
    TeamError,
    sqlite3.Error,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)


class TeamCreateBody(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=200)
    goal: str = Field(default="", max_length=4000)
    workspace: str = Field(default="", max_length=2000)
    members: list[Any] = Field(default_factory=list, max_length=64)
    conversation_id: str = Field(default="", max_length=200)
    team_id: str | None = Field(default=None, max_length=100)


class TeamTaskBody(BaseModel):
    model_config = {"extra": "forbid"}

    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20000)
    owner: str | None = Field(default=None, max_length=120)
    depends_on: list[str] = Field(default_factory=list, max_length=64)
    task_id: str | None = Field(default=None, max_length=100)
    status: str = Field(default="pending", max_length=20)


class TeamMessageBody(BaseModel):
    model_config = {"extra": "forbid"}

    from_member: str = Field(min_length=1, max_length=120)
    to_member: str = Field(default="all", max_length=120)
    kind: str = Field(default="update", max_length=20)
    body: str = Field(min_length=1, max_length=20000)


class TeamTaskClaimBody(BaseModel):
    model_config = {"extra": "forbid"}

    owner: str = Field(min_length=1, max_length=120)


class TeamTaskResultBody(BaseModel):
    model_config = {"extra": "forbid"}

    owner: str | None = Field(default=None, max_length=120)
    result: Any = None
    artifacts: list[str] = Field(default_factory=list, max_length=128)


def _coordinator(services: AppServices) -> Any:
    from atlas.team.coordinator import get_coordinator

    value = getattr(services, "team_coordinator", None)
    return value if value is not None else get_coordinator()


def _error(exc: Any) -> HTTPException:
    return HTTPException(
        status_code=int(getattr(exc, "status_code", 400) or 400),
        detail={"code": str(getattr(exc, "code", "team_error")), "message": str(exc)},
    )


@router.post("/api/teams")
async def create_team(
    services: Annotated[AppServices, Depends(get_app_services)],
    body: TeamCreateBody,
) -> dict[str, Any]:
    coordinator = _coordinator(services)
    try:
        return coordinator.create_team(
            body.name,
            goal=body.goal,
            workspace=body.workspace,
            members=body.members,
            conversation_id=body.conversation_id,
            team_id=body.team_id,
        )
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.get("/api/teams")
async def list_teams(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    teams = _coordinator(services).list_teams()
    return {"count": len(teams), "teams": teams}


@router.get("/api/teams/{team_id}")
async def team_status(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
) -> dict[str, Any]:
    try:
        return _coordinator(services).status(team_id)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.get("/api/teams/{team_id}/tasks")
async def list_team_tasks(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
) -> dict[str, Any]:
    coordinator = _coordinator(services)
    try:
        coordinator.status(team_id)  # 404 before touching the store directly
        tasks = coordinator.store.list_tasks(team_id)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc
    return {"team_id": team_id, "count": len(tasks), "tasks": tasks}


@router.get("/api/teams/{team_id}/tasks/{task_id}")
async def get_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
) -> dict[str, Any]:
    """One task plus the derived readiness/claimability a panel renders."""
    try:
        return _coordinator(services).task_view(team_id, task_id)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks")
async def upsert_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    body: TeamTaskBody,
) -> dict[str, Any]:
    try:
        return _coordinator(services).upsert_task(
            team_id,
            body.title,
            description=body.description,
            owner=body.owner,
            depends_on=body.depends_on,
            task_id=body.task_id,
            status=body.status,
        )
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/claim")
async def claim_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
    body: TeamTaskClaimBody,
) -> dict[str, Any]:
    try:
        return _coordinator(services).claim_task(team_id, task_id, body.owner)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/complete")
async def complete_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
    body: TeamTaskResultBody,
) -> dict[str, Any]:
    try:
        return _coordinator(services).complete_task(
            team_id, task_id, owner=body.owner, result=body.result, artifacts=body.artifacts,
        )
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/fail")
async def fail_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
    body: TeamTaskResultBody,
) -> dict[str, Any]:
    error = body.result if isinstance(body.result, str) else str(body.result or "")
    try:
        return _coordinator(services).fail_task(
            team_id, task_id, owner=body.owner, error=error,
        )
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/run")
async def run_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
    body: TeamTaskClaimBody,
) -> dict[str, Any]:
    try:
        return await _coordinator(services).run_task(team_id, task_id, body.owner)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/dispatch")
async def dispatch_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
    body: TeamTaskClaimBody,
) -> dict[str, Any]:
    """Claim and run in the background; progress arrives as ``team.updated``."""
    try:
        return _coordinator(services).dispatch_task(team_id, task_id, body.owner)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/dispatch-ready")
async def dispatch_ready_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    body: TeamTaskClaimBody,
) -> dict[str, Any]:
    """Dispatch the oldest ready task; dependencies are respected server-side."""
    try:
        return _coordinator(services).dispatch_next_ready(team_id, body.owner)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.post("/api/teams/{team_id}/tasks/{task_id}/cancel")
async def cancel_team_task(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    task_id: str,
) -> dict[str, Any]:
    """Cancel a dispatched run and return its claim to the board."""
    try:
        return await _coordinator(services).cancel_task(team_id, task_id)
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc


@router.get("/api/teams/{team_id}/messages")
async def list_team_messages(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    limit: int = 100,
) -> dict[str, Any]:
    coordinator = _coordinator(services)
    try:
        coordinator.status(team_id)
        messages = coordinator.store.list_messages(team_id, limit=max(1, min(500, limit)))
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc
    return {"team_id": team_id, "count": len(messages), "messages": messages}


@router.post("/api/teams/{team_id}/messages")
async def send_team_message(
    services: Annotated[AppServices, Depends(get_app_services)],
    team_id: str,
    body: TeamMessageBody,
) -> dict[str, Any]:
    try:
        return _coordinator(services).send_message(
            team_id, body.from_member,
            to_member=body.to_member, kind=body.kind, body=body.body,
        )
    except TypeError as exc:
        raise HTTPException(status_code=400, detail={
            "code": "invalid_message", "message": str(exc),
        }) from exc
    except _TEAM_ERRORS as exc:
        raise _error(exc) from exc
