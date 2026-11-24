"""Read-only compatibility for the legacy ``schedules.toml`` (Wave 8 / W8-3).

``/api/schedules`` and ``/api/goals`` used to fall back to the APScheduler
:class:`atlas.scheduler.AtlasScheduler` for rows that only existed in
``data/schedules.toml``.  That fallback is gone: the route authority is
:class:`atlas.automation.schedule_engine.ScheduleEngine`.  This module keeps the
rows themselves **readable** without importing ``atlas.scheduler`` (or
APScheduler):

* :func:`read_legacy_tasks` parses the TOML with ``tomllib`` and returns
  frozen-DTO-shaped views, so the API keeps its exact field set.
* :func:`migrate_legacy_task` imports one row into the engine on first write
  (pause / resume / update / run / delete).  Conversion reuses the Wave 4
  helpers in :mod:`atlas.automation.migrate` (cron day-of-week offset,
  interval summation), so the two migration paths cannot drift.
* An imported id is recorded in ``schedules.toml.migrated`` (JSON list, written
  atomically).  The reader skips those ids, which is what stops a deleted row
  from resurrecting on the next list.

Imported rows keep their recorded ``active``/``paused`` status so a migration
does not silently stop a working schedule (the legacy scheduler defaults off,
``atlas.config.AtlasConfig.scheduler_enabled``).  To make a double fire
impossible when an operator *has* opted into the legacy scheduler, the imported
row is flipped to ``status = "paused"`` **in schedules.toml itself** through the
Wave 4 :func:`atlas.automation.migrate._pause_imported_tasks` line rewriter
(everything else in the file is preserved byte for byte) and the id is recorded
in ``schedules.toml.migrated`` so this reader never offers it again.
"""

from __future__ import annotations

import contextlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text
from atlas.automation import migrate as legacy_migrate
from atlas.automation.file_lock import advisory_lock

__all__ = [
    "LegacyActionError",
    "LegacyMigrationError",
    "LegacySchedule",
    "LegacyTriggerError",
    "default_legacy_schedules_path",
    "mark_migrated",
    "migrate_goal_state",
    "migrate_legacy_task",
    "migrated_ids",
    "read_legacy_tasks",
]

MIGRATED_SUFFIX = ".migrated"


class LegacyMigrationError(RuntimeError):
    """A legacy row cannot be represented by the ScheduleEngine."""


class LegacyTriggerError(LegacyMigrationError):
    """The legacy trigger type has no ScheduleEngine equivalent."""


class LegacyActionError(LegacyMigrationError):
    """The legacy action (for example ``callback:``) cannot be scheduled."""


def default_legacy_schedules_path() -> Path:
    """``data/schedules.toml`` — the same file the legacy scheduler wrote."""
    return legacy_migrate.default_legacy_path()


def migrated_marker_path(path: Path) -> Path:
    return path.with_name(path.name + MIGRATED_SUFFIX)


def migrated_ids(path: Path) -> set[str]:
    marker = migrated_marker_path(path)
    try:
        raw = marker.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return set()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {str(item) for item in parsed if str(item).strip()}


def mark_migrated(path: Path, task_id: str) -> set[str]:
    """Record *task_id* as imported; returns the full imported-id set."""
    marker = migrated_marker_path(path)
    with advisory_lock(marker, timeout=10.0):
        ids = migrated_ids(path)
        ids.add(str(task_id))
        atomic_write_text(
            marker,
            json.dumps(sorted(ids), ensure_ascii=False, indent=2) + "\n",
            create_parents=True,
        )
        return ids


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return value if isinstance(value, str) else str(value)


