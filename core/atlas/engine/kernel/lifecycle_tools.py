"""Callable session lifecycle tools backed by Atlas's existing durable stores."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any


def _result(data: Any) -> dict[str, Any]:
    return {"content": json.dumps(data, ensure_ascii=False, default=str),
            "data": data, "outcome": "completed"}


async def dispatch_lifecycle_tool(
    name: str, arguments: dict[str, Any], runtime: Any,
) -> dict[str, Any] | None:
    """Execute local automation and conversation lifecycle tools, or return None."""
    if name not in {"CronCreate", "CronList", "CronUpdate", "CronDelete", "CronPause",
                    "CronPauseSelf", "ScheduleWakeup", "EndConversation"}:
        return None

    if name == "EndConversation":
        reason = str(arguments.get("reason") or "").strip()
        if not reason:
            return {"content": "reason must not be empty.", "is_error": True, "outcome": "failed"}
        callback = getattr(runtime, "end_conversation_callback", None)
        if callable(callback):
            callback(reason)
        else:
            setattr(runtime, "end_conversation_reason", reason)
            cancel_event = getattr(runtime, "cancel_event", None)
            if cancel_event is not None:
                cancel_event.set()
        queue = getattr(runtime, "event_queue", None)
        if queue is not None:
            await queue.put({"type": "conversation_ended", "reason": reason})
        return _result({"ended": True, "reason": reason})

    if name in {"CronCreate", "CronList", "CronUpdate", "CronDelete", "CronPause", "CronPauseSelf"}:
        # One implementation shared with the agent tool dispatcher: the chat
        # tools always write the AutomationStore the UI reads.
        from atlas.automation.chat_tools import dispatch_cron_tool, result_text

        result = await dispatch_cron_tool(
            name, arguments,
            conversation_id=str(getattr(runtime, "conversation_id", "") or ""),
            task_id=str(getattr(runtime, "task_id", "") or ""),
        )
        if result is None:
            return None
        return {
            "content": result_text(result),
            "data": result,
            "outcome": "completed" if result.get("ok") else "failed",
            "is_error": not result.get("ok"),
        }

    from atlas.automation import get_automation_engine
    from atlas.automation.store import normalize_record

    engine = get_automation_engine()
    store = engine.store

    if name == "ScheduleWakeup":
        conversation_id = str(getattr(runtime, "conversation_id", "") or "").strip()
        if not conversation_id:
            return {"content": "This run has no conversation id.", "is_error": True, "outcome": "failed"}
        automation_id = f"wakeup-{hashlib.sha256(conversation_id.encode()).hexdigest()[:24]}"
        if bool(arguments.get("stop")):
            existing = store.get(automation_id)
            if existing is None:
                return _result({"stopped": False, "reason": "no pending wakeup"})
            await engine.remove(automation_id)
            store.delete(automation_id)
            return _result({"stopped": True, "id": automation_id})
        prompt = str(arguments.get("prompt") or "Resume this conversation and continue the previous task.").strip()
        when = str(arguments.get("at") or "").strip()
        if not when:
            return {"content": "at must be an ISO 8601 timestamp with timezone.", "is_error": True, "outcome": "failed"}
        try:
            parsed = datetime.fromisoformat(when.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone required")
        except ValueError:
            return {"content": "at must be a valid timezone-aware ISO 8601 timestamp.", "is_error": True, "outcome": "failed"}
        record = normalize_record({
            "id": automation_id, "name": f"会话唤醒：{conversation_id[:8]}",
            "trigger": {"kind": "date", "at": parsed.isoformat()},
            "payload": {"kind": "agent_turn", "message": prompt,
                        "conversation_id": conversation_id},
            "delivery": {"mode": "none"},
        })
        saved = store.put(record)
        await engine.sync_automation(saved)
        return _result({"scheduled": True, "automation": saved})

    return None
