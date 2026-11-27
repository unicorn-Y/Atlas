"""Atomic JSON persistence for the Atlas schedule engine (Wave 6 / W6-4).

The store is deliberately small and boring: one JSON document, replaced with
:func:`atlas.atomic_io.atomic_write_text` on every mutation, and always read
fresh before a mutation so a failed disk write cannot leave the engine holding
state that was never committed.  Every read-modify-write additionally holds a
cross-process advisory lock on ``<state>.lock`` (Wave 8), so the desktop backend
and a CLI cannot each read the old document and let the later writer drop the
other's change.

Document shape::

    {
      "version": 1,
      "updated_at": "<ISO 8601>",
      "tasks": {"<task id>": <ScheduleRecord>},
      "audit": [<AuditEntry>, ...]
    }

``ScheduleRecord`` carries the public ``/api/schedules`` fields
(``id/name/description/trigger_type/trigger_args/action/tags/status/
created_at/updated_at/last_run_at/next_run_at/run_count/runs``) plus engine
bookkeeping (``misfire_policy``, ``max_catch_up``, ``skip_if_running``,
``consecutive_failures``, ``backoff_until``, ``retry_pending``, ``terminal``,
``session_id``, ``last_status``, ``last_error``).  :func:`public_task_view`
filters the bookkeeping fields back out so callers can hand the result to
``atlas.scheduler.ScheduledTask.from_dict`` unchanged.

This module does not import :mod:`atlas.scheduler`; the DTO is a plain dict so
the legacy APScheduler package can be absent without breaking the engine.
"""

from __future__ import annotations

import copy
import json
import math
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from atlas.atomic_io import atomic_write_text
from atlas.automation.file_lock import (
    DEFAULT_LOCK_TIMEOUT_SECONDS,
    advisory_lock,
    lock_path_for,
)

T = TypeVar("T")

STATE_VERSION = 1
TRIGGER_TYPES = ("cron", "interval", "date")
TASK_STATUSES = ("active", "paused")
MISFIRE_POLICIES = ("skip", "fire_once", "catch_up")
RUN_STATUSES = ("running", "ok", "error", "skipped")

ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
MAX_CATCH_UP_LIMIT = 100
MAX_HISTORY_LIMIT = 1000
MAX_AUDIT_LIMIT = 2000
MAX_ERROR_CHARS = 500


class ScheduleStateError(RuntimeError):
    """The persisted state document exists but cannot be trusted."""