def _integer(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_value(raw: Any, key: str, fallback: Any) -> Any:
    serialized = raw.get(f"{key}_json")
    if isinstance(serialized, str) and serialized.strip():
        try:
            return json.loads(serialized)
        except (TypeError, ValueError):
            return fallback
    return raw.get(key, fallback)


@dataclass(frozen=True)
class LegacySchedule:
    """One ``[tasks.<id>]`` row, in the frozen ``/api/schedules`` DTO shape."""

    id: str
    name: str
    description: str = ""
    trigger_type: str = "cron"
    trigger_args: dict[str, Any] = field(default_factory=dict)
    action: str = ""
    status: str = "paused"
    tags: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    last_run_at: str = ""
    next_run_at: str = ""
    run_count: int = 0
    runs: list[dict[str, Any]] = field(default_factory=list)
    goal: str = ""
    goal_status: str = ""
    goal_reason: str = ""

    def to_view(self) -> dict[str, Any]:
        """Exactly the ``ScheduledTask.to_dict`` field set (extra state excluded)."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "trigger_type": self.trigger_type,
            "trigger_args": dict(self.trigger_args),
            "action": self.action,
            "status": self.status,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_run_at": self.last_run_at,
            "next_run_at": self.next_run_at,
            "run_count": self.run_count,
            "runs": [dict(item) for item in self.runs],
        }


def _parse_task(task_id: str, raw: Mapping[str, Any]) -> LegacySchedule | None:
    if not isinstance(raw, Mapping):
        return None
    trigger_args = _json_value(raw, "trigger_args", {})
    if not isinstance(trigger_args, dict):
        trigger_args = {}
    runs = _json_value(raw, "runs", [])
    if not isinstance(runs, list):
        runs = []
    tags = raw.get("tags")
    if not isinstance(tags, list):
        tags = []
    progress = _json_value(raw, "goal_progress", {})
    evaluation = progress.get("last_evaluation") if isinstance(progress, dict) else None
    return LegacySchedule(
        id=task_id,
        name=_text(raw.get("name"), task_id),
        description=_text(raw.get("description")),
        trigger_type=_text(raw.get("trigger_type"), "cron").strip().lower() or "cron",
        trigger_args={str(key): value for key, value in trigger_args.items()},
        action=_text(raw.get("action")),
        status=_text(raw.get("status"), "paused").strip().lower() or "paused",
        tags=[str(item) for item in tags],
        created_at=_text(raw.get("created_at")),
        updated_at=_text(raw.get("updated_at")),
        last_run_at=_text(raw.get("last_run_at")),
        next_run_at=_text(raw.get("next_run_at")),
        run_count=_integer(raw.get("run_count")),
        runs=[item for item in runs if isinstance(item, dict)],
        goal=_text(raw.get("goal")),
        goal_status=_text(raw.get("goal_status")),
        goal_reason=(
            _text(evaluation.get("reason")) if isinstance(evaluation, dict) else ""
        ),
    )


def read_legacy_tasks(
    path: str | Path | None = None, *, include_migrated: bool = False
) -> list[LegacySchedule]:
    """Every un-migrated ``[tasks.<id>]`` row; empty when the file is absent."""
    target = Path(path) if path is not None else default_legacy_schedules_path()
    if not target.is_file():
        return []
    try:
        document = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    tasks = document.get("tasks")
    if not isinstance(tasks, dict):
        return []
    skip = set() if include_migrated else migrated_ids(target)
    result: list[LegacySchedule] = []
    for task_id, raw in tasks.items():
        if str(task_id) in skip:
            continue
        parsed = _parse_task(str(task_id), raw)
        if parsed is not None:
            result.append(parsed)
    return result


def engine_kwargs(task: LegacySchedule, *, goal_action_prefix: str) -> dict[str, Any]:
    """Translate a legacy row into :meth:`ScheduleEngine.create` keyword args.

    The recorded status is preserved; an exhausted one-shot is imported paused
    because the engine rejects an active trigger with no future occurrence.
    """
    action = task.action.strip()
    if action == "goal":
        action_value = f"{goal_action_prefix}{task.id}"
    elif action.startswith("agent:"):
        action_value = action
    elif not action:
        action_value = "agent:" + (task.name or task.id)
    else:
        raise LegacyActionError(
            f"legacy action {action!r} 无法用 ScheduleEngine 表达（仅支持 agent:/goal）"
        )

    trigger_args = task.trigger_args
    kind = task.trigger_type
    if kind == "cron":
        explicit = next(
            (
                str(trigger_args[key]).strip()
                for key in ("expression", "cron", "cron_expr", "expr")
                if isinstance(trigger_args.get(key), str) and str(trigger_args[key]).strip()
            ),
            "",
        )
        # An explicit expression is authoritative; the APScheduler field form is
        # converted by the shared Wave 4 helper (including the day-of-week shift).
        expression = explicit or legacy_migrate._cron_expr_from_args(trigger_args)  # noqa: SLF001
        converted: dict[str, Any] = {"expression": expression}
        if isinstance(trigger_args.get("timezone"), str) and trigger_args["timezone"].strip():
            converted["timezone"] = trigger_args["timezone"].strip()
    elif kind == "interval":
        seconds = legacy_migrate._every_seconds_from_args(trigger_args)  # noqa: SLF001
        if seconds <= 0:
            raise LegacyTriggerError(
                f"legacy interval trigger for {task.id!r} has no positive interval"
            )
        converted = {"seconds": seconds}
    elif kind == "date":
        at = _text(
            trigger_args.get("run_date")
            or trigger_args.get("run_time")
            or trigger_args.get("at")
        ).strip()
        if not at:
            raise LegacyTriggerError(
                f"legacy date trigger for {task.id!r} has no run_date/run_time"
            )
        converted = {"at": at}
    elif kind == "event":
        raise LegacyTriggerError(
            "legacy event triggers 由 AutomationEngine 的 event/webhook 触发器承接，"
            "ScheduleEngine 只支持 cron/interval/date"
        )
    else:
        raise LegacyTriggerError(f"unknown legacy trigger type {kind!r}")

    status = "active" if task.status == "active" else "paused"
    if status == "active" and kind == "date":
        at_text = str(converted.get("at") or "")
        normalized = at_text[:-1] + "+00:00" if at_text.endswith("Z") else at_text
        try:
            instant = datetime.fromisoformat(normalized)
        except ValueError:
            instant = None
        if instant is not None:
            aware = instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)
            if aware <= datetime.now(UTC):
                status = "paused"

    return {
        "id": task.id,
        "name": task.name or task.id,
        "description": task.description,
        "trigger_type": kind,
        "trigger_args": converted,
        "action": action_value,
        "tags": list(task.tags),
        "status": status,
    }


def migrate_goal_state(task: LegacySchedule) -> None:
    """Import a legacy goal objective into the engine goal store once.

    Mirrors ``run_drive._ensure_goal_migrated``: only writes when the session has
    no goal state yet, then adopts the legacy status/reason.
    """
    if not task.goal.strip():
        return
    from atlas.automation.goal_judge import goal_session_id
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import (
        goal_state,
        mutate_goal,
        record_goal_event,
        set_goal,
    )

    session_id = goal_session_id(task.id)
    home = DATA_ROOT / "engine"
    if goal_state(home, session_id) is not None:
        return
    set_goal(home, session_id, task.goal)
    status = task.goal_status.strip().casefold()
    if status == "completed":
        mutate_goal(home, session_id, "done", task.goal_reason or "Migrated completed legacy goal.")
    elif status in {"blocked", "awaiting_approval", "paused"} or task.status == "paused":
        mutate_goal(
            home,
            session_id,
            "pause",
            task.goal_reason or f"legacy schedule {status or 'paused'}",
        )
    record_goal_event(home, session_id, "goal.created", {"migrated": True})


def migrate_legacy_task(
    engine: Any,
    task: LegacySchedule,
    *,
    goal_action_prefix: str,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Import *task* into *engine* (idempotent) and return its engine view.

    Synchronous by design: callers run it in a worker thread because
    :func:`migrate_goal_state` touches the session database.
    """
    existing = engine.get(task.id)
    if existing is not None:
        return existing
    if task.action.strip() == "goal":
        migrate_goal_state(task)
    kwargs = engine_kwargs(task, goal_action_prefix=goal_action_prefix)
    view = engine.create(**kwargs)
    target = Path(path) if path is not None else default_legacy_schedules_path()
    # Pausing the legacy row in its own file keeps a still-running legacy
    # scheduler (opt-in only) from firing the same occurrence. Best-effort:
    # import already succeeded, so a read-only file must not fail the request.
    with contextlib.suppress(Exception):  # the helper already logs its own failures
        legacy_migrate._pause_imported_tasks(target, [task.id])  # noqa: SLF001
    mark_migrated(target, task.id)
    return view

