"""``/api/automations`` — Cron Agent API（W4；挂载由 server 集成方完成）.

产品面 = CRUD + run-now/cancel/runs + pause/resume + import-legacy
（integration-map §5 契约；engine cron 产品面 ∪ OpenClaw cron-tool actions 的交集）。

engine 未启动（DBOS 未接）时 CRUD 照常（只写 automations.toml），
run-now / cancel / runs 返回 503。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from atlas.automation import (
    AutomationValidationError,
    get_automation_engine,
    set_automation_engine,
)
from atlas.automation.engine import AutomationEngine, compute_next_run_at
from atlas.automation.migrate import import_legacy_schedules
from atlas.automation.store import AutomationLimitError, normalize_record
from atlas.automation.webhooks import (
    WebhookAuthenticationError,
    WebhookPayloadError,
    get_webhook_credentials,
    get_webhook_provider,
)
from atlas.workspace_identity import (
    NO_WORKSPACE_IDENTITY,
    workspace_identity as _workspace_identity,
    workspace_key as _workspace_key,
)

log = structlog.get_logger()

automation_router = APIRouter(prefix="/api/automations")
_INBOX_BACKFILL_AT = 0.0

_offpeak_ticket_store: Any = None
_offpeak_supervisor_instance: Any = None


def set_offpeak_ticket_store(store: Any) -> None:
    """Wire the local off-peak ticket ledger (server lifespan / tests)."""
    global _offpeak_ticket_store
    _offpeak_ticket_store = store


def _offpeak_store() -> Any:
    global _offpeak_ticket_store
    if _offpeak_ticket_store is None:
        from atlas.offpeak_ticket import OffpeakTicketStore

        _offpeak_ticket_store = OffpeakTicketStore()
    return _offpeak_ticket_store


def set_offpeak_supervisor(supervisor: Any) -> None:
    """Wire a resident supervisor (server lifespan / tests)."""
    global _offpeak_supervisor_instance
    _offpeak_supervisor_instance = supervisor


def _offpeak_supervisor() -> Any:
    global _offpeak_supervisor_instance
    if _offpeak_supervisor_instance is None:
        from atlas.offpeak_ticket import ResidentSupervisor

        _offpeak_supervisor_instance = ResidentSupervisor(_offpeak_store())
    return _offpeak_supervisor_instance


async def _backfill_automation_inbox() -> None:
    global _INBOX_BACKFILL_AT
    if time.monotonic() - _INBOX_BACKFILL_AT < 300:
        return
    engine = get_automation_engine()
    if engine is None or not engine.started:
        return
    _INBOX_BACKFILL_AT = time.monotonic()
    from atlas.automation.inbox import import_run

    for record in engine.store.list():
        try:
            for run in await engine.get_runs(str(record["id"]), limit=100):
                import_run(record, run)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError) as exc:
            log.warning("automation.inbox_backfill_failed", automation_id=record.get("id"), error=str(exc))


@automation_router.get("/inbox/unread-count")
async def automation_inbox_unread_count() -> dict[str, int]:
    await _backfill_automation_inbox()
    from atlas.automation.inbox import unread_count

    return {"unread": unread_count()}


@automation_router.get("/inbox/runs")
async def automation_inbox_runs(
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    status: str = Query(default="all", pattern="^(all|ok|error|skipped|queued|running|cancelled)$"),
    source: str = Query(default="all", pattern="^(all|automation|heartbeat|script)$"),
    unread: bool = Query(default=False),
) -> dict[str, Any]:
    await _backfill_automation_inbox()
    from atlas.automation.inbox import list_runs

    return list_runs(limit=limit, offset=offset, status=status, source=source, unread=unread)


@automation_router.post("/inbox/read")
async def mark_automation_inbox_read(request: dict[str, Any]) -> dict[str, Any]:
    raw_ids = request.get("run_ids")
    if raw_ids is not None and (not isinstance(raw_ids, list) or any(not isinstance(item, str) for item in raw_ids)):
        raise HTTPException(status_code=422, detail="run_ids 必须是字符串数组")
    if isinstance(raw_ids, list) and len(raw_ids) > 1000:
        raise HTTPException(status_code=422, detail="每次最多标记 1000 条运行记录")
    from atlas.automation.inbox import mark_read, unread_count

    updated = mark_read(raw_ids)
    return {"updated": updated, "unread": unread_count()}


# ---------------------------------------------------------------------------
# request models（宽松：字段缺省走 store 的 normalize+validate）
# ---------------------------------------------------------------------------


class TriggerSpec(BaseModel):
    kind: Literal["cron", "interval", "date", "event", "webhook"] = "cron"
    cron_expr: str = ""
    tz: str = ""
    every_seconds: float = 0
    at: str = ""
    event_path: str = ""
    event_glob: str = ""
    event_debounce: float = 2.0
    after_minutes: float | None = Field(default=None, ge=0.01, le=525600)


class PayloadSpec(BaseModel):
    kind: Literal["agent_turn", "heartbeat", "script"] = "agent_turn"
    message: str = ""
    agent_id: str = ""
    agent_preset_id: str = "default"
    permission_preset: Literal["observe", "ask", "trusted", "free"] = "ask"
    model: str = ""
    reasoning_effort: Literal["", "off", "minimal", "low", "medium", "high"] = ""
    skills: list[str] = Field(default_factory=list)
    script: str = ""
    timeout_seconds: float = 60.0
    wake_mode: Literal["", "now", "next-heartbeat"] = ""
    conversation_id: str = ""
    execution_mode: Literal["local", "worktree"] = "local"
    base_directory: str = ""
    cleanup_policy: Literal["keep", "remove_after_run"] = "keep"
    worktree_path: str = ""
    worktree_branch: str = ""
    base_branch: str = ""


class DeliverySpec(BaseModel):
    mode: Literal["none", "channel"] = "none"
    channel: str = ""
    target: str = ""
    bot_id: str = ""
    provider: str = ""
    thread_id: str = ""
    root_message_id: str = ""


class PolicySpec(BaseModel):
    missed_run: Literal["catchup", "skip"] = "skip"
    max_catchup: int = 5
    delete_after_run: bool = False
    consecutive_error_disable: int = 10


class AutomationCreate(BaseModel):
    id: str | None = Field(default=None, description="缺省自动生成")
    name: str = ""
    enabled: bool = True
    owner_agent_id: str = ""
    # ZCode session binding: run every occurrence inside this task/conversation.
    target_task_id: str = ""
    location_kind: Literal["", "local", "worktree"] = ""
    schedule_edited_by_user: bool = False
    max_runs: int = Field(default=0, ge=0, le=1_000_000)
    end_at: str = ""
    trigger: TriggerSpec = Field(default_factory=TriggerSpec)
    payload: PayloadSpec = Field(default_factory=PayloadSpec)
    delivery: DeliverySpec = Field(default_factory=DeliverySpec)
    policy: PolicySpec = Field(default_factory=PolicySpec)


class AutomationPatch(BaseModel):
    """PATCH 语义：只覆盖显式给出的字段（嵌套节整体替换或置 null 恢复默认）。"""

    name: str | None = None
    enabled: bool | None = None
    target_task_id: str | None = None
    location_kind: Literal["", "local", "worktree"] | None = None
    schedule_edited_by_user: bool | None = None
    max_runs: int | None = Field(default=None, ge=0, le=1_000_000)
    end_at: str | None = None
    owner_agent_id: str | None = None
    trigger: TriggerSpec | None = None
    payload: PayloadSpec | None = None
    delivery: DeliverySpec | None = None
    policy: PolicySpec | None = None


class ImportLegacyRequest(BaseModel):
    toml_path: str | None = Field(default=None, description="缺省 data/schedules.toml")


class AutomationDeleteRequest(BaseModel):
    conversation_policy: Literal["archive", "keep"]


def _delete_impact(automation_id: str, record: dict[str, Any]) -> dict[str, Any]:
    from atlas.automation.inbox import runs_for_automation

    runs = runs_for_automation(automation_id)
    configured_id = str((record.get("payload") or {}).get("conversation_id") or "").strip()
    conversations: dict[str, dict[str, Any]] = {}
    for run in runs:
        conversation_id = str(run.get("conversation_id") or "").strip()
        if conversation_id:
            conversations.setdefault(conversation_id, {"id": conversation_id, "run_count": 0, "runs": []})
            conversations[conversation_id]["run_count"] += 1
            conversations[conversation_id]["runs"].append(run["run_key"])
    if configured_id:
        conversations.setdefault(configured_id, {"id": configured_id, "run_count": 0, "runs": [], "configured": True})
    return {"automation_id": automation_id, "automation_name": str(record.get("name") or automation_id),
            "run_count": len(runs), "conversations": list(conversations.values()),
            "configured_conversation_id": configured_id}


async def _conversation_details(impact: dict[str, Any], memory: Any) -> dict[str, Any]:
    conversations = []
    for item in impact["conversations"]:
        row = dict(item)
        if memory is None:
            row.update({"status": "unavailable", "title": row["id"], "archived": None})
        else:
            try:
                conversation = await memory.get_conversation(row["id"])
                if conversation is None:
                    row.update({"status": "missing", "title": row["id"], "archived": None})
                else:
                    row.update({"status": "available", "title": str(conversation.get("title") or row["id"]),
                                "archived": bool(conversation.get("archived"))})
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError) as exc:
                row.update({"status": "unavailable", "title": row["id"], "archived": None,
                            "error": type(exc).__name__})
        conversations.append(row)
    return {**impact, "conversations": conversations}


MAX_WEBHOOK_BODY = 256 * 1024


def _engine() -> AutomationEngine:
    return get_automation_engine()


async def _sync_event_triggers(engine: AutomationEngine) -> None:
    """Rebuild event-trigger watchers after a CRUD/pause/resume change.

    ``EventTriggerManager.sync`` walks the store and (re)schedules watchdog
    observers; it stops/starts a real OS observer, so run it off the loop.
    Until this call existed, ``trigger.kind="event"`` automations were accepted
    by the API and then never fired: nothing in production ever built the
    manager or refreshed it.
    """
    manager = getattr(engine, "triggers", None)
    if manager is None or not engine.started:
        return
    await asyncio.to_thread(manager.sync)


def _require_started_engine() -> AutomationEngine:
    engine = _engine()
    if not engine.started:
        raise HTTPException(
            status_code=503,
            detail="automation engine 未启动（DBOS 未接线）",
        )
    return engine


def _project(record: dict[str, Any]) -> dict[str, Any]:
    """产品记录 + 运行投影（next_run_at 展示值）。"""
    projected = dict(record)
    # Disabled / cancelled automations have no next run.
    projected["next_run_at"] = compute_next_run_at(record) if record.get("enabled", True) else ""
    return projected


def _run_with_workspace(run: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Annotate a run with workspace fields, preserving anything it already has.

    A run may already carry ``workspace`` (from the dispatch result) and/or the
    two fields; those win. Otherwise the run inherits the automation's scope so
    run history can be filtered by the same key as the record.
    """
    result = run.get("result") if isinstance(run.get("result"), dict) else {}
    workspace = str(run.get("workspace") or result.get("workspace") or "").strip()
    if workspace:
        key = str(run.get("workspace_key") or _workspace_key(workspace))
        identity = str(run.get("workspace_identity") or _workspace_identity(workspace))
    else:
        key = str(run.get("workspace_key") or record.get("workspace_key") or "")
        identity = str(
            run.get("workspace_identity")
            or record.get("workspace_identity")
            or NO_WORKSPACE_IDENTITY
        )
    return {**run, "workspace_key": key, "workspace_identity": identity}


