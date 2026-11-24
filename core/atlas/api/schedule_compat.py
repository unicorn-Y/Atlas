"""Read/write compatibility between the legacy scheduler and ``ScheduleEngine``.

``atlas.automation.schedule_engine.ScheduleEngine`` is the only **production**
schedule authority.  ``atlas.scheduler.AtlasScheduler`` remains importable for
embeds, tests and the one-time TOML migration, but this module no longer
resolves the process-global ``atlas.server.scheduler`` and never creates a
second write path in production (PACK-47).

* Reads are engine-first; a legacy TOML/scheduler row is a read-only fallback
  only when no engine is wired at all.
* Goal rows are written through the engine (with the goal objective recorded in
  the goal store) whenever the engine has goal dispatch wired.  The legacy
  writer is reachable only through an *explicitly injected*
  ``services.scheduler`` on an embed that has no goal-capable engine.
* ``atlas.automation.scheduling_lifecycle.start_scheduling_services`` stops and
  unbinds any legacy scheduler before the production driver starts, so the
  explicit-injection branch cannot appear in a real deployment.

The helpers return plain dicts so routes never depend on either class.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

__all__ = [
    "create_task",
    "delete_task",
    "list_tasks",
    "pause_run_task",
    "run_task_now",
    "schedule_status",
]

_GOAL_FALLBACK = "legacy_goal_row"


def _value(services: Any, name: str) -> Any:
    """Read a service either from the dataclass container or a mapping view."""
    if isinstance(services, Mapping):
        return services.get(name)
    return getattr(services, name, None)


class ScheduleCompatError(RuntimeError):
    """Neither the engine nor the legacy scheduler could serve the request."""

    def __init__(self, code: str, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code


def _engine(services: Any) -> Any:
    return _value(services, "schedule_engine")


def _legacy(services: Any) -> tuple[Any, str]:
    """An *explicitly injected* legacy scheduler, never a process-global one.

    ``atlas.server.scheduler`` used to be a second resolution seam: a request
    could write the legacy TOML store even while the engine was authoritative.
    PACK-47 removes that seam.  The only remaining legacy object is one the
    embed put on ``services`` on purpose (tests/third-party), and the
    production lifecycle unbinds it during startup.
    """
    scheduler = _value(services, "scheduler")
    if scheduler is not None:
        return scheduler, "services.scheduler"
    return None, ""


def _engine_supports_goal_rows(engine: Any) -> bool:
    """Whether the engine can own a goal row (engine dispatch + goal runner)."""
    return callable(getattr(engine, "run_goal_cycle", None)) and bool(
        getattr(engine, "has_goal_dispatch", False)
    )


def list_tasks(services: Any) -> list[dict[str, Any]]:
    """Every schedule row, engine first, legacy shape second."""
    engine = _engine(services)
    if engine is not None:
        return [dict(row) for row in engine.list()]
    scheduler, _source = _legacy(services)
    if scheduler is None or not hasattr(scheduler, "list_tasks"):
        return []
    return [dict(task.to_dict()) for task in scheduler.list_tasks()]


def schedule_status(services: Any) -> dict[str, Any]:
    """Engine status projection, or the legacy scheduler's own counters."""
    engine = _engine(services)
    if engine is not None:
        rows = list_tasks(services)
        active = sum(1 for row in rows if str(row.get("status")) == "active")
        recovery = list(getattr(engine, "recovery_report", lambda: [])())
        return {
            "source": "schedule_engine",
            "scheduler_running": True,
            "task_count": len(rows),
            "active_count": active,
            "path": str(getattr(engine, "path", "") or ""),
            "recovery_report": recovery,
            "observability": {"recovery_report": recovery},
        }
    scheduler, source = _legacy(services)
    if scheduler is None:
        return {
            "source": "unavailable", "scheduler_running": False,
            "task_count": 0, "active_count": 0, "observability": {},
        }
    snapshot = {}
    observer = getattr(scheduler, "observability_snapshot", None)
    if callable(observer):
        snapshot = observer()
    return {
        "source": source,
        "scheduler_running": bool(getattr(scheduler, "_started", False)),
        "running": bool(getattr(scheduler, "_started", False)),
        "task_count": int(getattr(scheduler, "task_count", 0) or 0),
        "active_count": int(getattr(scheduler, "task_count", 0) or 0),
        "observability": snapshot,
    }


async def _record_goal_objective(task_id: str, goal: str, engine: Any) -> None:
    """Record the objective a goal row's schedule entry only names.

    Mirrors the ``/api/goals`` create route: the schedule row is the cadence,
    the goal store is the objective.  A failed goal write rolls the schedule
    row back so the id cannot exist without its objective.
    """
    try:
        from atlas.config import DATA_ROOT
        from atlas.automation.goal_judge import goal_session_id
        from atlas.engine.session_sync import record_goal_event, set_goal

        home = DATA_ROOT / "engine"
        session_id = goal_session_id(task_id)
        await asyncio.to_thread(set_goal, home, session_id, goal)
        await asyncio.to_thread(record_goal_event, home, session_id, "goal.created", {"goal": goal})
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        try:
            engine.delete(task_id)
        except (ValueError, TypeError, KeyError, RuntimeError, OSError):
            pass
        raise ScheduleCompatError("create_failed", f"goal state write failed: {exc}", status_code=500) from exc


