"""Schedules and standing goals surface (``/api/schedules, /api/goals``).

Wave 6 moved the schedule engine out of the HTTP layer; Wave 7 wired these
handlers to it; Wave 8 removes the legacy APScheduler from the request path.
All requests keep their old field names and every response is still
``ScheduledTask.to_dict()``-shaped, but the authority is
``services.schedule_engine`` through :class:`atlas.api.schedules_router.ScheduleFacade`.
Rows that only exist in the legacy TOML store stay visible and are imported into
the engine on the first write, so the page does not go blank on upgrade.

An app that never ran the server lifespan (an embed/test harness) has no engine;
that single case is handled by :func:`_legacy_embed_fallback`, which still logs a
warning on every request so a real deployment cannot hide behind it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.schedules_router import (
    GOAL_ACTION_PREFIX,
    LegacyMigrationError,
    ScheduleConflictError,
    ScheduleFacade,
    ScheduleNotFoundError,
    ScheduleRuntimeError,
    ScheduleValidationError,
)

log = logging.getLogger(__name__)

router = APIRouter()

#: Trigger kinds the schedule surface accepts (validated locally so this module
#: does not import the legacy APScheduler-backed ``atlas.scheduler`` package).
_TRIGGER_TYPES = ("cron", "interval", "date", "event")


def _trigger_type(value: str) -> str:
    text = str(value or "").strip()
    if text not in _TRIGGER_TYPES:
        raise ValueError(f"invalid trigger_type: {value!r}")
    return text


def _server() -> Any:
    """Late-bound atlas.server: its module globals stay the seam tests patch
    and the scheduler-callback helpers keep living beside their callers."""
    import atlas.server

    return atlas.server


def _facade(services: AppServices) -> ScheduleFacade:
    facade = ScheduleFacade.from_services(services)
    if facade.engine is None and facade.legacy is None:
        facade.legacy = _legacy_embed_fallback(services)
    return facade


def _legacy_embed_fallback(services: AppServices) -> Any:
    """Deprecated bridge for an app that never ran the server lifespan.

    The production app always wires ``services.schedule_engine`` before the
    first request, and the PACK-47 lifecycle stops/unbinds any legacy
    scheduler during startup.  Only an embed/test app without that lifespan can
    get here; it keeps its pre-Wave-8 behavior by using a scheduler the embed
    supplied *explicitly* on ``services``.  The process-global
    ``atlas.server.scheduler`` is deliberately no longer a resolution seam:
    that was the second write path production could silently fall back to.
    Every use logs a warning so the remaining embed is visible in real logs.
    """
    scheduler = getattr(services, "scheduler", None)
    if scheduler is None:
        # A production lifespan holds the legacy start gate (PACK-47); only an
        # embed that never ran it may resolve the process-global, and even then
        # every request logs the warning below.
        try:
            from atlas.scheduler import legacy_scheduler_start_retired

            gated = legacy_scheduler_start_retired()
        except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
            gated = True  # fail closed: no global write seam without the gate module
        if not gated:
            try:
                scheduler = getattr(_server(), "scheduler", None)
            except (ImportError, OSError, RuntimeError):  # a bare embed may not import atlas.server
                return None
    if scheduler is not None:
        log.warning(
            "schedules.legacy_embed_fallback: services.schedule_engine is unwired; "
            "using the embed's explicitly injected AtlasScheduler"
        )
    return scheduler


def _http_problem(exc: Exception) -> HTTPException:
    if isinstance(exc, ScheduleNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ScheduleConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ScheduleValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, ScheduleRuntimeError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, LegacyMigrationError):
        # A legacy callback:/event row has no ScheduleEngine equivalent; the
        # request is valid but not representable (422), not a server fault.
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


class ScheduleCreateRequest(BaseModel):
    id: str
    name: str
    description: str = ""
    trigger_type: str = "cron"  # cron | interval | date
    trigger_args: dict[str, Any] = {}
    action: str  # "agent:<message>"
    tags: list[str] = []
    max_runs: int | None = Field(default=None, ge=1)


class ScheduleUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    trigger_type: str | None = None
    trigger_args: dict[str, Any] | None = None
    action: str | None = None
    status: str | None = None  # "active" | "paused"
    tags: list[str] | None = None
    max_runs: int | None = Field(default=None, ge=1)


class GoalCreateRequest(BaseModel):
    id: str
    name: str
    goal: str
    description: str = ""
    trigger_type: str = "cron"
    trigger_args: dict[str, Any] = {}
    tags: list[str] = []
    max_runs: int | None = Field(default=None, ge=1)


async def _goal_payload(task: Any) -> dict[str, Any]:
    """Shared goal view for engine-backed dicts and legacy task objects."""
    if isinstance(task, dict):
        task_id = str(task.get("id") or "")
        result = dict(task)
    else:
        # Duck-typed ScheduledTask (tests use simple task shims too).
        await _server()._ensure_goal_migrated(task)
        task_id = str(getattr(task, "id", "") or "")
        result = task.to_dict()
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import goal_state

    state = await asyncio.to_thread(
        goal_state, DATA_ROOT / "engine", _server()._goal_session_id(task_id),
    )
    result["goal"] = str((state or {}).get("goal") or "")
    result["goal_session_id"] = _server()._goal_session_id(task_id)
    result["goal_status"] = (state or {}).get("status", "cleared")
    progress = {}
    if state:
        from atlas.engine.goals import MAX_PLAN_ATTEMPTS, GoalState

        subgoals = state.get("subgoals", [])
        completed = [i for i in state.get("completed_subgoals", []) if isinstance(i, int)]
        plan_attempts = int(state.get("plan_attempts", 0) or 0)
        # Reuse GoalState.needs_plan so the gate cannot drift between the engine
        # and the UI. A malformed row must degrade to "no gate", never raise.
        try:
            needs_plan = GoalState.from_json(json.dumps(state)).needs_plan()
        except (KeyError, TypeError, ValueError, AttributeError):  # a corrupt row must not break /api/schedules
            needs_plan = False
        progress = {
            "turns_used": state.get("turns_used", 0),
            "max_turns": state.get("max_turns", 20),
            "subgoals": subgoals,
            "completed_subgoals": completed,
            "completed_count": len([i for i in completed if 0 < i <= len(subgoals)]),
            # Plan-gate surface: the UI needs to tell "still planning" apart from
            # "executing", which the old payload could not express.
            "decomposition_required": bool(state.get("decomposition_required", True)),
            "needs_plan": needs_plan,
            "plan_attempts": plan_attempts,
            "max_plan_attempts": MAX_PLAN_ATTEMPTS,
            "last_verdict": state.get("last_verdict"),
            "last_reason": state.get("last_reason"),
            "paused_reason": state.get("paused_reason"),
            "last_evaluation": {
                "verdict": state.get("last_verdict"),
                "reason": state.get("last_reason"),
            },
        }
    result["goal_progress"] = progress
    return result


def _is_legacy_task(task: Any) -> bool:
    """True for the legacy ScheduledTask shape (including duck-typed shims)."""
    return not isinstance(task, dict) and hasattr(task, "to_dict") and hasattr(task, "id")


def _is_goal(facade: ScheduleFacade, task_id: str, view: dict[str, Any]) -> bool:
    if view.get("action") == "goal":
        return True
    legacy = facade.legacy_task(task_id)
    if legacy is None:
        return False
    if isinstance(legacy, dict):
        action = str(legacy.get("action") or "")
        return action == "goal" or action.startswith(GOAL_ACTION_PREFIX)
    return bool(legacy.action == "goal" or getattr(legacy, "legacy_goal", ""))


async def _goal_source(
    facade: ScheduleFacade, goal_id: str,
) -> tuple[dict[str, Any], Any] | None:
    """Resolve a goal's view plus the object used for legacy migration."""
    view = facade.get(goal_id)
    if view is None or not _is_goal(facade, goal_id, view):
        return None
    legacy = facade.legacy_task(goal_id)
    if legacy is not None and facade._engine_view(goal_id) is None:
        return view, legacy
    return view, view