def _validation_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _not_found(automation_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"automation 不存在: {automation_id}")


def _materialize_relative_delay(trigger: dict[str, Any]) -> dict[str, Any]:
    """Convert the API's relative delay into the scheduler's absolute date rule."""
    result = dict(trigger)
    minutes = result.pop("after_minutes", None)
    if minutes is None:
        return result
    if result.get("kind") != "date":
        raise HTTPException(status_code=422, detail="after_minutes 仅适用于一次性 date 自动化")
    if result.get("at"):
        raise HTTPException(status_code=422, detail="after_minutes 与 trigger.at 不能同时指定")
    result["at"] = (datetime.now(UTC) + timedelta(minutes=float(minutes))).isoformat()
    return result


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


@automation_router.get("")
async def list_automations(
    workspace_key: str | None = Query(
        default=None, min_length=1, max_length=64,
        description="只返回该 workspace_key 的自动化（可选）",
    ),
) -> dict[str, Any]:
    engine = _engine()
    items = [_project(record) for record in engine.store.list()]
    if workspace_key is not None:
        items = [item for item in items if item.get("workspace_key") == workspace_key]
    return {"automations": items, "engine_started": engine.started, "max_automations": engine.store.max_automations()}


@automation_router.get("/global-pause")
async def global_pause_status() -> dict[str, Any]:
    from atlas.config import DATA_ROOT
    path = DATA_ROOT / "data" / "automation-emergency-pause.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"paused": False, "resume_ids": [], "affected": []}


