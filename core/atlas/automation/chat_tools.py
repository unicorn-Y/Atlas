"""Model-facing cron/automation tools (CronCreate/List/Update/Delete/PauseSelf).

ZCode exposes a dedicated automation tool family to the chat model.  Atlas used
to have two disconnected schedulers: ``automation_manage`` only wrote one-shot
date reminders, and the ``schedule`` tool wrote ``/api/schedules`` rows that the
Automation page never displayed.  This module closes the chat-tool gap by
writing **the same AutomationStore the UI reads**, through the same
``AutomationEngine`` lifecycle.

The handlers are transport-neutral: the kernel loop, the agent tool dispatcher,
and tests all call :func:`dispatch_cron_tool`.  Every response is a plain dict;
failures follow the structured tool contract
``{"ok": False, "code": ..., "message": ...}`` instead of raising, so the model
can explain a failure without a stack trace.

Supported argument carriers (ZCode parity):

* ``schedule`` — a 5/6/7-field cron expression, an ISO-8601 datetime, or an
  interval shorthand (``every 30 minutes`` / ``30m`` / ``2h`` / ``1d``);
* ``intervalUnit`` + ``interval`` — ``second|minute|hour|day|week`` plus a
  positive number (``interval_unit``/``interval_unit`` accepted too);
* ``timezone`` — IANA name applied to cron triggers;
* ``targetTaskId`` / ``target_task_id`` — bind every run to an existing task
  conversation instead of creating a new ``automation-*`` conversation.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from atlas.automation import get_automation_engine
from atlas.automation.store import (
    AutomationLimitError,
    AutomationValidationError,
    normalize_record,
)

TOOL_NAMES = ("CronCreate", "CronList", "CronUpdate", "CronDelete", "CronPause", "CronPauseSelf")

_INTERVAL_FACTORS = {
    "second": 1.0, "seconds": 1.0, "s": 1.0,
    "minute": 60.0, "minutes": 60.0, "m": 60.0,
    "hour": 3600.0, "hours": 3600.0, "h": 3600.0,
    "day": 86400.0, "days": 86400.0, "d": 86400.0,
    "week": 604800.0, "weeks": 604800.0, "w": 604800.0,
}
_INTERVAL_TEXT = re.compile(
    r"^(?:every\s+)?(\d+(?:\.\d+)?)\s*(seconds?|minutes?|hours?|days?|weeks?|s|m|h|d|w)$",
    re.IGNORECASE,
)
_CRON_EXPR = re.compile(r"^[\d*/,\-?\sLW#]+$", re.IGNORECASE)


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, **extra}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _first(arguments: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in arguments and arguments[name] not in (None, ""):
            return arguments[name]
    return None


def _interval_seconds(unit: Any, value: Any) -> float:
    name = _text(unit).lower()
    if name not in _INTERVAL_FACTORS:
        raise ValueError(f"不支持的间隔单位: {unit!r}（支持 second/minute/hour/day/week）")
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"间隔数量必须是数字: {value!r}") from exc
    if amount <= 0:
        raise ValueError("间隔数量必须大于 0")
    return amount * _INTERVAL_FACTORS[name]


def _parse_schedule(schedule: Any) -> dict[str, Any]:
    """Translate one ``schedule`` carrier into a store trigger."""
    text = _text(schedule)
    if not text:
        raise ValueError("schedule 不能为空")
    # ISO-8601 one-shot (date trigger).
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            raise ValueError("一次性 schedule 必须包含时区（例如 2026-01-01T09:00:00+08:00）")
        return {"kind": "date", "at": parsed.isoformat()}
    match = _INTERVAL_TEXT.match(text)
    if match:
        return {"kind": "interval", "every_seconds": _interval_seconds(match.group(2), match.group(1))}
    if not _CRON_EXPR.match(text):
        raise ValueError(f"无法识别的 schedule: {text!r}（支持 cron、ISO 时间或 every N minutes）")
    from croniter import croniter

    if not croniter.is_valid(text, second_at_beginning=True):
        raise ValueError(f"cron 表达式非法: {text!r}")
    return {"kind": "cron", "cron_expr": text}


def build_trigger(arguments: dict[str, Any]) -> dict[str, Any]:
    """Resolve ``schedule``/``intervalUnit`` carriers into one trigger section."""
    schedule = _first(arguments, "schedule", "cron", "cron_expr")
    interval = _first(arguments, "interval")
    interval_unit = _first(arguments, "intervalUnit", "interval_unit")
    if interval is not None or interval_unit:
        if schedule not in (None, ""):
            raise ValueError("schedule 与 intervalUnit/interval 只能二选一")
        trigger = {"kind": "interval", "every_seconds": _interval_seconds(interval_unit or "minute", interval or 1)}
    elif schedule is not None:
        trigger = _parse_schedule(schedule)
    else:
        raise ValueError("需要 schedule 或 intervalUnit/interval")
    timezone = _text(_first(arguments, "timezone", "tz"))
    if timezone and trigger["kind"] == "cron":
        trigger["tz"] = timezone
    return trigger


def _target_task_id(arguments: dict[str, Any]) -> str:
    return _text(_first(arguments, "targetTaskId", "target_task_id", "task_id"))


def _delivery_target(
    arguments: dict[str, Any], injected: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve a bot-origin delivery target from injected context or tool args.

    The bot gateway injects the trusted coordinates (provider/bot/chat/thread)
    for an automation created inside a bot conversation.  A model may also pass
    them explicitly; both forms go through the same validation so an untrusted
    chat id cannot masquerade as a bot conversation.
    """
    from atlas.channels.bot_delivery import normalize_target

    raw: dict[str, Any] = {}
    if isinstance(injected, dict):
        raw.update(injected)
    for source, key in (
        ("delivery_provider", "provider"), ("delivery_bot_id", "bot_id"),
        ("delivery_chat_id", "chat_id"), ("delivery_thread_id", "thread_id"),
        ("delivery_root_message_id", "root_message_id"),
        ("delivery_provider_user_id", "provider_user_id"),
        ("delivery_source_message_ref", "source_message_ref"),
    ):
        value = arguments.get(source)
        if value is not None and str(value).strip():
            raw[key] = value
    if not raw:
        return None
    return normalize_target(raw)