@router.get("/api/schedules")
async def list_schedules(
    services: Annotated[AppServices, Depends(get_app_services)],
    status: str | None = Query(None),
    tag: str | None = Query(None),
) -> dict[str, Any]:
    """Return all scheduled tasks (engine + legacy-only rows)."""
    facade = _facade(services)
    try:
        tasks = facade.merged_list(status=status, tag=tag)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "count": len(tasks),
        "active_count": facade.active_count(),
        "tasks": tasks,
    }


@router.get("/api/schedules/{task_id}")
async def get_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str,
) -> dict[str, Any]:
    """Return a single scheduled task."""
    task = _facade(services).get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return task


@router.post("/api/schedules/{task_id}/pause")
async def pause_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str,
) -> dict[str, Any]:
    try:
        task = await _facade(services).pause(task_id)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    if task is None:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return task


@router.post("/api/schedules/{task_id}/resume")
async def resume_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str,
) -> dict[str, Any]:
    try:
        task = await _facade(services).resume(task_id)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    if task is None:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return task


@router.post("/api/schedules")
async def create_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: ScheduleCreateRequest,
) -> dict[str, Any]:
    """Create a new scheduled task in the Wave 6 engine."""
    try:
        return await _facade(services).create(
            id=req.id,
            name=req.name,
            description=req.description,
            trigger_type=req.trigger_type,
            trigger_args=req.trigger_args,
            action=req.action,
            tags=req.tags,
            max_runs=req.max_runs,
        )
    except (ScheduleValidationError, ScheduleConflictError) as exc:
        raise _http_problem(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/api/schedules/{task_id}")
async def update_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str, req: ScheduleUpdateRequest,
) -> dict[str, Any]:
    """Update an existing scheduled task."""
    kwargs: dict[str, Any] = {}
    if req.name is not None:
        kwargs["name"] = req.name
    if req.description is not None:
        kwargs["description"] = req.description
    if req.trigger_type is not None:
        try:
            kwargs["trigger_type"] = _trigger_type(req.trigger_type)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid trigger_type") from exc
    if req.trigger_args is not None:
        kwargs["trigger_args"] = req.trigger_args
    if req.action is not None:
        kwargs["action"] = req.action
    if req.status is not None:
        kwargs["status"] = req.status
    if req.tags is not None:
        kwargs["tags"] = req.tags
    if req.max_runs is not None:
        kwargs["max_runs"] = req.max_runs

    try:
        result = await _facade(services).update(task_id, **kwargs)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return result