@automation_router.post("/global-pause")
async def global_pause(request: Request) -> dict[str, Any]:
    result = await _engine().emergency_pause()
    await _sync_event_triggers(_engine())
    # 总刹车不只停自动化：正在跑的对话任务、子 agent、后台进程、浏览器会话也一并停下。
    services = getattr(request.app.state, "services", None)
    if services is not None:
        from atlas.api.diagnostics_router import stop_all_activity
        try:
            result["activity"] = await stop_all_activity(services)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError, AssertionError) as exc:
            result["activity"] = {"stopped": [], "failed": [{"id": "*", "kind": "全部活动", "reason": str(exc)}]}
    return result


@automation_router.post("/global-resume")
async def global_resume() -> dict[str, Any]:
    engine = _engine()
    result = await engine.emergency_resume()
    await _sync_event_triggers(engine)
    return result


@automation_router.post("")
async def create_automation(body: AutomationCreate) -> dict[str, Any]:
    engine = _engine()
    payload = body.model_dump()
    payload["trigger"] = _materialize_relative_delay(payload["trigger"])
    record = normalize_record(payload)
    if engine._global_pause_active():
        record["state"]["paused_reason"] = "global-emergency"
    record["name"] = record["name"] or record["id"]
    try:
        saved = engine.store.put(record)
    except AutomationLimitError as exc:
        raise HTTPException(status_code=409, detail={"code": "automation_limit_reached", "message": str(exc), "current": exc.current, "maximum": exc.maximum, "remedy": "删除不再需要的自动化后重试。"}) from exc
    except AutomationValidationError as exc:
        raise _validation_error(exc) from exc
    await engine.sync_automation(saved)
    await _sync_event_triggers(engine)
    return {"automation": _project(saved)}