async def create_task(services: Any, request: dict[str, Any]) -> dict[str, Any]:
    """Create a schedule; the engine is the writer whenever it can model the row.

    A goal row needs the engine's goal dispatch; until that is wired (an embed
    that never ran the production lifespan) an explicitly injected legacy
    scheduler is the only fallback, and its absence is reported as a stable
    409 instead of silently creating a row that never runs.
    """
    task_id = str(request.get("id") or "").strip()
    message = str(request.get("message", "")).strip()
    if not task_id or not message:
        raise ScheduleCompatError("invalid_request", "id and message are required", status_code=400)
    goal = str(request.get("goal", "") or "").strip()
    engine = _engine(services)
    if engine is not None and (not goal or _engine_supports_goal_rows(engine)):
        try:
            action = str(request.get("action") or f"agent:{message}")
            if goal:
                from atlas.automation.goal_judge import GOAL_ACTION, GOAL_ACTION_PREFIX

                action = f"{GOAL_ACTION_PREFIX}{task_id}"
            created = engine.create(
                id=task_id,
                name=str(request.get("name") or task_id),
                description=str(request.get("description", "") or ""),
                trigger_type=str(request.get("trigger_type", "interval")),
                trigger_args=dict(request.get("trigger_args", {}) or {}),
                action=action,
                session_id=str(request.get("session_id", "") or ""),
            )
            if not goal:
                return created
            await _record_goal_objective(task_id, goal, engine)
            view = dict(created)
            view["action"] = GOAL_ACTION
            return view
        except ScheduleCompatError:
            raise
        except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
            raise ScheduleCompatError("create_failed", str(exc), status_code=400) from exc
    scheduler, _source = _legacy(services)
    if scheduler is None:
        if engine is not None and goal:
            raise ScheduleCompatError(
                _GOAL_FALLBACK,
                "goal schedules need an engine with goal dispatch wired (or an "
                "explicitly injected legacy scheduler for an embed)",
                status_code=409,
            )
        raise ScheduleCompatError("unavailable", "Hub scheduler unavailable", status_code=503)
    from atlas.scheduler import ScheduledTask

    try:
        task = ScheduledTask.from_dict({
            "id": task_id,
            "name": str(request.get("name", task_id)),
            "description": str(request.get("description", "")),
            "trigger_type": str(request.get("trigger_type", "interval")),
            "trigger_args": dict(request.get("trigger_args", {}) or {}),
            "action": f"agent:{message}",
            "goal": goal,
        })
        created = await scheduler.add_task(task)
        return dict(created.to_dict())
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        raise ScheduleCompatError("create_failed", str(exc), status_code=400) from exc


async def delete_task(services: Any, task_id: str) -> bool:
    """Delete one row from whichever store owns it."""
    engine = _engine(services)
    if engine is not None:
        try:
            if engine.delete(task_id):
                return True
        except (ValueError, TypeError, KeyError, RuntimeError):
            return False
    scheduler, _source = _legacy(services)
    if scheduler is None or not hasattr(scheduler, "delete_task"):
        return False
    return bool(await scheduler.delete_task(task_id))


async def run_task_now(services: Any, task_id: str) -> bool:
    """Trigger one immediate run through the same production dispatch path."""
    engine = _engine(services)
    if engine is not None:
        view = engine.get(task_id)
        if view is None:
            return False
        from atlas.automation.goal_judge import is_goal_action

        if is_goal_action(view.get("action")) and hasattr(engine, "run_goal_cycle"):
            await engine.run_goal_cycle(task_id, trigger="manual")
            return True
        payload = engine.build_payload(view, task_id=task_id, reason="manual")
        await engine.dispatch(payload)
        return True
    scheduler, _source = _legacy(services)
    if scheduler is None or not hasattr(scheduler, "run_now"):
        return False
    return bool(await scheduler.run_now(task_id))


async def pause_run_task(services: Any, run_id: str) -> bool:
    """Pause the schedule behind a ``schedule:<task_id>`` run id.

    Called when the user pauses a run that a schedule owns. Engine pause is
    preferred; a legacy scheduler is the fallback. Returns whether a row was
    paused.
    """
    prefix = "schedule:"
    if not str(run_id or "").startswith(prefix):
        return False
    task_id = str(run_id)[len(prefix):]
    engine = _engine(services)
    if engine is not None:
        if engine.get(task_id) is not None:
            engine.pause(task_id)
            return True
    scheduler, _source = _legacy(services)
    if scheduler is None or not hasattr(scheduler, "update_task"):
        return False
    from atlas.scheduler import TaskStatus

    task = await scheduler.update_task(task_id, status=TaskStatus.PAUSED)
    return task is not None
