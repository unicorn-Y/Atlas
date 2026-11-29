"""Bot-origin automation delivery: single push per run, retry, cancel, no-channel."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.automation import set_automation_engine
from atlas.automation.engine import AutomationEngine
from atlas.automation.store import AutomationStore, normalize_record
from atlas.channels.bot_delivery import (
    BotDeliveryLedger,
    BotDeliveryService,
    delivery_idempotency_key,
    terminal_text,
)
from atlas.channels.bots import BotStore
from atlas.channels.contract import SendResult


class FakeSender:
    def __init__(self, results: list[Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.results = list(results or [])

    async def __call__(self, channel, chat_id, text, **kwargs):
        self.calls.append({"channel": channel, "chat_id": chat_id, "text": text, **kwargs})
        if self.results:
            return self.results.pop(0)
        return SendResult(ok=True, message_id="m-1")


def _record(automation_id: str = "auto-1", **delivery: Any) -> dict[str, Any]:
    if "chat_id" in delivery and "target" not in delivery:
        delivery["target"] = delivery.pop("chat_id")
    return normalize_record({
        "id": automation_id,
        "name": "夜间巡检",
        "enabled": True,
        "trigger": {"kind": "interval", "every_seconds": 3600},
        "payload": {"kind": "agent_turn", "message": "巡检"},
        "delivery": {"mode": "none", **delivery},
    })


def _service(tmp_path: Path, sender=None, bots=None) -> tuple[BotDeliveryService, BotDeliveryLedger]:
    ledger = BotDeliveryLedger(tmp_path / "bot-delivery.sqlite")
    return BotDeliveryService(ledger, sender=sender, bots=bots), ledger


def _target(**overrides: Any) -> dict[str, Any]:
    return {
        "provider": "telegram", "bot_id": "bot-1", "chat_id": "chat-1",
        "thread_id": "", "root_message_id": "root-1", **overrides,
    }


@pytest.mark.asyncio
async def test_normal_terminal_result_is_pushed_once(tmp_path: Path) -> None:
    sender = FakeSender()
    service, ledger = _service(tmp_path, sender)
    outcome = {"run_id": "run-1", "status": "ok", "result": {"text": "巡检完成"}}
    first = await service.deliver_outcome(_record(**_target()), outcome)
    assert first["status"] == "sent"
    assert first["attempts"] == 1
    assert sender.calls[0]["channel"] == "telegram"
    assert sender.calls[0]["chat_id"] == "chat-1"
    assert sender.calls[0]["text"] == "巡检完成"
    assert sender.calls[0]["key"] == delivery_idempotency_key("auto-1", "run-1", _target())
    row = ledger.run("auto-1", "run-1")
    assert row["status"] == "sent" and row["delivery_key"] == sender.calls[0]["key"]


@pytest.mark.asyncio
async def test_duplicate_terminal_event_does_not_resend(tmp_path: Path) -> None:
    sender = FakeSender()
    service, ledger = _service(tmp_path, sender)
    outcome = {"run_id": "run-1", "status": "ok", "result": {"text": "完成"}}
    assert (await service.deliver_outcome(_record(**_target()), outcome))["status"] == "sent"
    replay = await service.deliver_outcome(_record(**_target()), outcome)
    assert replay["status"] == "duplicate"
    assert len(sender.calls) == 1
    # A different run is a different delivery.
    assert (await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-2", "status": "ok", "result": {"text": "第二次"}},
    ))["status"] == "sent"
    assert len(sender.calls) == 2
    assert ledger.pending_count() == 0


@pytest.mark.asyncio
async def test_retryable_failure_retries_once_then_fails(tmp_path: Path) -> None:
    sender = FakeSender([
        SendResult(ok=False, error="429 rate limited", retryable=True),
        SendResult(ok=True, message_id="m-2"),
    ])
    service, ledger = _service(tmp_path, sender)
    result = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-1", "status": "ok", "result": "ok"},
    )
    assert result["status"] == "sent" and result["attempts"] == 2
    assert ledger.run("auto-1", "run-1")["status"] == "sent"


@pytest.mark.asyncio
async def test_permanent_failure_is_recorded_and_can_be_retried(tmp_path: Path) -> None:
    sender = FakeSender([SendResult(ok=False, error="chat not found", retryable=False)])
    service, ledger = _service(tmp_path, sender)
    result = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-1", "status": "error", "error": "boom"},
    )
    assert result["status"] == "failed" and result["reason"] == "send_failed"
    row = ledger.run("auto-1", "run-1")
    assert row["status"] == "failed" and row["error"] == "chat not found"

    # A replayed terminal event does not resend a failed attempt.
    replay_sender = FakeSender([SendResult(ok=True, message_id="m-x")])
    replay = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-1", "status": "ok", "result": "done"},
        sender=replay_sender,
    )
    assert replay["status"] == "duplicate"
    assert replay_sender.calls == []

    # An explicit operator retry may re-claim the failed row.
    retry_sender = FakeSender([SendResult(ok=True, message_id="m-3")])
    retried = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-1", "status": "ok", "result": "done"},
        sender=retry_sender, retry_failed=True,
    )
    assert retried["status"] == "sent"
    assert len(retry_sender.calls) == 1


@pytest.mark.asyncio
async def test_cancelled_run_sends_cancel_notice(tmp_path: Path) -> None:
    sender = FakeSender()
    service, _ = _service(tmp_path, sender)
    result = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-cancel", "status": "cancelled", "result": ""},
    )
    assert result["status"] == "sent"
    assert "已取消" in sender.calls[0]["text"]


@pytest.mark.asyncio
async def test_no_channel_and_no_target_are_failures_not_sends(tmp_path: Path) -> None:
    service, ledger = _service(tmp_path, sender=None)
    no_channel = await service.deliver_outcome(
        _record(**_target()), {"run_id": "run-1", "status": "ok", "result": "x"},
    )
    assert no_channel["status"] == "failed" and no_channel["reason"] == "no-channel"
    assert ledger.run("auto-1", "run-1")["status"] == "failed"

    # mode none + no watch -> not handled at all.
    bare = await service.deliver_outcome(
        _record(), {"run_id": "run-2", "status": "ok", "result": "x"},
    )
    assert bare == {"handled": False, "status": "no_target", "automation_id": "auto-1"}

    # Missing run id refuses rather than risking a duplicate.
    missing = await service.deliver_outcome(
        _record(**_target()), {"status": "ok", "result": "x"},
    )
    assert missing["status"] == "failed" and missing["reason"] == "missing_run_id"


@pytest.mark.asyncio
async def test_watch_registered_before_dispatch_supplies_target(tmp_path: Path) -> None:
    sender = FakeSender()
    service, ledger = _service(tmp_path, sender)
    watch = ledger.register_watch("auto-1", _target(thread_id="topic-7"))
    assert watch["state"] == "watching"
    # The record itself has no delivery; the pre-dispatch watch is the target.
    result = await service.deliver_outcome(
        _record(), {"run_id": "run-9", "status": "ok", "result": {"text": "论坛回复"}},
    )
    assert result["status"] == "sent"
    assert sender.calls[0]["chat_id"] == "chat-1"
    assert sender.calls[0]["thread_id"] == "topic-7"
    ledger.set_watch_state("auto-1", "disabled")
    assert (await service.deliver_outcome(
        _record(), {"run_id": "run-10", "status": "ok", "result": "x"},
    ))["status"] == "no_target"


@pytest.mark.asyncio
async def test_disabled_or_mismatched_bot_is_not_delivered(tmp_path: Path) -> None:
    bots = BotStore(tmp_path / "bots.sqlite")
    bot = bots.create_bot({"name": "Bot", "provider": "telegram"})
    code = bots.issue_bind_code(bot["id"])["code"]
    bots.bind(bot["id"], code, provider_user_id="user-1", chat_id="chat-1")
    sender = FakeSender()
    service, _ = _service(tmp_path, sender, bots=bots)

    mismatch = await service.deliver_outcome(
        _record(provider="telegram", bot_id=bot["id"], target="other-chat"),
        {"run_id": "run-1", "status": "ok", "result": "x"},
    )
    assert mismatch["status"] == "failed" and mismatch["reason"] == "bot_unavailable"
    assert not sender.calls

    # A bound group/topic chat is a valid target even though BotState.chat_id
    # is the private DM: the group session authorizes it.
    bots.bind_group(bot["id"], "group-1", thread_id="topic-7", task_id="g-task")
    grouped = await service.deliver_outcome(
        _record(provider="telegram", bot_id=bot["id"], target="group-1"),
        {"run_id": "run-group", "status": "ok", "result": "群结果"},
    )
    assert grouped["status"] == "sent"
    assert sender.calls[-1]["chat_id"] == "group-1"

    bots.update_bot(bot["id"], {"enabled": False})
    disabled = await service.deliver_outcome(
        _record(provider="telegram", bot_id=bot["id"], target="chat-1"),
        {"run_id": "run-2", "status": "ok", "result": "x"},
    )
    assert disabled["status"] == "failed" and "停用" in disabled["error"]


def test_terminal_text_includes_failure_and_cancel() -> None:
    record = {"id": "a", "name": "日报"}
    assert terminal_text(record, {"status": "ok", "result": {"text": "ok"}}) == "ok"
    failed = terminal_text(record, {"status": "error", "error": "timeout"})
    assert "失败" in failed and "timeout" in failed
    assert "已取消" in terminal_text(record, {"status": "cancelled"})


def test_bot_delivery_watch_http_surface(tmp_path: Path) -> None:
    from atlas.api import automation_router

    store = AutomationStore(tmp_path / "automations.toml")
    engine = AutomationEngine(store)
    previous = set_automation_engine(engine)
    automation = store.put(normalize_record({
        "id": "auto-http", "name": "HTTP", "enabled": True,
        "trigger": {"kind": "interval", "every_seconds": 60},
        "payload": {"kind": "agent_turn", "message": "x"},
    }))
    automation_router.set_bot_delivery_ledger(BotDeliveryLedger(tmp_path / "watch.sqlite"))
    app = FastAPI()
    app.include_router(automation_router.automation_router)
    client = TestClient(app)
    created = client.post(f"/api/automations/{automation['id']}/bot-delivery", json={
        "provider": "telegram", "bot_id": "bot-1", "chat_id": "chat-1",
    })
    assert created.status_code == 201, created.text
    assert created.json()["watch"]["chat_id"] == "chat-1"
    body = client.get(f"/api/automations/{automation['id']}/bot-delivery").json()
    assert body["watch"]["bot_id"] == "bot-1" and body["runs"] == []
    assert client.delete(f"/api/automations/{automation['id']}/bot-delivery").json()["deleted"] is True
    assert client.post("/api/automations/missing/bot-delivery", json={
        "provider": "telegram", "bot_id": "b", "chat_id": "c",
    }).status_code == 404
    automation_router.set_bot_delivery_ledger(None)
    set_automation_engine(previous)


@pytest.mark.asyncio
async def test_cron_create_from_bot_session_persists_delivery_and_watch(tmp_path: Path) -> None:
    from atlas.automation.chat_tools import dispatch_cron_tool

    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"))
    ledger = BotDeliveryLedger(tmp_path / "watch.sqlite")
    created = await dispatch_cron_tool(
        "CronCreate",
        {"name": "群提醒", "schedule": "every 1 hour", "prompt": "检查"},
        engine=engine,
        delivery_target=_target(thread_id="topic-1"),
        bot_delivery=ledger,
    )
    assert created["ok"] is True
    record = engine.store.get(created["automation"]["id"])
    assert record["delivery"]["mode"] == "bot"
    assert record["delivery"]["bot_id"] == "bot-1"
    assert record["delivery"]["target"] == "chat-1"
    assert record["delivery"]["thread_id"] == "topic-1"
    watch = ledger.watch(record["id"])
    assert watch is not None and watch["thread_id"] == "topic-1"
    # JSON serialization of the persisted delivery shape stays flat.
    assert json.loads(json.dumps(record["delivery"]))["provider"] == "telegram"