@automation_router.get("/{automation_id}")
async def get_automation(automation_id: str) -> dict[str, Any]:
    record = _engine().store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    return {"automation": _project(record)}


@automation_router.patch("/{automation_id}")
async def patch_automation(automation_id: str, body: AutomationPatch) -> dict[str, Any]:
    engine = _engine()
    record = engine.store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    updates = body.model_dump(exclude_none=True, exclude_unset=True)
    if isinstance(updates.get("trigger"), dict):
        updates["trigger"] = _materialize_relative_delay(updates["trigger"])
    for section in ("trigger", "payload", "delivery", "policy"):
        if section in updates and isinstance(updates[section], dict):
            updates[section] = {**record[section], **updates[section]}
    merged = {**record, **updates}
    if engine._global_pause_active() and merged.get("enabled") and not (merged.get("state") or {}).get("paused_reason"):
        merged["state"] = {**(merged.get("state") or {}), "paused_reason": "global-emergency"}
    try:
        saved = engine.store.put(merged)
    except AutomationValidationError as exc:
        raise _validation_error(exc) from exc
    await engine.sync_automation(saved)
    await _sync_event_triggers(engine)
    return {"automation": _project(saved)}


@automation_router.delete("/{automation_id}")
async def delete_automation(
    automation_id: str, request: Request, body: AutomationDeleteRequest | None = None,
) -> dict[str, Any]:
    engine = _engine()
    record = engine.store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    impact = _delete_impact(automation_id, record)
    services = getattr(request.app.state, "services", None)
    memory = getattr(services, "memory", None)
    detail = await _conversation_details(impact, memory)
    if body is None and detail["conversations"]:
        raise HTTPException(status_code=409, detail={"message": "删除前必须确认关联会话策略", **detail})
    policy = body.conversation_policy if body else "keep"
    archived: list[str] = []
    retained: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    if policy == "archive":
        for conversation in detail["conversations"]:
            conversation_id = conversation["id"]
            if conversation["status"] != "available":
                retained.append({"id": conversation_id, "reason": conversation["status"],
                                 "runs": conversation.get("runs", [])})
                continue
            try:
                await memory.update_conversation(conversation_id, archived=True)
                archived.append(conversation_id)
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError) as exc:
                failed.append({"id": conversation_id, "reason": type(exc).__name__})
        if failed:
            raise HTTPException(status_code=409, detail={
                "message": "部分关联会话未能归档；自动化和关联记录均已保留，请处理后重试或选择保留会话",
                "archived": archived, "retained": retained, "failed": failed, **detail,
            })
    await engine.remove(automation_id)
    deleted = engine.store.delete(automation_id)
    await _sync_event_triggers(engine)
    get_webhook_credentials().delete(automation_id)
    if policy == "keep":
        retained = [{"id": item["id"], "reason": "user_selected_keep", "runs": item.get("runs", [])}
                    for item in detail["conversations"]]
    return {"deleted": deleted, "conversation_policy": policy, "archived": archived,
            "retained": retained, "run_count": detail["run_count"]}