@router.delete("/api/schedules/{task_id}")
async def delete_schedule(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str,
) -> dict[str, str]:
    """Delete a scheduled task."""
    ok = await _facade(services).delete(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return {"status": "ok", "task_id": task_id}


@router.post("/api/schedules/{task_id}/run")
async def run_schedule_now(
    services: Annotated[AppServices, Depends(get_app_services)],
    task_id: str,
) -> dict[str, str]:
    """Manually trigger a scheduled task immediately (engine tick path)."""
    try:
        ok = await _facade(services).run_now(task_id)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"Scheduled task not found: {task_id}")
    return {"status": "ok", "task_id": task_id}


@router.get("/api/goals")
async def list_goals(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    facade = _facade(services)
    payload = [await _goal_payload(task) for task in facade.goal_tasks()]
    return {"count": len(payload), "goals": payload}


@router.post("/api/goals", status_code=201)
async def create_goal(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: GoalCreateRequest,
) -> dict[str, Any]:
    facade = _facade(services)
    goal = req.goal.strip()
    if not goal:
        raise HTTPException(status_code=422, detail="Goal must not be empty")
    try:
        trigger_type = _trigger_type(req.trigger_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid trigger_type") from exc
    try:
        await facade.create(
            id=req.id,
            name=req.name,
            description=req.description,
            trigger_type=trigger_type,
            trigger_args=req.trigger_args,
            action="goal",
            tags=req.tags,
            max_runs=req.max_runs,
        )
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import record_goal_event, set_goal
    try:
        await asyncio.to_thread(set_goal, DATA_ROOT / "engine", _server()._goal_session_id(req.id), goal)
        await asyncio.to_thread(record_goal_event, DATA_ROOT / "engine", _server()._goal_session_id(req.id),
                                "goal.created", {"goal": goal})
    except Exception:
        await facade.delete(req.id)
        raise
    view = facade.get(req.id)
    return await _goal_payload(view if view is not None else {
        "id": req.id, "name": req.name, "description": req.description,
        "trigger_type": trigger_type, "trigger_args": req.trigger_args,
        "action": "goal", "status": "active", "tags": req.tags,
    })


@router.get("/api/goals/{goal_id}")
async def get_goal(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str,
) -> dict[str, Any]:
    source = await _goal_source(_facade(services), goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Scheduled goal not found")
    payload, task = source
    return await _goal_payload(task)


@router.put("/api/goals/{goal_id}")
async def update_goal(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Scheduled goal not found")
    _payload, task = source
    if _is_legacy_task(task):
        await _server()._ensure_goal_migrated(task)
    allowed = {key: req[key] for key in ("name", "description", "trigger_args", "tags", "max_runs") if key in req}
    if "trigger_type" in req:
        try:
            allowed["trigger_type"] = _trigger_type(req["trigger_type"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid trigger_type") from exc
    if "goal" in req:
        value = req["goal"]
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=422, detail="goal must not be empty")
        from atlas.config import DATA_ROOT
        from atlas.engine.session_sync import record_goal_event, set_goal
        await asyncio.to_thread(set_goal, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), value)
        await asyncio.to_thread(record_goal_event, DATA_ROOT / "engine", _server()._goal_session_id(goal_id),
                                "goal.replaced", {"goal": value})
    try:
        updated = await facade.update(goal_id, **allowed)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Scheduled goal not found: {goal_id}")
    return await _goal_payload(updated)


@router.post("/api/goals/{goal_id}/pause")
async def pause_goal(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str,
) -> dict[str, Any]:
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Scheduled goal not found")
    _payload, task = source
    if _is_legacy_task(task):
        await _server()._ensure_goal_migrated(task)
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import mutate_goal, record_goal_event
    await asyncio.to_thread(mutate_goal, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "pause")
    await asyncio.to_thread(record_goal_event, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "goal.paused")
    # The old endpoint paused the goal state only; the schedule row stays active
    # so a resume can continue the same cadence. Preserve that contract.
    return await _goal_payload(task)


@router.post("/api/goals/{goal_id}/resume")
async def resume_goal(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str,
) -> dict[str, Any]:
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Scheduled goal not found")
    _payload, task = source
    if _is_legacy_task(task):
        await _server()._ensure_goal_migrated(task)
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import mutate_goal, record_goal_event
    await asyncio.to_thread(mutate_goal, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "resume")
    await asyncio.to_thread(record_goal_event, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "goal.resumed")
    # Goal state is the authority; the schedule row's status is independent.
    return await _goal_payload(task)


@router.delete("/api/goals/{goal_id}")
async def clear_goal_route(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str,
) -> dict[str, str]:
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Scheduled goal not found")
    _payload, task = source
    if _is_legacy_task(task):
        await _server()._ensure_goal_migrated(task)
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import mutate_goal, record_goal_event
    await asyncio.to_thread(mutate_goal, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "clear")
    await asyncio.to_thread(record_goal_event, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "goal.cleared")
    await facade.delete(goal_id)
    return {"status": "cleared", "goal_id": goal_id}


@router.get("/api/goals/{goal_id}/trace")
async def get_goal_trace(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str, run_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Return canonical engine state; Atlas no longer stores a second goal event trace."""
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"Scheduled goal not found: {goal_id}")
    _payload, task = source
    payload = await _goal_payload(task)
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import goal_events
    events = await asyncio.to_thread(
        goal_events, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), run_id,
    )
    return {"goal_id": goal_id, "status": payload["goal_status"],
            "state": payload["goal_progress"], "events": events}


@router.post("/api/goals/{goal_id}/run")
async def run_goal_now(
    services: Annotated[AppServices, Depends(get_app_services)],
    goal_id: str,
) -> dict[str, str]:
    facade = _facade(services)
    source = await _goal_source(facade, goal_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"Scheduled goal not found: {goal_id}")
    _payload, task = source
    if _is_legacy_task(task):
        await _server()._ensure_goal_migrated(task)
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import goal_state, mutate_goal
    state = await asyncio.to_thread(
        goal_state, DATA_ROOT / "engine", _server()._goal_session_id(goal_id),
    )
    if state and state.get("status") == "paused":
        await asyncio.to_thread(
            mutate_goal, DATA_ROOT / "engine", _server()._goal_session_id(goal_id), "resume",
        )
    try:
        await facade.run_now(goal_id)
    except Exception as exc:  # noqa: BLE001 - mapped below
        raise _http_problem(exc) from exc
    return {"status": "ok", "goal_id": goal_id}
