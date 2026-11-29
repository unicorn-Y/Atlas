"""Off-peak ticket ledger, pause/resume and resident-execution handoff."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import automation_router
from atlas.offpeak_ticket import (
    ERROR_EXPIRED,
    OffpeakTicketStore,
    TicketError,
    TicketUnavailableError,
)


def _store(tmp_path: Path) -> OffpeakTicketStore:
    return OffpeakTicketStore(tmp_path / "offpeak-tickets.sqlite")


def test_availability_and_issue_queue_positions(tmp_path: Path) -> None:
    store = _store(tmp_path)
    availability = store.availability()
    assert availability["take_number"] is True
    first = store.issue("task-1")
    assert first["state"] == "ready"
    assert first["queue_position"] == 1
    second = store.issue("task-2")
    assert second["queue_position"] == 2
    # Existing task returns the same live ticket.
    assert store.issue("task-1")["id"] == first["id"]


def test_concurrency_cap_disables_take_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_OFFPEAK_TICKET_CONCURRENCY", "1")
    store = _store(tmp_path)
    store.issue("task-1")
    availability = store.availability()
    assert availability["take_number"] is False
    with pytest.raises(TicketUnavailableError):
        store.issue("task-2")


def test_pause_resume_settle_and_expiry(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("task-1", ttl_seconds=60)
    active = store.activate(ticket["id"])
    assert active["state"] == "active"
    paused = store.pause(ticket["id"], reason="user")
    assert paused["state"] == "paused" and paused["pause_reason"] == "user"
    resumed = store.resume(ticket["id"], ttl_seconds=60)
    assert resumed["state"] == "ready"
    assert resumed["resume_count"] == 1
    settled = store.settle(ticket["id"], outcome="done")
    assert settled["state"] == "settled"
    assert store.status(ticket["id"])["error_code"] == 3106

    expired = store.issue("task-2", ttl_seconds=30)
    # Force expiry without sleeping: rewrite expires_at.
    import sqlite3
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE offpeak_tickets SET expires_at=? WHERE id=?", (time.time() - 1, expired["id"]))
    assert store.status(expired["id"])["state"] == "expired"
    assert store.status(expired["id"])["error_code"] == ERROR_EXPIRED
    replacement = store.retake("task-2")
    assert replacement["id"] != expired["id"]
    assert replacement["state"] == "ready"


def test_resident_execution_handoff(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("resident-task", ttl_seconds=60)
    resident = store.register_resident(ticket["id"], renewal_id="renew-1")
    assert resident["state"] == "resident"
    renewed = store.resident_event(ticket["id"], "ticket_needed", detail="renew")
    assert renewed["resident"]["state"] == "resident"
    assert renewed["ticket"]["task_id"] == "resident-task"
    takeover = store.resident_event(ticket["id"], "user_takeover")
    assert takeover["resident"]["state"] == "user_takeover"
    assert takeover["ticket"]["state"] == "paused"
    released = store.resident_event(ticket["id"], "ticket_released")
    assert released["resident"]["state"] == "ticket_released"
    with pytest.raises(TicketError, match="未知"):
        store.resident_event(ticket["id"], "explode")


def test_ticket_http_surface(tmp_path: Path) -> None:
    automation_router.set_offpeak_ticket_store(_store(tmp_path))
    app = FastAPI()
    app.include_router(automation_router.automation_router)
    client = TestClient(app)

    availability = client.get("/api/automations/offpeak/availability")
    assert availability.status_code == 200 and availability.json()["take_number"] is True
    created = client.post("/api/automations/offpeak/tickets", json={"task_id": "http-task"})
    assert created.status_code == 201, created.text
    ticket = created.json()["ticket"]
    assert client.post(f"/api/automations/offpeak/tickets/{ticket['id']}/pause", json={"reason": "ui"}).status_code == 200
    assert client.post(f"/api/automations/offpeak/tickets/{ticket['id']}/resume", json={}).status_code == 200
    listing = client.get("/api/automations/offpeak/tickets").json()
    assert listing["count"] >= 1
    automation_router.set_offpeak_ticket_store(None)
