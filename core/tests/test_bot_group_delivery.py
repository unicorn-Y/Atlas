"""Bot group-result delivery ledger semantics."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.channels.group_delivery import GroupResultLedger


def _ledger(tmp_path: Path) -> GroupResultLedger:
    return GroupResultLedger(tmp_path / "group-results.sqlite")


def test_record_reconcile_resend_and_invalidate(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    row = ledger.record(
        bot_id="bot-1", chat_id="group-1", task_id="task-1",
        authorization_id="auth-1", thread_id="thread-1", root_message_id="root-1",
        summary="done",
    )
    assert row["status"] == "unknown"
    assert ledger.attach_delivery(row["id"], "key-1")["delivery_key"] == "key-1"

    sent = ledger.reconcile(row["id"], delivery_status="delivered")
    assert sent["status"] == "sent"
    with pytest.raises(ValueError, match="already sent"):
        ledger.resend(row["id"])

    failed = ledger.record(bot_id="bot-1", chat_id="group-1", task_id="task-2")
    ledger.mark_failed(failed["id"], "network down")
    resent = ledger.resend(failed["id"])
    assert resent["status"] == "unknown"
    assert resent["attempts"] == 1

    invalid = ledger.record(bot_id="bot-1", chat_id="group-1", task_id="task-3")
    assert ledger.reconcile(invalid["id"], authorization_valid=False)["status"] == "invalidated"

    assert len(ledger.list(bot_id="bot-1")) == 3
    assert len(ledger.list(bot_id="bot-1", status="sent")) == 1


def test_reconcile_dead_delivery_is_final_failure(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    row = ledger.record(bot_id="bot", chat_id="chat", task_id="t")
    result = ledger.reconcile(row["id"], delivery_status="dead")
    assert result["status"] == "failed"
    assert "dead" in result["last_error"]


def test_group_result_http_surface(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api import channel_router

    channel_router.set_group_result_ledger(_ledger(tmp_path))
    app = FastAPI()
    app.include_router(channel_router.router)
    client = TestClient(app)
    created = client.post("/api/channels/group-results", json={
        "bot_id": "bot-1", "chat_id": "group-1", "task_id": "task-1",
    })
    assert created.status_code == 201, created.text
    result_id = created.json()["result"]["id"]
    assert client.get("/api/channels/group-results?bot_id=bot-1").json()["count"] == 1
    reconciled = client.post(f"/api/channels/group-results/{result_id}/reconcile", json={
        "delivery_status": "delivered",
    })
    assert reconciled.json()["result"]["status"] == "sent"
    assert client.post(f"/api/channels/group-results/{result_id}/resend").status_code == 409
    channel_router.set_group_result_ledger(None)