@automation_router.get("/{automation_id}/delete-impact")
async def automation_delete_impact(automation_id: str, request: Request) -> dict[str, Any]:
    record = _engine().store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    services = getattr(request.app.state, "services", None)
    return await _conversation_details(_delete_impact(automation_id, record), getattr(services, "memory", None))


# ---------------------------------------------------------------------------
# run controls
# ---------------------------------------------------------------------------


@automation_router.post("/{automation_id}/run-now")
async def run_automation_now(
    automation_id: str,
    wait: float | None = Query(default=None, ge=0, le=120, description="同步等待结果秒数"),
) -> dict[str, Any]:
    engine = _require_started_engine()
    try:
        receipt = await engine.run_now(automation_id, wait=wait)
    except KeyError as exc:
        raise _not_found(automation_id) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return receipt


@automation_router.post("/{automation_id}/cancel")
async def cancel_automation(automation_id: str) -> dict[str, Any]:
    engine = _require_started_engine()
    try:
        return await engine.cancel(automation_id)
    except KeyError as exc:
        raise _not_found(automation_id) from exc


@automation_router.get("/{automation_id}/runs")
async def list_automation_runs(
    automation_id: str, limit: int = Query(default=20, ge=1, le=200)
) -> dict[str, Any]:
    engine = _require_started_engine()
    record = engine.store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    runs = await engine.get_runs(automation_id, limit=limit)
    return {"runs": [_run_with_workspace(run, record) for run in runs], "limit": limit}


@automation_router.post("/{automation_id}/pause")
async def pause_automation(automation_id: str) -> dict[str, Any]:
    engine = _engine()
    try:
        result = await engine.pause(automation_id)
    except KeyError as exc:
        raise _not_found(automation_id) from exc
    await _sync_event_triggers(engine)
    return result


@automation_router.post("/{automation_id}/resume")
async def resume_automation(automation_id: str) -> dict[str, Any]:
    engine = _engine()
    try:
        result = await engine.resume(automation_id)
    except KeyError as exc:
        raise _not_found(automation_id) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await _sync_event_triggers(engine)
    return result


