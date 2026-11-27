"""Wave 6/8 ``ScheduleEngine`` facade for the HTTP schedule surface.

``/api/schedules`` and ``/api/goals`` are served by
:class:`atlas.automation.schedule_engine.ScheduleEngine` — the legacy
APScheduler :class:`atlas.scheduler.AtlasScheduler` is no longer consulted on
any request path.  Request and response shapes stay frozen
(``public_task_view`` is the same field set as ``ScheduledTask.to_dict``).

Legacy data is still readable without the legacy scheduler: rows that only exist
in ``data/schedules.toml`` are parsed by
:mod:`atlas.automation.legacy_toml` and merged into the read surface.  The first
mutation (pause / resume / update / run / delete) imports the row into the
engine; goal rows are imported on first read because their objective lives in
the goal store.  An explicit ``legacy_scheduler=`` argument remains accepted for
tests and third-party embeds but the facade never resolves one from
``AppServices`` or ``atlas.server``.

``run_now`` has no separate execution path: it forces one due occurrence and
calls ``engine.tick``, so a manual trigger records the same dispatch, history
and audit as a timed fire and a goal row runs the same execute → judge →
continue loop in both cases.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from atlas.automation.goal_judge import GOAL_ACTION, GOAL_ACTION_PREFIX
from atlas.automation.legacy_toml import (
    LegacyMigrationError,
    LegacySchedule,
    default_legacy_schedules_path,
    mark_migrated,
    migrate_legacy_task,
    read_legacy_tasks,
)
from atlas.automation.schedule_engine import (
    ScheduleConflictError,
    ScheduleNotFoundError,
    ScheduleRuntimeError,
    ScheduleValidationError,
)
from atlas.automation.schedule_store import iso, normalize_schedule_record

__all__ = [
    "GOAL_ACTION_PREFIX",
    "LegacyMigrationError",
    "ScheduleConflictError",
    "ScheduleFacade",
    "ScheduleNotFoundError",
    "ScheduleRuntimeError",
    "ScheduleValidationError",
]

#: The engine validates ``action`` as ``agent:<message>``. Goal rows keep the
#: frozen API spelling ``action="goal"``; internally they are stored with this
#: agent prefix and translated back on every read. The engine's goal dispatch
#: recognises the prefix and runs the goal cycle from goal state, so the encoded
#: message never reaches a model verbatim.
_GOAL_API_ACTION = GOAL_ACTION


def _api_action(action: Any, task_id: str) -> str:
    text = str(action or "")
    if text == _GOAL_API_ACTION:
        return f"{GOAL_ACTION_PREFIX}{task_id}"
    return text


def _api_view(view: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(view)
    action = str(result.get("action") or "")
    if action.startswith(GOAL_ACTION_PREFIX):
        result["action"] = _GOAL_API_ACTION
    return result


def _enum_text(value: Any) -> Any:
    """StrEnum / Enum → its ``.value``; plain values pass through."""
    return getattr(value, "value", value)


def _matches(task: Mapping[str, Any], status: str | None, tag: str | None) -> bool:
    if status is not None and task.get("status") != status:
        return False
    if tag is not None and tag not in (task.get("tags") or []):
        return False
    return True


def _legacy_object_view(task: Any) -> dict[str, Any]:
    return dict(task.to_dict()) if hasattr(task, "to_dict") else dict(task)


class ScheduleFacade:
    """One request-facing view over the Wave 6 engine plus legacy TOML data."""

    def __init__(
        self,
        services: Any = None,
        *,
        engine: Any = None,
        legacy_scheduler: Any = None,
        legacy_toml_path: str | Path | None = None,
    ) -> None:
        self.services = services
        self.engine = engine if engine is not None else getattr(services, "schedule_engine", None)
        # Explicit injection only: neither services.scheduler nor
        # atlas.server.scheduler is ever an execution authority for these routes.
        self.legacy = legacy_scheduler
        self.legacy_toml_path = Path(legacy_toml_path) if legacy_toml_path else None
        self._legacy_rows_cache: list[LegacySchedule] | None = None

    @classmethod
    def from_services(cls, services: Any) -> ScheduleFacade:
        path: Path | None = None
        try:
            path = default_legacy_schedules_path()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):  # a broken config must not break the facade
            path = None
        return cls(services, legacy_toml_path=path)

    @property
    def uses_engine(self) -> bool:
        return self.engine is not None

    # -- legacy data --------------------------------------------------------

    def _legacy_rows(self, *, refresh: bool = False) -> list[LegacySchedule]:
        if self.legacy_toml_path is None:
            return []
        if self._legacy_rows_cache is None or refresh:
            self._legacy_rows_cache = read_legacy_tasks(self.legacy_toml_path)
        return self._legacy_rows_cache

    def legacy_row(self, task_id: str) -> LegacySchedule | None:
        return next((row for row in self._legacy_rows() if row.id == task_id), None)

    def legacy_task(self, task_id: str) -> Any | None:
        """Explicit legacy scheduler object, else the read-only TOML DTO dict."""
        if self.legacy is not None:
            return self.legacy.get_task(task_id)
        row = self.legacy_row(task_id)
        return row.to_view() if row is not None else None

    def _migrate_row_sync(self, task_id: str) -> dict[str, Any] | None:
        """Import one legacy row into the engine (synchronous, worker-thread safe)."""
        row = self.legacy_row(task_id)
        if row is None:
            return None
        if self.engine is None:
            raise ScheduleRuntimeError("no schedule engine is wired; cannot import legacy rows")
        view = migrate_legacy_task(
            self.engine,
            row,
            goal_action_prefix=GOAL_ACTION_PREFIX,
            path=self.legacy_toml_path,
        )
        self._legacy_rows_cache = None
        return view

    async def ensure_engine_row(self, task_id: str) -> dict[str, Any] | None:
        """Engine view for *task_id*, importing a legacy TOML row when needed.

        Public because the old ``run_drive._run_scheduled_goal`` call path must
        resolve a legacy-only id before delegating to ``engine.run_goal_cycle``.
        Returns ``None`` when neither the engine nor the legacy file knows it.
        """
        view = self._engine_view(task_id)
        if view is not None:
            return view
        if self.legacy_row(task_id) is not None:
            return await asyncio.to_thread(self._migrate_row_sync, task_id)
        return None

    # -- compatibility helpers ---------------------------------------------

    def _engine_view(self, task_id: str) -> dict[str, Any] | None:
        if self.engine is None:
            return None
        return self.engine.get(task_id)

    def resolve(self, task_id: str) -> dict[str, Any] | None:
        view = self._engine_view(task_id)
        if view is not None:
            return _api_view(view)
        row = self.legacy_row(task_id)
        if row is not None:
            # A goal row is unusable without its objective, which lives in the
            # goal store; import it on first read. Other rows stay read-only
            # until the caller mutates them.
            if self.engine is not None and row.action == _GOAL_API_ACTION and row.goal.strip():
                try:
                    migrated = self._migrate_row_sync(task_id)
                except LegacyMigrationError:
                    migrated = None
                if migrated is not None:
                    return _api_view(migrated)
            return row.to_view()
        if self.legacy is not None:
            legacy = self.legacy.get_task(task_id)
            return None if legacy is None else _legacy_object_view(legacy)
        return None

    # -- queries ------------------------------------------------------------

    def list(self, *, status: str | None = None, tag: str | None = None) -> list[dict[str, Any]]:
        normalized = _enum_text(status)
        if self.engine is not None:
            return [_api_view(task) for task in self.engine.list(status=normalized, tag=tag)]
        if self.legacy is not None:
            tasks = self.legacy.list_tasks(
                status=normalized if normalized else None, tag=tag,
            )
            return [_legacy_object_view(task) for task in tasks]
        return [
            row.to_view()
            for row in self._legacy_rows()
            if _matches(row.to_view(), normalized, tag)
        ]

    def merged_list(
        self, *, status: str | None = None, tag: str | None = None
    ) -> list[dict[str, Any]]:
        """Engine tasks plus legacy-only tasks, so no schedule disappears."""
        normalized = _enum_text(status)
        combined: dict[str, dict[str, Any]] = {}
        if self.engine is not None:
            for task in self.engine.list():
                combined[str(task["id"])] = _api_view(task)
        for row in self._legacy_rows():
            combined.setdefault(row.id, row.to_view())
        if self.legacy is not None:
            for task in self.legacy.list_tasks():
                view = _legacy_object_view(task)
                combined.setdefault(str(view["id"]), view)
        return sorted(
            (task for task in combined.values() if _matches(task, normalized, tag)),
            key=lambda task: task["id"],
        )

    def active_count(self) -> int:
        return sum(1 for task in self.merged_list() if task.get("status") == "active")

    def get(self, task_id: str) -> dict[str, Any] | None:
        return self.resolve(task_id)

    # -- lifecycle ----------------------------------------------------------

    async def create(
        self,
        *,
        id: str,
        name: str,
        description: str = "",
        trigger_type: str = "cron",
        trigger_args: Mapping[str, Any] | None = None,
        action: str,
        tags: list[str] | None = None,
        status: str = "active",
        misfire_policy: str | None = None,
        max_catch_up: int | None = None,
        skip_if_running: bool | None = None,
        session_id: str | None = None,
        max_runs: int | None = None,
    ) -> dict[str, Any]:
        if self.engine is not None:
            options: dict[str, Any] = {}
            if misfire_policy is not None:
                options["misfire_policy"] = misfire_policy
            if max_catch_up is not None:
                options["max_catch_up"] = max_catch_up
            if skip_if_running is not None:
                options["skip_if_running"] = skip_if_running
            if session_id is not None:
                options["session_id"] = session_id
            if max_runs is not None:
                options["max_runs"] = max_runs
            return _api_view(self.engine.create(
                id=id,
                name=name,
                description=description,
                trigger_type=_enum_text(trigger_type),
                trigger_args=dict(trigger_args or {}),
                action=_api_action(action, id),
                tags=list(tags or []),
                status=_enum_text(status),
                **options,
            ))
        if self.legacy is None:
            raise ScheduleRuntimeError("no schedule backend is wired")
        # Explicit legacy embed only (tests / third-party): no service resolution.
        from atlas.scheduler import ScheduledTask, TaskStatus, TriggerType

        task = ScheduledTask(
            id=id,
            name=name,
            description=description,
            trigger_type=TriggerType(_enum_text(trigger_type)),
            trigger_args=dict(trigger_args or {}),
            action=action,
            tags=list(tags or []),
            status=TaskStatus(_enum_text(status)),
        )
        return _legacy_object_view(await self.legacy.add_task(task))

    async def update(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        """Update where the task currently lives; ``None`` means not found."""
        cleaned = {key: _enum_text(value) for key, value in fields.items() if value is not None}
        if "action" in cleaned:
            cleaned["action"] = _api_action(cleaned["action"], task_id)
        if self.engine is not None:
            if self._engine_view(task_id) is not None:
                return _api_view(self.engine.update(task_id, **cleaned))
            if self.legacy_row(task_id) is not None:
                await asyncio.to_thread(self._migrate_row_sync, task_id)
                return _api_view(self.engine.update(task_id, **cleaned))
            raise ScheduleNotFoundError(f"schedule 不存在: {task_id}")
        if self.legacy is None:
            return None
        legacy = self.legacy.get_task(task_id)
        if legacy is None:
            return None
        updated = await self.legacy.update_task(legacy.id, **cleaned)
        return None if updated is None else _legacy_object_view(updated)

    async def pause(self, task_id: str) -> dict[str, Any] | None:
        if self.engine is not None:
            if self._engine_view(task_id) is None:
                row = self.legacy_row(task_id)
                if row is not None:
                    # Already-paused legacy rows need no import round-trip.
                    if row.status != "active":
                        return row.to_view()
                    await asyncio.to_thread(self._migrate_row_sync, task_id)
            return _api_view(self.engine.pause(task_id))
        if self.legacy is not None and self.legacy.get_task(task_id) is not None:
            from atlas.scheduler import TaskStatus

            task = await self.legacy.update_task(task_id, status=TaskStatus.PAUSED)
            return None if task is None else _legacy_object_view(task)
        return None

    async def resume(self, task_id: str) -> dict[str, Any] | None:
        if self.engine is not None:
            await self.ensure_engine_row(task_id)
            return _api_view(self.engine.resume(task_id))
        if self.legacy is not None and self.legacy.get_task(task_id) is not None:
            from atlas.scheduler import TaskStatus

            task = await self.legacy.update_task(task_id, status=TaskStatus.ACTIVE)
            return None if task is None else _legacy_object_view(task)
        return None

    async def cancel(self, task_id: str) -> dict[str, Any] | None:
        if self.engine is not None:
            if self._engine_view(task_id) is None:
                row = self.legacy_row(task_id)
                if row is not None and row.status != "active":
                    return row.to_view()
                await self.ensure_engine_row(task_id)
            return _api_view(self.engine.cancel(task_id))
        if self.legacy is not None and self.legacy.get_task(task_id) is not None:
            return await self.pause(task_id)
        return None

    async def delete(self, task_id: str) -> bool:
        deleted = False
        if self.engine is not None:
            if self._engine_view(task_id) is None and self.legacy_row(task_id) is not None:
                # Importing first records the id as migrated, which is what keeps
                # the TOML row from resurrecting on the next list. A row the engine
                # cannot represent (legacy callback:/event row) is still deletable
                # from this surface: mark it migrated so it disappears for good.
                try:
                    await asyncio.to_thread(self._migrate_row_sync, task_id)
                except LegacyMigrationError:
                    mark_migrated(self.legacy_toml_path, task_id)
                    self._legacy_rows_cache = None
                    deleted = True
            if self._engine_view(task_id) is not None:
                deleted = self.engine.delete(task_id)
        if not deleted and self.legacy is not None and self.legacy.get_task(task_id) is not None:
            deleted = bool(await self.legacy.delete_task(task_id))
        return deleted

    # -- manual trigger -----------------------------------------------------

    async def run_now(self, task_id: str) -> bool:
        if self.engine is None:
            if self.legacy is None:
                return False
            return bool(await self.legacy.run_now(task_id))
        before = self._engine_view(task_id)
        if before is None:
            if self.legacy_row(task_id) is not None:
                await asyncio.to_thread(self._migrate_row_sync, task_id)
                before = self._engine_view(task_id)
            elif self.legacy is not None and self.legacy.get_task(task_id) is not None:
                return bool(await self.legacy.run_now(task_id))
            else:
                return False
        if before is None:
            return False
        now = self._engine_now()
        self._force_due(task_id, now)
        await self.engine.tick(now=now)
        if before.get("status") != "active" or before.get("terminal"):
            self._restore_after_manual(task_id, before)
        return True

    def _engine_now(self) -> datetime:
        clock_result = getattr(self.engine, "_now", None)
        if callable(clock_result):
            value = clock_result()
            if isinstance(value, datetime):
                return value
        return datetime.now(UTC)

    def _force_due(self, task_id: str, now: datetime) -> None:
        due = now - timedelta(milliseconds=1)

        def commit(state: dict[str, Any]) -> None:
            raw = state["tasks"].get(task_id)
            if raw is None:
                return
            record = normalize_schedule_record(raw, task_id=task_id)
            record["status"] = "active"
            record["terminal"] = False
            record["retry_pending"] = False
            record["backoff_until"] = ""
            record["backoff_seconds"] = 0.0
            record["next_run_at"] = iso(due)
            state["tasks"][task_id] = record

        self.engine.store.mutate(commit)

    def _restore_after_manual(self, task_id: str, before: Mapping[str, Any]) -> None:
        def commit(state: dict[str, Any]) -> None:
            raw = state["tasks"].get(task_id)
            if raw is None:
                return
            record = normalize_schedule_record(raw, task_id=task_id)
            record["status"] = before.get("status", "paused")
            record["next_run_at"] = before.get("next_run_at", "")
            record["terminal"] = bool(before.get("terminal", False))
            state["tasks"][task_id] = record

        self.engine.store.mutate(commit)

    # -- goals --------------------------------------------------------------

    def goal_tasks(self) -> list[Any]:
        """Goal rows: engine views first, then legacy-only rows as DTO dicts.

        A legacy goal row is imported on first read (paused or active as
        recorded) because its objective lives in the goal store; without that
        import ``/api/goals`` would show an empty goal for it.
        """
        tasks: list[Any] = []
        seen: set[str] = set()
        if self.engine is not None:
            for task in self.engine.list():
                view = _api_view(task)
                if view.get("action") == _GOAL_API_ACTION:
                    tasks.append(view)
                    seen.add(str(view["id"]))
        for row in self._legacy_rows():
            if row.id in seen:
                continue
            if row.action != _GOAL_API_ACTION and not row.action.startswith(GOAL_ACTION_PREFIX):
                continue
            view: dict[str, Any] = row.to_view()
            if self.engine is not None and row.goal.strip():
                try:
                    migrated = self._migrate_row_sync(row.id)
                except LegacyMigrationError:
                    migrated = None
                if migrated is not None:
                    view = _api_view(migrated)
            tasks.append(view)
            seen.add(row.id)
        if self.legacy is not None:
            for task in self.legacy.list_tasks():
                if task.id in seen:
                    continue
                if task.action == _GOAL_API_ACTION or getattr(task, "legacy_goal", ""):
                    tasks.append(task)
                    seen.add(task.id)
        return tasks
