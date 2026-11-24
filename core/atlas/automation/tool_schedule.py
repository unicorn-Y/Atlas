"""Model-facing ``schedule`` tool over :class:`ScheduleEngine` (W6-4).

The module defines the schema and an async handler factory; it performs **no**
registration at import time.  The process owner wires it explicitly::

    from atlas.automation.tool_schedule import schedule_tool_definition
    from atlas.engine.tools.registry import registry

    registry.register(**schedule_tool_definition(engine))

Actions mirror the product lifecycle: ``create``, ``list``, ``pause``,
``resume``, ``cancel``, ``history``.  Every response is a JSON string so the
existing ``ToolRegistry.dispatch`` result contract is satisfied; failures are
structured ``{"ok": false, "code": ..., "message": ...}`` instead of raised
exceptions.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from atlas.automation.schedule_engine import (
    ScheduleConflictError,
    ScheduleEngine,
    ScheduleError,
    ScheduleNotFoundError,
    ScheduleRuntimeError,
    ScheduleValidationError,
)
from atlas.automation.schedule_store import ScheduleStateError

TOOL_NAME = "schedule"
TOOLSET = "schedule"
MAX_TOOL_ERROR_CHARS = 500

_SCHEMA_DESCRIPTION = (
    "Create and manage durable scheduled tasks (cron, RRULE, fixed interval or "
    "one-shot datetime). A task fires an agent message through the host "
    "dispatch. Actions: create, list, pause, resume, cancel, history. "
    "trigger_args for cron accepts an 'expression' (5/6/7-field cron) or an "
    "'rrule' (DTSTART + RRULE); interval accepts 'every_seconds' or "
    "hours/minutes/days; date accepts 'at' (ISO 8601). All expressions are "
    "evaluated in the optional IANA 'timezone'."
)


def schedule_tool_schema(name: str = TOOL_NAME) -> dict[str, Any]:
    """Return a flat ToolRegistry schema (``name``/``description``/``parameters``)."""
    return {
        "name": name,
        "description": _SCHEMA_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "list", "pause", "resume", "cancel", "history"],
                    "description": "Operation to perform.",
                },
                "id": {
                    "type": "string",
                    "description": (
                        "Stable task id. Required for pause/resume/cancel/history; "
                        "optional on create."
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable task name. Required on create.",
                },
                "description": {"type": "string"},
                "trigger_type": {
                    "type": "string",
                    "enum": ["cron", "interval", "date"],
                    "default": "cron",
                },
                "trigger_args": {
                    "type": "object",
                    "description": (
                        "cron: {expression|cron, timezone} or "
                        "{hour, minute, day_of_week, timezone}; "
                        "cron also accepts {rrule: 'DTSTART:...\\nRRULE:...', timezone}; "
                        "interval: {every_seconds} or {hours|minutes|days|weeks}; "
                        "date: {at: ISO-8601, timezone}."
                    ),
                },
                "message": {
                    "type": "string",
                    "description": (
                        "Agent message to dispatch when the task fires. Required on create."
                    ),
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "status": {
                    "type": "string",
                    "enum": ["active", "paused"],
                    "description": "Optional list filter.",
                },
                "tag": {"type": "string", "description": "Optional list filter."},
                "misfire_policy": {
                    "type": "string",
                    "enum": ["skip", "fire_once", "catch_up"],
                    "description": "Downtime policy; fire_once by default.",
                },
                "max_catch_up": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Upper bound of catch_up dispatches per tick.",
                },
                "skip_if_running": {
                    "type": "boolean",
                    "description": "Skip a due occurrence while the previous run is still active.",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional target session/conversation for dispatched messages.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "description": "History page size (default 50).",
                },
                "before": {
                    "type": "string",
                    "description": "History cursor: return records older than this run_id.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    }


def _json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(code: str, message: Any) -> str:
    text = str(message)[:MAX_TOOL_ERROR_CHARS]
    # ``error`` keeps ToolRegistry/kernel error classification working; ``code``
    # is the stable machine-readable discriminator for schedule callers.
    return _json({"ok": False, "code": code, "error": text, "message": text})


class ScheduleTool:
    """Async handler object bound to one engine instance."""

    def __init__(self, engine: ScheduleEngine) -> None:
        self.engine = engine

    async def handle(self, args: dict[str, Any], **_kwargs: Any) -> str:
        if not isinstance(args, dict):
            return _error("invalid_argument", "tool arguments must be an object")
        action = str(args.get("action") or "").strip()
        try:
            if action == "create":
                return self._create(args)
            if action == "list":
                return self._list(args)
            if action == "pause":
                task_id = self._require_id(args)
                return _json({"ok": True, "task": self.engine.pause(task_id)})
            if action == "resume":
                task_id = self._require_id(args)
                return _json({"ok": True, "task": self.engine.resume(task_id)})
            if action == "cancel":
                task_id = self._require_id(args)
                return _json({"ok": True, "task": self.engine.cancel(task_id)})
            if action == "history":
                task_id = self._require_id(args)
                limit = args.get("limit", 50)
                if not isinstance(limit, int) or isinstance(limit, bool):
                    raise ScheduleValidationError("limit 必须是整数")
                page = self.engine.history(
                    task_id,
                    limit=min(max(limit, 1), 500),
                    before=(
                        str(args["before"])
                        if isinstance(args.get("before"), str) and args["before"]
                        else None
                    ),
                )
                return _json({"ok": True, **page})
        except ScheduleNotFoundError as exc:
            return _error("not_found", exc)
        except ScheduleConflictError as exc:
            return _error("conflict", exc)
        except ScheduleValidationError as exc:
            return _error("invalid_argument", exc)
        except ScheduleRuntimeError as exc:
            return _error("runtime_error", exc)
        except ScheduleStateError as exc:
            return _error("state_error", exc)
        except ScheduleError as exc:
            return _error("schedule_error", exc)
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError, ImportError, AssertionError, ExceptionGroup) as exc:
            # tool boundary must not crash the turn
            return _error("internal_error", f"{type(exc).__name__}: {exc}")

        return _error("invalid_argument", f"unknown schedule action: {action!r}")

    # -- action implementations --------------------------------------------

    def _require_id(self, args: Mapping[str, Any]) -> str:
        task_id = str(args.get("id") or "").strip()
        if not task_id:
            raise ScheduleValidationError("id 不能为空")
        return task_id

    def _create(self, args: Mapping[str, Any]) -> str:
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ScheduleValidationError("create 需要非空 name")
        message = args.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ScheduleValidationError("create 需要非空 message")
        trigger_args = args.get("trigger_args", {})
        if trigger_args is None:
            trigger_args = {}
        if not isinstance(trigger_args, Mapping):
            raise ScheduleValidationError("trigger_args 必须是对象")
        tags = args.get("tags")
        if tags is not None and not isinstance(tags, list):
            raise ScheduleValidationError("tags 必须是数组")

        max_catch_up = args.get("max_catch_up", 5)
        if isinstance(max_catch_up, bool) or not isinstance(max_catch_up, int):
            raise ScheduleValidationError("max_catch_up 必须是整数")
        skip_if_running = args.get("skip_if_running", True)
        if not isinstance(skip_if_running, bool):
            raise ScheduleValidationError("skip_if_running 必须是布尔值")

        task = self.engine.create(
            id=(str(args["id"]) if args.get("id") not in (None, "") else None),
            name=name,
            description=str(args.get("description") or ""),
            trigger_type=str(args.get("trigger_type") or "cron"),
            trigger_args=trigger_args,
            action=f"agent:{message.strip()}",
            tags=tags,
            misfire_policy=str(args.get("misfire_policy") or "fire_once"),
            max_catch_up=max_catch_up,
            skip_if_running=skip_if_running,
            session_id=str(args.get("session_id") or ""),
        )
        return _json({"ok": True, "task": task})

    def _list(self, args: Mapping[str, Any]) -> str:
        status = args.get("status")
        if status is not None:
            status = str(status)
            if status not in ("active", "paused"):
                raise ScheduleValidationError("status 必须是 active|paused")
        tag = args.get("tag")
        tasks = self.engine.list(
            status=status,
            tag=str(tag) if tag not in (None, "") else None,
        )
        # The list face stays compact: full per-run history at 200 records per
        # task would dominate the model context. ``history`` pages it instead.
        summaries = [
            {
                "id": task["id"],
                "name": task["name"],
                "description": task["description"],
                "trigger_type": task["trigger_type"],
                "trigger_args": task["trigger_args"],
                "action": task["action"],
                "status": task["status"],
                "tags": task["tags"],
                "next_run_at": task["next_run_at"],
                "last_run_at": task["last_run_at"],
                "run_count": task["run_count"],
            }
            for task in tasks
        ]
        return _json({"ok": True, "count": len(summaries), "tasks": summaries})


def make_schedule_handler(engine: ScheduleEngine):
    """Return the bound async handler callable for *engine*."""
    return ScheduleTool(engine).handle


def schedule_tool_definition(engine: ScheduleEngine) -> dict[str, Any]:
    """Keyword arguments for ``registry.register(**schedule_tool_definition(engine))``."""
    return {
        "name": TOOL_NAME,
        "toolset": TOOLSET,
        "schema": schedule_tool_schema(),
        "handler": make_schedule_handler(engine),
        "is_async": True,
        "description": _SCHEMA_DESCRIPTION,
        "emoji": "⏰",
        "max_result_size_chars": 40_000,
    }


__all__ = [
    "ScheduleTool",
    "TOOL_NAME",
    "TOOLSET",
    "make_schedule_handler",
    "schedule_tool_definition",
    "schedule_tool_schema",
]
