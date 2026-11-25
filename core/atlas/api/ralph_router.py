"""``/api/ralph`` — durable Ralph long-task lifecycle (PACK-19).

This router is the HTTP face of :class:`atlas.ralph.controller.RalphController`.
It never invents state: every endpoint delegates to the injected process
controller, which persists each round atomically under ``DATA_ROOT/ralph``
unless a different controller was installed with
:func:`atlas.ralph.set_controller`.

Mounting is the integrator's job (``application.py`` includes this router); the
module exposes ``router`` only, with no import-time side effects beyond building
the ``APIRouter``.

Endpoints
---------
``POST /api/ralph/tasks``                    create (and by default run) a task
``GET  /api/ralph/tasks``                    list, optional ``?status=``
``GET  /api/ralph/tasks/{task_id}``          one task
``POST /api/ralph/tasks/{task_id}/run``      drive rounds to rest (bounded)
``POST /api/ralph/tasks/{task_id}/resume``   append budget, optionally continue
``POST /api/ralph/tasks/{task_id}/pause``    pause between rounds
``POST /api/ralph/tasks/{task_id}/cancel``   terminal cancel
``POST /api/ralph/tasks/{task_id}/complete`` terminal manual completion

Status mapping: unknown task 404, illegal transition 409, invalid definition 400,
no runner configured 503, store failure 500.  Error bodies are
``{"detail": {"code": ..., "message": ...}}``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.ralph import (
    DEFAULT_MAX_ITERATIONS,
    RalphError,
    RalphNotFoundError,
    RalphRunnerUnavailableError,
    RalphStoreError,
    RalphTransitionError,
    RalphValidationError,
    get_controller,
)
from atlas.ralph.state import (
    MAX_ITERATIONS_LIMIT,
    MAX_OBJECTIVE_CHARS,
    MAX_PROMISE_CHARS,
    MAX_TASK_ID_CHARS,
)

router = APIRouter(prefix="/api/ralph", tags=["ralph"])


class RalphStartPayload(BaseModel):
    """Create a durable task."""

    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)
    completion_promise: str = Field(default="", max_length=MAX_PROMISE_CHARS)
    max_iterations: int = Field(default=DEFAULT_MAX_ITERATIONS, ge=1, le=MAX_ITERATIONS_LIMIT)
    max_tokens: int | None = Field(default=None, ge=0)
    max_duration_seconds: float | None = Field(default=None, ge=0)
    task_id: str | None = Field(default=None, max_length=MAX_TASK_ID_CHARS)
    metadata: dict[str, Any] | None = None
    run: bool = True


class RalphResumePayload(BaseModel):
    """Append budget and (by default) continue the task."""

    additional_tokens: int | None = Field(default=None, ge=0)
    additional_duration_seconds: float | None = Field(default=None, ge=0)
    additional_iterations: int | None = Field(default=None, ge=0)
    reason: str = Field(default="", max_length=2_000)
    run: bool = True


class RalphRunPayload(BaseModel):
    """Advance a ``running`` task without changing its budget."""

    max_rounds: int | None = Field(default=None, ge=1, le=MAX_ITERATIONS_LIMIT)


class RalphControlPayload(BaseModel):
    """Shared body for pause/cancel/complete."""

    reason: str = Field(default="", max_length=2_000)
    summary: str = Field(default="", max_length=20_000)


_STATUS_BY_ERROR: tuple[tuple[type[RalphError], int], ...] = (
    (RalphNotFoundError, 404),
    (RalphRunnerUnavailableError, 503),
    (RalphTransitionError, 409),
    (RalphValidationError, 400),
    (RalphStoreError, 500),
)


def _translate(exc: RalphError) -> HTTPException:
    """Map one controller failure onto its HTTP status and stable code."""
    for error_type, status_code in _STATUS_BY_ERROR:
        if isinstance(exc, error_type):
            return HTTPException(
                status_code=status_code,
                detail={"code": exc.code, "message": str(exc)},
            )
    return HTTPException(
        status_code=500, detail={"code": exc.code, "message": str(exc)})


@router.post("/tasks", status_code=201)
async def create_ralph_task(payload: RalphStartPayload) -> dict[str, Any]:
    """Create a task; ``run=true`` (the default) drives it until it rests."""
    try:
        task = await get_controller().start(
            payload.objective,
            completion_promise=payload.completion_promise,
            max_iterations=payload.max_iterations,
            max_tokens=payload.max_tokens,
            max_duration_seconds=payload.max_duration_seconds,
            task_id=payload.task_id,
            metadata=payload.metadata,
            run=payload.run,
        )
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.get("/tasks")
async def list_ralph_tasks(
    status: str | None = Query(default=None, description="Optional status filter"),
) -> dict[str, Any]:
    """List every task this process knows, most recently updated first."""
    try:
        tasks = get_controller().list(status=status)
    except RalphError as exc:
        raise _translate(exc) from exc
    return {"count": len(tasks), "tasks": [task.to_view() for task in tasks]}


@router.get("/tasks/{task_id}")
async def get_ralph_task(task_id: str) -> dict[str, Any]:
    """Return one task, including budgets, counters, and the recent reports."""
    try:
        task = get_controller().status(task_id)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.post("/tasks/{task_id}/run")
async def run_ralph_task(
    task_id: str,
    payload: RalphRunPayload | None = None,
) -> dict[str, Any]:
    """Tick a running task until it leaves ``running`` or the round bound is hit."""
    max_rounds = payload.max_rounds if payload is not None else None
    try:
        task = await get_controller().run_to_rest(task_id, max_rounds=max_rounds)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.post("/tasks/{task_id}/resume")
async def resume_ralph_task(
    task_id: str,
    payload: RalphResumePayload | None = None,
) -> dict[str, Any]:
    """Append budget to a paused task and, by default, continue it."""
    body = payload or RalphResumePayload()
    controller = get_controller()
    try:
        task = await controller.resume(
            task_id,
            additional_tokens=body.additional_tokens,
            additional_duration_seconds=body.additional_duration_seconds,
            additional_iterations=body.additional_iterations,
            reason=body.reason,
        )
        if body.run:
            task = await controller.run_to_rest(task.id)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.post("/tasks/{task_id}/pause")
async def pause_ralph_task(
    task_id: str,
    payload: RalphControlPayload | None = None,
) -> dict[str, Any]:
    """Pause a running task (idempotent while already paused)."""
    body = payload or RalphControlPayload()
    try:
        task = await get_controller().pause(task_id, reason=body.reason)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.post("/tasks/{task_id}/cancel")
async def cancel_ralph_task(
    task_id: str,
    payload: RalphControlPayload | None = None,
) -> dict[str, Any]:
    """Cancel an active task; cancelling a cancelled task is a no-op."""
    body = payload or RalphControlPayload()
    try:
        task = await get_controller().cancel(task_id, reason=body.reason)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()


@router.post("/tasks/{task_id}/complete")
async def complete_ralph_task(
    task_id: str,
    payload: RalphControlPayload | None = None,
) -> dict[str, Any]:
    """Manually complete an active task; completing a completed task is a no-op."""
    body = payload or RalphControlPayload()
    try:
        task = await get_controller().complete(task_id, summary=body.summary)
    except RalphError as exc:
        raise _translate(exc) from exc
    return task.to_view()