@automation_router.post("/{automation_id}/webhook/rotate-secret")
async def rotate_webhook_secret(automation_id: str) -> dict[str, Any]:
    """Rotate a task's webhook signing secret. The plaintext is returned only once."""
    record = _engine().store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    if (record.get("trigger") or {}).get("kind") != "webhook":
        raise HTTPException(status_code=409, detail="该自动化不是 Webhook 触发")
    secret = get_webhook_credentials().rotate(automation_id)
    return {"url": f"/api/automations/{automation_id}/webhook", "secret": secret}


@automation_router.post("/{automation_id}/webhook")
async def receive_automation_webhook(automation_id: str, request: Request) -> dict[str, Any]:
    """Verify a signed raw request and enqueue it through the normal event trigger."""
    engine = _require_started_engine()
    record = engine.store.get(automation_id)
    if record is None:
        raise _not_found(automation_id)
    if (record.get("trigger") or {}).get("kind") != "webhook":
        raise HTTPException(status_code=409, detail="该自动化不是 Webhook 触发")
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or int(length) > MAX_WEBHOOK_BODY):
        raise HTTPException(status_code=413, detail="Webhook 请求体超过 256 KiB")
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BODY:
        raise HTTPException(status_code=413, detail="Webhook 请求体超过 256 KiB")
    timestamp = request.headers.get("x-atlas-timestamp", "")
    signature = request.headers.get("x-atlas-signature", "")
    try:
        session = get_webhook_provider(get_webhook_credentials()).authenticate(
            automation_id, timestamp, signature, raw,
        )
    except WebhookAuthenticationError as exc:
        raise HTTPException(status_code=401, detail="Webhook 签名无效、过期或已使用") from exc
    except WebhookPayloadError as exc:
        raise HTTPException(status_code=400, detail="Webhook JSON 顶层必须是对象") from exc
    try:
        return await engine.trigger_event(session.automation_id, source="webhook", payload=session.payload)
    except KeyError as exc:
        raise _not_found(automation_id) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Off-peak ticket + resident execution (local ledger; ZCode ticket contract)
# ---------------------------------------------------------------------------


class OffpeakTicketCreate(BaseModel):
    task_id: str = Field(min_length=1, max_length=200)
    ttl_seconds: float = Field(default=600.0, ge=30, le=86_400)
    plan: str = "coding"


class OffpeakResidentRegister(BaseModel):
    renewal_id: str = ""


class OffpeakResidentEvent(BaseModel):
    event: Literal["ticket_needed", "user_takeover", "ticket_released", "completed"]
    detail: str = ""


class OffpeakTicketBatch(BaseModel):
    ticket_ids: list[str] = Field(default_factory=list, max_length=500)


class OffpeakSettlementRequest(BaseModel):
    outcome: str = "completed"


@automation_router.get("/offpeak/availability")
async def offpeak_availability(plan: str = "coding") -> dict[str, Any]:
    return _offpeak_store().availability(plan=plan)


@automation_router.get("/offpeak/tickets")
async def list_offpeak_tickets(task_id: str = "", include_terminal: bool = False) -> dict[str, Any]:
    tickets = _offpeak_store().list(task_id=task_id, include_terminal=include_terminal)
    return {"tickets": tickets, "count": len(tickets)}


@automation_router.post("/offpeak/tickets", status_code=201)
async def create_offpeak_ticket(body: OffpeakTicketCreate) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketError, TicketUnavailableError

    try:
        ticket = _offpeak_store().issue(body.task_id, ttl_seconds=body.ttl_seconds, plan=body.plan)
    except TicketUnavailableError as exc:
        raise HTTPException(status_code=409, detail={"code": "ticket_unavailable", "message": str(exc)}) from exc
    except TicketError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ticket": ticket}


@automation_router.get("/offpeak/tickets/{ticket_id}")
async def get_offpeak_ticket(ticket_id: str) -> dict[str, Any]:
    return {"ticket": _offpeak_store().status(ticket_id)}


@automation_router.post("/offpeak/tickets/status")
async def batch_offpeak_ticket_status(body: OffpeakTicketBatch) -> dict[str, Any]:
    """Batch poll ticket state + shared ``next_poll_after`` (ZCode contract)."""
    return _offpeak_store().batch_status(body.ticket_ids)


