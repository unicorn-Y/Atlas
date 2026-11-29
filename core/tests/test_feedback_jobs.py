"""Recoverable feedback submit jobs, attachment removal and the 9-state flow."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config
from atlas.api.feedback_tickets_router import router as tickets_router
from atlas.feedback import tickets

pytestmark = pytest.mark.unit


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    return root


@pytest.fixture()
def client(data_root) -> TestClient:
    app = FastAPI()
    app.include_router(tickets_router)
    return TestClient(app)


def _attachment(data_root, name: str = "run.log", text: str = "hello") -> str:
    path = data_root / "data" / "logs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_job_runs_to_done_and_creates_ticket_with_attachments(
    client: TestClient, data_root
) -> None:
    attachment = _attachment(data_root)
    created = client.post(
        "/api/feedback/tickets/jobs",
        json={
            "title": "后台提交的工单",
            "body": "来自可恢复任务。",
            "category": "bug",
            "attachments": [attachment],
        },
    )
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["phase"] == "queued"
    assert job["id"].startswith("fj_")

    # TestClient drains Starlette background tasks before the request returns.
    done = client.get(f"/api/feedback/tickets/jobs/{job['id']}").json()
    assert done["phase"] == "done", done
    assert done["progress"] == 100
    assert done["ticket_id"]

    ticket = client.get(f"/api/feedback/tickets/{done['ticket_id']}").json()
    assert ticket["title"] == "后台提交的工单"
    assert ticket["status"] == "open"
    assert ticket["attachment_paths"] == [attachment]

    events = client.get(
        f"/api/feedback/tickets/{ticket['id']}/events"
    ).json()["items"]
    assert {event["kind"] for event in events} >= {"created", "attachment"}


def test_queued_job_cancels_before_creating_a_ticket(data_root) -> None:
    store = tickets.TicketStore()
    job = store.create_submit_job(title="会被取消", body="", category="bug")
    cancelled = store.cancel_submit_job(job["id"])
    assert cancelled["phase"] == "cancelled"
    assert cancelled["cancel_requested"] is True

    processed = store.process_submit_job(job["id"])
    assert processed["phase"] == "cancelled"
    assert processed["ticket_id"] is None
    assert store.list_tickets()["count"] == 0


def test_interrupted_job_resumes_after_restart(data_root) -> None:
    store = tickets.TicketStore()
    job = store.create_submit_job(title="恢复提交", body="", category="feature")
    # Simulate a process that died after claiming the job but before the ticket.
    with sqlite3.connect(store.database) as db:
        db.execute(
            "UPDATE feedback_submit_jobs SET phase = 'preparing', progress = 10 WHERE id = ?",
            (job["id"],),
        )
        db.commit()

    resumed = tickets.resume_existing_submit_jobs()
    # The helper only sees an existing database; one interrupted job is finished.
    assert len(resumed) == 1
    assert resumed[0]["phase"] == "done"
    assert store.get_submit_job(job["id"])["phase"] == "done"
    listed = store.list_tickets()
    assert listed["count"] == 1
    assert listed["items"][0]["title"] == "恢复提交"


def test_job_create_rejects_invalid_attachment_path(client: TestClient) -> None:
    response = client.post(
        "/api/feedback/tickets/jobs",
        json={"title": "坏的附件", "attachments": ["C:/outside/atlas/missing.log"]},
    )
    assert response.status_code == 422
    assert client.get("/api/feedback/tickets/jobs").json()["count"] == 0


def test_remove_attachment_endpoint_keeps_the_file(client: TestClient, data_root) -> None:
    attachment = _attachment(data_root, "remove-me.log")
    ticket = client.post(
        "/api/feedback/tickets", json={"title": "移除附件"}
    ).json()
    added = client.post(
        f"/api/feedback/tickets/{ticket['id']}/attachments",
        json={"path": attachment},
    ).json()
    assert added["attachment_paths"] == [attachment]

    removed = client.delete(
        f"/api/feedback/tickets/{ticket['id']}/attachments",
        params={"path": attachment},
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["attachment_paths"] == []
    # The referenced file is untouched; only the reference was removed.
    assert (data_root / "data" / "logs" / "remove-me.log").is_file()

    missing = client.delete(
        f"/api/feedback/tickets/{ticket['id']}/attachments",
        params={"path": attachment},
    )
    assert missing.status_code == 422


def test_nine_status_flow_keeps_legacy_values_valid(client: TestClient) -> None:
    ticket_id = client.post(
        "/api/feedback/tickets", json={"title": "九态流转"}
    ).json()["id"]

    for target in ("planned", "deferred", "pending_confirmation", "duplicate"):
        response = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": target})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == target

    assert client.put(
        f"/api/feedback/tickets/{ticket_id}", json={"status": "rejected"}
    ).json()["status"] == "rejected"
    # rejected is terminal except for an explicit reopen, like closed.
    blocked = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": "planned"})
    assert blocked.status_code == 409
    assert client.put(
        f"/api/feedback/tickets/{ticket_id}", json={"status": "open"}
    ).json()["status"] == "open"
    # The original four values still round-trip.
    for target in ("in_progress", "resolved", "closed"):
        response = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": target})
        assert response.status_code == 200, response.text

    assert client.put(
        f"/api/feedback/tickets/{ticket_id}", json={"status": "unknown_state"}
    ).status_code == 422