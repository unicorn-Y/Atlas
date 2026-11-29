"""Off-peak ticket batch status, settlement outbox, resident supervisor."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import automation_router
from atlas.offpeak_ticket import (
    ERROR_NOT_FOUND,
    OffpeakTicketStore,
    ResidentSupervisor,
    TicketError,
    TicketNotFoundError,
)


def _store(tmp_path: Path) -> OffpeakTicketStore:
    return OffpeakTicketStore(tmp_path / "offpeak-tickets.sqlite")


class FakeExecutor:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def start(self, task_id: str, ticket: dict[str, Any]) -> None:
        self.events.append(("start", task_id, ticket["id"]))

    async def renew(self, task_id: str, ticket: dict[str, Any], old: str) -> None:
        self.events.append(("renew", task_id, ticket["id"], old))

    def on_user_takeover(self, ticket_id: str) -> None:
        self.events.append(("takeover", ticket_id))

    async def on_ticket_released(self, ticket_id: str) -> None:
        self.events.append(("released", ticket_id))

    def stop(self, ticket_id: str, reason: str) -> None:
        self.events.append(("stop", ticket_id, reason))


def test_batch_status_includes_next_poll_and_error_codes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("task-1", ttl_seconds=60)
    import sqlite3

    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE offpeak_tickets SET expires_at=? WHERE id=?", (time.time() - 1, ticket["id"]))
    batch = store.batch_status([ticket["id"], "missing"])
    assert batch["count"] == 2
    assert batch["expired"] == 1 and batch["not_found"] == 1
    assert batch["next_poll_after"] > time.time()
    assert batch["tickets"][0]["error_code"] == 3102
    assert batch["tickets"][1]["error_code"] == ERROR_NOT_FOUND


def test_settlement_outbox_ack_fail_and_idempotency(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("task-1", ttl_seconds=60)
    queued = store.queue_settlement(ticket["id"], outcome="done")
    assert queued["state"] == "pending" and queued["outcome"] == "done"
    assert len(store.list_settlements(state="pending")) == 1
    acked = store.ack_settlement(ticket["id"])
    assert acked["state"] == "acked"
    assert store.list_settlements(state="pending") == []
    with pytest.raises(TicketNotFoundError):
        store.ack_settlement("missing")

    failed = store.fail_settlement(ticket["id"], error="sink down")
    assert failed["state"] == "failed" and failed["last_error"] == "sink down"

    combined = store.settle_and_queue(ticket["id"], outcome="completed")
    assert combined["ticket"]["state"] == "settled"
    assert combined["settlement"]["state"] == "pending"


@pytest.mark.asyncio
async def test_resident_supervisor_lifecycle(tmp_path: Path) -> None:
    store = _store(tmp_path)
    executor = FakeExecutor()
    supervisor = ResidentSupervisor(store, executor, renew_before_seconds=120)
    ticket = store.issue("resident-task", ttl_seconds=600)
    started = await supervisor.start(ticket["id"], renewal_id="renew-1")
    assert started["resident"]["state"] == "resident"
    assert executor.events[0] == ("start", "resident-task", ticket["id"])

    # Not near expiry -> no renewal.
    assert await supervisor.tick() == []
    # Force near expiry -> replacement ticket handed to the executor.
    import sqlite3

    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE offpeak_tickets SET expires_at=? WHERE id=?", (time.time() + 5, ticket["id"]))
    renewed = await supervisor.tick()
    assert renewed[0]["event"] == "ticket_renewed"
    assert executor.events[-1][0] == "renew"
    assert renewed[0]["replacement"]["task_id"] == "resident-task"

    takeover = await supervisor.handle(ticket["id"], "user_takeover")
    assert takeover["resident"]["state"] == "user_takeover"
    assert ("takeover", ticket["id"]) in executor.events

    released = await supervisor.handle(ticket["id"], "ticket_released")
    assert released["resident"]["state"] == "ticket_released"
    assert ("released", ticket["id"]) in executor.events

    completed = await supervisor.handle(ticket["id"], "completed")
    assert completed["resident"]["state"] == "completed"
    assert ("stop", ticket["id"], "completed") in executor.events
    assert ticket["id"] not in supervisor.status()["running"]


@pytest.mark.asyncio
async def test_resident_supervisor_replaces_expired_ticket(tmp_path: Path) -> None:
    store = _store(tmp_path)
    supervisor = ResidentSupervisor(store, FakeExecutor(), renew_before_seconds=60)
    ticket = store.issue("task-2", ttl_seconds=60)
    await supervisor.start(ticket["id"])
    import sqlite3

    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE offpeak_tickets SET expires_at=? WHERE id=?", (time.time() - 1, ticket["id"]))
    events = await supervisor.tick()
    assert events and events[0]["event"] == "ticket_replaced"
    assert events[0]["replacement"]["state"] == "ready"

    # Active ticket close to expiry renews the executor through the ledger.
    store.activate(events[0]["replacement"]["id"])
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE offpeak_tickets SET expires_at=? WHERE id=?", (time.time() + 5, events[0]["replacement"]["id"]))
    assert (await supervisor.tick())[0]["event"] == "ticket_renewed"


@pytest.mark.asyncio
async def test_supervisor_rejects_unknown_event(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("task-3")
    supervisor = ResidentSupervisor(store)
    await supervisor.start(ticket["id"])
    with pytest.raises(TicketError, match="未知"):
        await supervisor.handle(ticket["id"], "explode")
    stopped = await supervisor.stop(ticket["id"])
    assert stopped["resident"]["state"] == "ticket_released"
    assert (await supervisor.stop(ticket["id"]))["event"] == "stopped"  # idempotent


def test_snapshot_joins_ticket_resident_and_settlement(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ticket = store.issue("task-1", ttl_seconds=60)
    store.register_resident(ticket["id"])
    store.queue_settlement(ticket["id"])
    snapshot = store.snapshot(["task-1"])
    assert snapshot["availability"]["take_number"] is True
    assert snapshot["tickets"][0]["task_id"] == "task-1"
    assert snapshot["residents"][ticket["id"]]["state"] == "resident"
    assert snapshot["settlements"][0]["ticket_id"] == ticket["id"]
    assert store.snapshot(["other"])["tickets"] == []


def test_offpeak_ticket_http_batch_outbox_and_supervisor(tmp_path: Path) -> None:
    store = _store(tmp_path)
    supervisor = ResidentSupervisor(store, FakeExecutor())
    automation_router.set_offpeak_ticket_store(store)
    automation_router.set_offpeak_supervisor(supervisor)
    app = FastAPI()
    app.include_router(automation_router.automation_router)
    client = TestClient(app)

    ticket = client.post("/api/automations/offpeak/tickets", json={"task_id": "http"}).json()["ticket"]
    batch = client.post("/api/automations/offpeak/tickets/status", json={"ticket_ids": [ticket["id"]]})
    assert batch.status_code == 200 and batch.json()["count"] == 1
    client.post("/api/automations/offpeak/tickets", json={"task_id": "http-2"})  # second live ticket
    client.post(f"/api/automations/offpeak/tickets/{ticket['id']}/settle", json={"outcome": "done"})

    supervised = client.post(f"/api/automations/offpeak/residents/{ticket['id']}/supervise", json={})
    assert supervised.status_code == 200
    tick = client.post("/api/automations/offpeak/supervisor/tick")
    assert tick.status_code == 200 and tick.json()["count"] >= 0
    status = client.get("/api/automations/offpeak/supervisor").json()
    assert "running" in status and "events" in status
    snapshot = client.get("/api/automations/offpeak/snapshot").json()
    assert "availability" in snapshot and "tickets" in snapshot

    automation_router.set_offpeak_ticket_store(None)
    automation_router.set_offpeak_supervisor(None)