@automation_router.get("/offpeak/snapshot")
async def offpeak_snapshot() -> dict[str, Any]:
    """Joined UI snapshot: availability, live tickets, residents, settlements."""
    return _offpeak_store().snapshot()


@automation_router.get("/offpeak/settlements")
async def list_offpeak_settlements(state: str = "pending") -> dict[str, Any]:
    rows = _offpeak_store().list_settlements(state=state)
    return {"settlements": rows, "count": len(rows)}


@automation_router.post("/offpeak/settlements/{ticket_id}/ack")
async def ack_offpeak_settlement(ticket_id: str) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketNotFoundError

    try:
        return {"settlement": _offpeak_store().ack_settlement(ticket_id)}
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="settlement 不存在") from exc


@automation_router.post("/offpeak/settlements/{ticket_id}/fail")
async def fail_offpeak_settlement(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketNotFoundError

    try:
        return {"settlement": _offpeak_store().fail_settlement(
            ticket_id, error=str((body or {}).get("error") or ""),
        )}
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="settlement 不存在") from exc


async def _offpeak_transition(ticket_id: str, action: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketError, TicketNotFoundError

    store = _offpeak_store()
    body = body or {}
    try:
        if action == "activate":
            ticket = store.activate(ticket_id)
        elif action == "pause":
            ticket = store.pause(ticket_id, str(body.get("reason") or "user"))
        elif action == "resume":
            ticket = store.resume(ticket_id, ttl_seconds=float(body.get("ttl_seconds") or 600.0))
        elif action == "settle":
            ticket = store.settle(ticket_id, outcome=str(body.get("outcome") or "completed"))
        else:
            raise TicketError(f"未知操作: {action}")
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="ticket 不存在") from exc
    except TicketError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ticket": ticket}


@automation_router.post("/offpeak/tickets/{ticket_id}/activate")
async def activate_offpeak_ticket(ticket_id: str) -> dict[str, Any]:
    return await _offpeak_transition(ticket_id, "activate")


@automation_router.post("/offpeak/tickets/{ticket_id}/pause")
async def pause_offpeak_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _offpeak_transition(ticket_id, "pause", body)


@automation_router.post("/offpeak/tickets/{ticket_id}/resume")
async def resume_offpeak_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _offpeak_transition(ticket_id, "resume", body)


@automation_router.post("/offpeak/tickets/{ticket_id}/settle")
async def settle_offpeak_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _offpeak_transition(ticket_id, "settle", body)


@automation_router.post("/offpeak/tickets/{ticket_id}/retake")
async def retake_offpeak_ticket(ticket_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketError, TicketNotFoundError, TicketUnavailableError

    store = _offpeak_store()
    ticket = store.get(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="ticket 不存在")
    try:
        replacement = store.retake(str(ticket["task_id"]), ttl_seconds=float((body or {}).get("ttl_seconds") or 600.0))
    except TicketUnavailableError as exc:
        raise HTTPException(status_code=409, detail={"code": "ticket_unavailable", "message": str(exc)}) from exc
    except (TicketError, TicketNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ticket": replacement}


@automation_router.get("/offpeak/residents")
async def list_offpeak_residents() -> dict[str, Any]:
    rows = _offpeak_store().list_residents()
    return {"residents": rows, "count": len(rows)}


@automation_router.post("/offpeak/residents/{ticket_id}/register")
async def register_offpeak_resident(ticket_id: str, body: OffpeakResidentRegister | None = None) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketNotFoundError

    try:
        resident = _offpeak_store().register_resident(ticket_id, renewal_id=(body.renewal_id if body else ""))
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="ticket 不存在") from exc
    return {"resident": resident}


@automation_router.post("/offpeak/residents/{ticket_id}/events")
async def offpeak_resident_event(ticket_id: str, body: OffpeakResidentEvent) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketError, TicketNotFoundError

    try:
        return _offpeak_store().resident_event(ticket_id, body.event, detail=body.detail)
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="ticket 不存在") from exc
    except TicketError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@automation_router.get("/offpeak/supervisor")