def _delivery_record(target: dict[str, Any] | None) -> dict[str, Any]:
    if target is None:
        return {"mode": "none"}
    return {
        "mode": "bot",
        "provider": target["provider"],
        "bot_id": target["bot_id"],
        "target": target["chat_id"],
        "thread_id": target.get("thread_id", ""),
        "root_message_id": target.get("root_message_id", ""),
    }


def _register_watch(bot_delivery: Any, automation_id: str, target: dict[str, Any] | None) -> None:
    """Register the terminal subscription before the prompt can dispatch."""
    if bot_delivery is None or target is None:
        return
    try:
        bot_delivery.ledger.register_watch(automation_id, target)
    except AttributeError:
        bot_delivery.register_watch(automation_id, target)
    except (ValueError, OSError):
        # A ledger failure must not lose the automation; delivery falls back to
        # the record's persisted delivery target.
        return


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    """Compact record returned to the model (no internal noise)."""
    return {
        "id": record.get("id"),
        "name": record.get("name"),
        "enabled": bool(record.get("enabled")),
        "paused_reason": str((record.get("state") or {}).get("paused_reason") or ""),
        "trigger": dict(record.get("trigger") or {}),
        "message": str((record.get("payload") or {}).get("message") or ""),
        "target_task_id": str(record.get("target_task_id") or ""),
        "max_runs": int(record.get("max_runs") or 0),
        "end_at": str(record.get("end_at") or ""),
        "run_count": int((record.get("state") or {}).get("run_count") or 0),
        "next_run_at": str((record.get("state") or {}).get("next_run_at") or ""),
        "last_run_at": str((record.get("state") or {}).get("last_run_at") or ""),
        "last_status": str((record.get("state") or {}).get("last_status") or ""),
    }


async def _persist(engine: Any, record: dict[str, Any]) -> dict[str, Any]:
    """Create/update one record and sync the engine when it is running."""
    try:
        saved = engine.store.put(record)
    except AutomationLimitError as exc:
        return _error(
            "automation_limit_reached",
            str(exc),
            current=exc.current,
            maximum=exc.maximum,
            remedy="删除不再需要的自动化后重试。",
        )
    except AutomationValidationError as exc:
        return _error("invalid_automation", str(exc))
    await engine.sync_automation(saved)
    return {"ok": True, "automation": _public_record(saved)}