def default_schedule_state_path() -> Path:
    """Default state file, next to the SQLite db (``data/schedule-engine.json``).

    Imported lazily so importing the schedule modules does not touch Atlas
    configuration or create a data directory.
    """

    from atlas.config import get_config

    return get_config().db_path.parent / "schedule-engine.json"


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _integer(value: Any, default: int, *, minimum: int | None = None) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        result = int(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and result < minimum:
        return minimum
    return result


def _number(value: Any, default: float, *, minimum: float | None = None) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    if minimum is not None and result < minimum:
        return minimum
    return result


def _jsonable(value: Any) -> Any:
    """Coerce trigger arguments to JSON-safe values without inventing semantics."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


def normalize_trigger_args(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): _jsonable(value) for key, value in raw.items()}


def normalize_history_entry(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    status = _text(raw.get("status"), "error")
    if status not in RUN_STATUSES:
        status = "error"
    return {
        "run_id": _text(raw.get("run_id")),
        "scheduled_for": _text(raw.get("scheduled_for")),
        "trigger_kind": _text(raw.get("trigger_kind")),
        "reason": _text(raw.get("reason")),
        "session_id": _text(raw.get("session_id")),
        "started_at": _text(raw.get("started_at")),
        "finished_at": _text(raw.get("finished_at")),
        "duration_ms": _integer(raw.get("duration_ms"), 0, minimum=0),
        "status": status,
        "error": _text(raw.get("error"))[:MAX_ERROR_CHARS],
    }


def normalize_audit_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    action = _text(raw.get("action"))
    if not action:
        return None
    detail = raw.get("detail")
    return {
        "at": _text(raw.get("at")),
        "action": action,
        "task_id": _text(raw.get("task_id")),
        "detail": normalize_trigger_args(detail) if isinstance(detail, dict) else {},
    }


def normalize_schedule_record(raw: Any, *, task_id: str | None = None) -> dict[str, Any]:
    """Fill every field the engine reads; tolerant of hand-edited state."""
    raw = raw if isinstance(raw, dict) else {}
    record_id = task_id or _text(raw.get("id"))
    if not record_id:
        raise ScheduleStateError("schedule record is missing an id")

    tags_raw = raw.get("tags")
    tags = [str(item) for item in tags_raw] if isinstance(tags_raw, list) else []

    runs_raw = raw.get("runs")
    runs = (
        [normalize_history_entry(item) for item in runs_raw if isinstance(item, dict)]
        if isinstance(runs_raw, list)
        else []
    )

    status = _text(raw.get("status"), "active")
    if status not in TASK_STATUSES:
        status = "paused"

    trigger_type = _text(raw.get("trigger_type"), "cron")
    if trigger_type not in TRIGGER_TYPES:
        # Keep the value so recovery can report it as invalid instead of
        # silently reinterpreting a corrupted schedule as cron.
        trigger_type = _text(trigger_type)

    misfire_policy = _text(raw.get("misfire_policy"), "fire_once")
    if misfire_policy not in MISFIRE_POLICIES:
        misfire_policy = "fire_once"

    last_status = _text(raw.get("last_status"))
    if last_status and last_status not in ("ok", "error", "skipped"):
        last_status = ""

    return {
        "id": record_id,
        "name": _text(raw.get("name"), record_id),
        "description": _text(raw.get("description")),
        "trigger_type": trigger_type,
        "trigger_args": normalize_trigger_args(raw.get("trigger_args")),
        "action": _text(raw.get("action")),
        "tags": tags,
        "status": status,
        "created_at": _text(raw.get("created_at")),
        "updated_at": _text(raw.get("updated_at")),
        "last_run_at": _text(raw.get("last_run_at")),
        "next_run_at": _text(raw.get("next_run_at")),
        "run_count": _integer(raw.get("run_count"), 0, minimum=0),
        "max_runs": (None if raw.get("max_runs") in (None, "") else
                     _integer(raw.get("max_runs"), 0, minimum=1)),
        "runs": runs,
        "misfire_policy": misfire_policy,
        "max_catch_up": min(_integer(raw.get("max_catch_up"), 5, minimum=1), MAX_CATCH_UP_LIMIT),
        "skip_if_running": bool(raw.get("skip_if_running", True)),
        "session_id": _text(raw.get("session_id")),
        "consecutive_failures": _integer(raw.get("consecutive_failures"), 0, minimum=0),
        "backoff_until": _text(raw.get("backoff_until")),
        "backoff_seconds": _number(raw.get("backoff_seconds"), 0.0, minimum=0.0),
        "retry_pending": bool(raw.get("retry_pending", False)),
        "terminal": bool(raw.get("terminal", False)),
        "inflight_run_id": _text(raw.get("inflight_run_id")),
        "invalid_reason": _text(raw.get("invalid_reason")),
        "last_status": last_status,
        "last_error": _text(raw.get("last_error"))[:MAX_ERROR_CHARS],
        "history_pruned": bool(raw.get("history_pruned", False)),
    }


def public_task_view(record: dict[str, Any]) -> dict[str, Any]:
    """Return exactly the ``ScheduledTask.to_dict()`` field set.

    ``atlas.scheduler.ScheduledTask.from_dict`` accepts this dict; extra engine
    bookkeeping is intentionally omitted so the ``/api/schedules`` DTO keeps its
    frozen shape.
    """
    result = {
        "id": _text(record.get("id")),
        "name": _text(record.get("name")),
        "description": _text(record.get("description")),
        "trigger_type": _text(record.get("trigger_type")),
        "trigger_args": copy.deepcopy(record.get("trigger_args") or {}),
        "action": _text(record.get("action")),
        "status": _text(record.get("status"), "active"),
        "tags": list(record.get("tags") or []),
        "created_at": _text(record.get("created_at")),
        "updated_at": _text(record.get("updated_at")),
        "last_run_at": _text(record.get("last_run_at")),
        "next_run_at": _text(record.get("next_run_at")),
        "run_count": _integer(record.get("run_count"), 0, minimum=0),
        "runs": [copy.deepcopy(item) for item in (record.get("runs") or [])],
    }
    # Preserve the frozen legacy DTO for existing rows; callers that opt into
    # a bounded schedule can round-trip its new field.
    if record.get("max_runs") is not None:
        result["max_runs"] = _integer(record.get("max_runs"), 0, minimum=1)
    return result


def empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "updated_at": "",
        "tasks": {},
        "audit": [],
    }


class ScheduleStore:
    """One atomic JSON document; every reader sees a complete committed state.

    Every read-modify-write is additionally guarded by a cross-process advisory
    lock (``<state>.lock``), so the desktop backend, a CLI command and a short
    lived worker cannot each read the same old document and let the last writer
    silently drop the others' changes.  The in-process :class:`threading.RLock`
    stays as the cheap same-process gate (the advisory lock is reentrant per
    thread, but the RLock keeps uncontended reads cheap).
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        lock_timeout: float | None = DEFAULT_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.path = Path(path) if path is not None else default_schedule_state_path()
        self.lock_path = lock_path_for(self.path)
        self.lock_timeout = lock_timeout
        self._lock = threading.RLock()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Advisory lock; skipped for a read of a directory that does not exist."""
        if not self.path.parent.is_dir() and not self.path.is_file():
            yield
            return
        with advisory_lock(self.path, timeout=self.lock_timeout):
            yield

    # -- raw document -------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return empty_state()
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ScheduleStateError(f"cannot read schedule state {self.path}: {exc}") from exc
        try:
            document = json.loads(raw_text)
        except (TypeError, ValueError) as exc:
            raise ScheduleStateError(
                f"schedule state {self.path} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise ScheduleStateError(f"schedule state {self.path} must be a JSON object")

        tasks_raw = document.get("tasks")
        if tasks_raw is None:
            tasks_raw = {}
        if not isinstance(tasks_raw, dict):
            raise ScheduleStateError(f"schedule state {self.path} has a non-object 'tasks' field")

        tasks: dict[str, dict[str, Any]] = {}
        for task_id, raw_record in tasks_raw.items():
            if not isinstance(raw_record, dict):
                raise ScheduleStateError(
                    f"schedule state {self.path} has a non-object task {task_id!r}"
                )
            tasks[str(task_id)] = normalize_schedule_record(raw_record, task_id=str(task_id))

        audit: list[dict[str, Any]] = []
        audit_raw = document.get("audit")
        if isinstance(audit_raw, list):
            for item in audit_raw:
                normalized = normalize_audit_entry(item)
                if normalized is not None:
                    audit.append(normalized)

        return {
            "version": _integer(document.get("version"), STATE_VERSION, minimum=1),
            "updated_at": _text(document.get("updated_at")),
            "tasks": tasks,
            "audit": audit,
        }

    def _write(self, state: dict[str, Any]) -> None:
        state["version"] = STATE_VERSION
        payload = json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        atomic_write_text(
            self.path,
            payload + "\n",
            create_parents=True,
            fsync=True,
        )

    # -- public API ---------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Read a private copy; callers may mutate it without touching the store."""
        with self._lock, self._file_lock():
            return copy.deepcopy(self._read())

    def mutate(self, callback: Callable[[dict[str, Any]], T]) -> T:
        """Read-check-write under a lock; a callback error leaves the file intact."""
        with self._lock, advisory_lock(self.path, timeout=self.lock_timeout):
            state = self._read()
            result = callback(state)
            state["updated_at"] = iso(utc_now())
            self._write(state)
            return result

    def replace(self, state: dict[str, Any]) -> None:
        """Commit a state prepared outside :meth:`mutate` (startup recovery only)."""
        with self._lock, advisory_lock(self.path, timeout=self.lock_timeout):
            self._write(state)