async def offpeak_supervisor_status() -> dict[str, Any]:
    return _offpeak_supervisor().status()


@automation_router.post("/offpeak/supervisor/tick")
async def offpeak_supervisor_tick() -> dict[str, Any]:
    """Renew/replace resident tickets near expiry (injected executor runs them)."""
    events = await _offpeak_supervisor().tick()
    return {"events": events, "count": len(events), "status": _offpeak_supervisor().status()}


@automation_router.post("/offpeak/residents/{ticket_id}/supervise")
async def supervise_offpeak_resident(
    ticket_id: str, body: OffpeakResidentRegister | None = None,
) -> dict[str, Any]:
    from atlas.offpeak_ticket import TicketNotFoundError

    try:
        return await _offpeak_supervisor().start(
            ticket_id, renewal_id=(body.renewal_id if body else ""),
        )
    except TicketNotFoundError as exc:
        raise HTTPException(status_code=404, detail="ticket 不存在") from exc


class BotDeliveryTargetPayload(BaseModel):
    provider: str = Field(min_length=1, max_length=40)
    bot_id: str = Field(min_length=1, max_length=100)
    chat_id: str = Field(min_length=1, max_length=200)
    thread_id: str = ""
    root_message_id: str = ""
    provider_user_id: str = ""
    source_message_ref: str = ""


_bot_delivery_ledger: Any = None


def set_bot_delivery_ledger(ledger: Any) -> None:
    """Wire the bot delivery watch/run ledger (server lifespan / tests)."""
    global _bot_delivery_ledger
    _bot_delivery_ledger = ledger


def _bot_delivery_ledger_store() -> Any:
    global _bot_delivery_ledger
    if _bot_delivery_ledger is None:
        from atlas.channels.bot_delivery import BotDeliveryLedger

        _bot_delivery_ledger = BotDeliveryLedger()
    return _bot_delivery_ledger


@automation_router.get("/{automation_id}/bot-delivery")
async def get_bot_delivery(automation_id: str) -> dict[str, Any]:
    ledger = _bot_delivery_ledger_store()
    return {
        "automation_id": automation_id,
        "watch": ledger.watch(automation_id),
        "runs": ledger.list_runs(automation_id),
    }


@automation_router.post("/{automation_id}/bot-delivery", status_code=201)
async def register_bot_delivery(automation_id: str, body: BotDeliveryTargetPayload) -> dict[str, Any]:
    """Attach/refresh the trusted bot target before the automation dispatches."""
    engine = _engine()
    if engine.store.get(automation_id) is None:
        raise _not_found(automation_id)
    try:
        watch = _bot_delivery_ledger_store().register_watch(automation_id, body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"watch": watch}


@automation_router.delete("/{automation_id}/bot-delivery")
async def remove_bot_delivery(automation_id: str) -> dict[str, Any]:
    return {"deleted": _bot_delivery_ledger_store().remove_watch(automation_id)}


@automation_router.get("/{automation_id}/bot-delivery/runs")
async def list_bot_delivery_runs(automation_id: str, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
    rows = _bot_delivery_ledger_store().list_runs(automation_id, limit=limit)
    return {"runs": rows, "count": len(rows)}


@automation_router.post("/import-legacy")
async def import_legacy(body: ImportLegacyRequest | None = None) -> dict[str, Any]:
    """旧 ``schedules.toml`` 一次性导入；导入后暂停旧任务，防止新旧双触发（P10）。"""
    engine = _engine()
    report = import_legacy_schedules(
        toml_path=(body.toml_path if body else None),
        store=engine.store,
        pause_legacy=True,
    )
    await engine.reconcile_async()
    await _sync_event_triggers(engine)
    return report.to_dict()


# ---------------------------------------------------------------------------
# engine wiring helpers（server 集成 / 测试用）
# ---------------------------------------------------------------------------


def install_automation_engine(engine: AutomationEngine) -> AutomationEngine | None:
    """注册单例并返回旧值；server 启动路径与测试 fixture 共用。"""
    return set_automation_engine(engine)


__all__ = [
    "automation_router",
    "install_automation_engine",
    "get_automation_engine",
]