def _resolve_self(engine: Any, arguments: dict[str, Any], *, conversation_id: str, task_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    automation_id = _text(_first(arguments, "id", "automation_id", "automationId"))
    if automation_id:
        record = engine.store.get(automation_id)
        return (record, None) if record is not None else (None, _error(
            "not_found", f"找不到自动化: {automation_id}", automation_id=automation_id,
        ))
    matches = []
    for record in engine.store.list():
        payload = record.get("payload") or {}
        if task_id and str(record.get("target_task_id") or "") == task_id:
            matches.append(record)
        elif conversation_id and str(payload.get("conversation_id") or "") == conversation_id:
            matches.append(record)
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        return None, _error(
            "ambiguous_current_automation",
            "当前会话绑定了多条自动化，请用 id 指定要暂停的那条。",
            candidates=[str(item.get("id")) for item in matches],
        )
    return None, _error(
        "no_current_automation",
        "当前会话没有可识别的自动化；请在自动化创建时传入 targetTaskId，或显式提供 id。",
    )


async def dispatch_cron_tool(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    engine: Any = None,
    conversation_id: str = "",
    task_id: str = "",
    delivery_target: dict[str, Any] | None = None,
    bot_delivery: Any = None,
) -> dict[str, Any] | None:
    """Execute one Cron* tool call.  Returns ``None`` for unknown tool names.

    ``delivery_target`` is the trusted bot conversation (provider/bot/chat/
    thread) when the tool runs inside a bot session; the created automation is
    then bound to push its terminal result back there.  ``bot_delivery`` is the
    optional watch ledger, registered before the prompt can dispatch.
    """
    if name not in TOOL_NAMES:
        return None
    args = dict(arguments or {})
    engine = engine or get_automation_engine()
    target = _delivery_target(args, delivery_target)

    if name == "CronList":
        records = engine.store.list()
        status = _text(_first(args, "status")).lower()
        if status in {"active", "enabled"}:
            records = [item for item in records if item.get("enabled") and not (item.get("state") or {}).get("paused_reason")]
        elif status in {"paused", "disabled"}:
            records = [item for item in records if not item.get("enabled") or (item.get("state") or {}).get("paused_reason")]
        return {
            "ok": True,
            "automations": [_public_record(item) for item in records],
            "count": len(records),
            "max_automations": engine.store.max_automations(),
        }

    if name == "CronCreate":
        message = _text(_first(args, "prompt", "message"))
        if not message:
            return _error("invalid_prompt", "CronCreate 需要 prompt（任务内容）")
        try:
            trigger = build_trigger(args)
        except ValueError as exc:
            return _error("invalid_schedule", str(exc))
        record = normalize_record({
            "id": _text(_first(args, "id")) or None,
            "name": _text(_first(args, "name")) or message[:24],
            "enabled": bool(args.get("enabled", True)),
            "owner_agent_id": _text(_first(args, "owner_agent_id", "agent_id")),
            "target_task_id": _target_task_id(args),
            "max_runs": int(args.get("max_runs") or args.get("maxRuns") or 0),
            "end_at": _text(_first(args, "end_at", "endAt")),
            "schedule_edited_by_user": bool(args.get("schedule_edited_by_user", False)),
            "trigger": trigger,
            "payload": {
                "kind": "agent_turn",
                "message": message,
                "agent_id": _text(_first(args, "agent_id")),
                "model": _text(_first(args, "model")),
                "reasoning_effort": _text(_first(args, "reasoning_effort", "reasoningEffort")),
            },
            "delivery": _delivery_record(target),
        })
        result = await _persist(engine, record)
        if result.get("ok"):
            result["created"] = True
            _register_watch(bot_delivery, str(result["automation"]["id"]), target)
            if target is not None:
                result["delivery_target"] = {
                    "provider": target["provider"], "bot_id": target["bot_id"],
                    "chat_id": target["chat_id"], "thread_id": target["thread_id"],
                }
        return result

    if name == "CronUpdate":
        automation_id = _text(_first(args, "id", "automation_id", "automationId"))
        if not automation_id:
            return _error("invalid_id", "CronUpdate 需要 id")
        current = engine.store.get(automation_id)
        if current is None:
            return _error("not_found", f"找不到自动化: {automation_id}", automation_id=automation_id)
        updates: dict[str, Any] = {}
        try:
            if any(key in args for key in ("schedule", "cron", "cron_expr", "interval", "intervalUnit", "interval_unit")):
                updates["trigger"] = build_trigger(args)
        except ValueError as exc:
            return _error("invalid_schedule", str(exc))
        if "prompt" in args or "message" in args:
            updates["payload"] = {**current["payload"], "message": _text(_first(args, "prompt", "message"))}
        if "name" in args:
            updates["name"] = _text(args.get("name")) or current["name"]
        if "enabled" in args:
            updates["enabled"] = bool(args.get("enabled"))
        if any(key in args for key in ("targetTaskId", "target_task_id", "task_id")):
            updates["target_task_id"] = _target_task_id(args)
        if any(key in args for key in ("max_runs", "maxRuns")):
            updates["max_runs"] = int(_first(args, "max_runs", "maxRuns") or 0)
        if any(key in args for key in ("end_at", "endAt")):
            updates["end_at"] = _text(_first(args, "end_at", "endAt"))
        if target is not None:
            updates["delivery"] = _delivery_record(target)
        if not updates:
            return _error("no_updates", "CronUpdate 没有可更新的字段")
        updates["schedule_edited_by_user"] = True
        result = await _persist(engine, {**current, **updates})
        if result.get("ok"):
            _register_watch(bot_delivery, str(result["automation"]["id"]), target)
        return result

    if name == "CronDelete":
        automation_id = _text(_first(args, "id", "automation_id", "automationId"))
        if not automation_id:
            return _error("invalid_id", "CronDelete 需要 id")
        if engine.store.get(automation_id) is None:
            return _error("not_found", f"找不到自动化: {automation_id}", automation_id=automation_id)
        if engine.started:
            await engine.remove(automation_id)
        deleted = engine.store.delete(automation_id)
        return {"ok": bool(deleted), "deleted": bool(deleted), "id": automation_id}

    # CronPause / CronPauseSelf
    record, error = _resolve_self(engine, args, conversation_id=conversation_id, task_id=task_id)
    if error is not None:
        return error
    assert record is not None
    paused = bool(args.get("paused", True))
    if paused:
        if engine.started:
            await engine.pause(record["id"], reason="cron-pause-self")
        else:
            engine.store.update_state(record["id"], paused_reason="cron-pause-self")
        return {"ok": True, "id": record["id"], "paused": True}
    if engine.started:
        await engine.resume(record["id"])
    else:
        engine.store.update_state(record["id"], paused_reason=None)
    return {"ok": True, "id": record["id"], "paused": False}


# ---------------------------------------------------------------------------
# Model-facing schemas
# ---------------------------------------------------------------------------


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


_SCHEDULE_DESCRIPTION = (
    "Cron expression (5/6/7 fields), ISO-8601 one-shot datetime with timezone, "
    "or interval shorthand such as 'every 30 minutes' / '2h' / '1d'."
)
_TARGET_TASK_DESCRIPTION = (
    "Optional task/conversation id to bind: every run executes inside that "
    "existing task instead of creating a new automation conversation."
)


def cron_tool_schemas() -> list[dict[str, Any]]:
    """OpenAI-style tool schemas for the chat model."""
    return [
        _schema("CronCreate", "Create a durable scheduled automation in the same store as the Automation page. Use this for recurring or scheduled agent work.", {
            "name": {"type": "string", "description": "Short human-readable name."},
            "schedule": {"type": "string", "description": _SCHEDULE_DESCRIPTION},
            "prompt": {"type": "string", "description": "Agent prompt to run on each occurrence."},
            "timezone": {"type": "string", "description": "IANA timezone for cron expressions."},
            "intervalUnit": {"type": "string", "enum": ["second", "minute", "hour", "day", "week"]},
            "interval": {"type": "number", "minimum": 0.001},
            "targetTaskId": {"type": "string", "description": _TARGET_TASK_DESCRIPTION},
            "max_runs": {"type": "integer", "minimum": 0, "description": "0 = unlimited."},
            "end_at": {"type": "string", "description": "ISO-8601 time after which the schedule stops."},
        }, ["prompt"]),
        _schema("CronList", "List durable scheduled automations from the Automation store.", {
            "status": {"type": "string", "enum": ["all", "active", "paused"]},
        }),
        _schema("CronUpdate", "Update a scheduled automation created by CronCreate or the Automation page.", {
            "id": {"type": "string"},
            "name": {"type": "string"},
            "schedule": {"type": "string", "description": _SCHEDULE_DESCRIPTION},
            "prompt": {"type": "string"},
            "timezone": {"type": "string"},
            "enabled": {"type": "boolean"},
            "intervalUnit": {"type": "string", "enum": ["second", "minute", "hour", "day", "week"]},
            "interval": {"type": "number", "minimum": 0.001},
            "targetTaskId": {"type": "string"},
            "max_runs": {"type": "integer", "minimum": 0},
            "end_at": {"type": "string"},
        }, ["id"]),
        _schema("CronDelete", "Delete a scheduled automation.", {
            "id": {"type": "string"},
        }, ["id"]),
        _schema("CronPause", "Pause or resume one scheduled automation by id.", {
            "id": {"type": "string"},
            "paused": {"type": "boolean", "description": "true (default) pauses; false resumes."},
            "reason": {"type": "string"},
        }, ["id"]),
        _schema("CronPauseSelf", "Pause (or resume) the automation that owns this conversation/run. Use when the scheduled task decides it should stop recurring.", {
            "id": {"type": "string", "description": "Explicit automation id; omit to pause the automation bound to this run."},
            "paused": {"type": "boolean", "description": "true (default) pauses; false resumes."},
            "reason": {"type": "string"},
        }),
    ]


def result_text(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


__all__ = ["TOOL_NAMES", "cron_tool_schemas", "dispatch_cron_tool", "result_text"]
