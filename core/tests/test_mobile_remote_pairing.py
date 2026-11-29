"""Mobile remote pairing wizard, task-view projection and attachment selection."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import remote_access as ra
from atlas.api.app_services import AppServices
from atlas.api.remote_router import publish_remote_event
from atlas.api.remote_router import router as remote_router
from atlas.api.runtime import RuntimeManager
from atlas.remote import attachments as remote_attachments
from atlas.remote import connections as remote_connections
from atlas.remote import pairing_wizard as remote_pairing_wizard
from atlas.remote import task_view as remote_task_view

pytestmark = pytest.mark.unit


class StubMemory:
    def __init__(self) -> None:
        self.items = [
            {"id": "conv-a", "title": "Session A", "workspace": "/tmp/a", "preview": "a"},
            {"id": "conv-b", "title": "Session B", "workspace": "/tmp/b", "preview": "b"},
        ]

    async def list_conversations(self, limit=None):
        return [dict(item) for item in self.items]

    async def get_conversation(self, conversation_id):
        return next((dict(item) for item in self.items if item["id"] == conversation_id), None)

    async def create_conversation(self, title="New Conversation"):
        conversation_id = f"conv-{len(self.items) + 1}"
        self.items.append({"id": conversation_id, "title": title, "workspace": "", "preview": ""})
        return conversation_id


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    remote_connections.reset_for_tests()
    remote_attachments.reset_for_tests()
    remote_pairing_wizard.reset_for_tests()
    remote_task_view.reset_for_tests()
    yield
    ra._reset_state_for_tests()
    remote_connections.reset_for_tests()
    remote_attachments.reset_for_tests()
    remote_pairing_wizard.reset_for_tests()
    remote_task_view.reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.state.services = AppServices(memory=StubMemory(), runtime_mgr=RuntimeManager())
    app.include_router(remote_router)
    return TestClient(app)


def test_pairing_wizard_ticket_is_labeled_expiring_and_single_use() -> None:
    client = _client()
    created = client.post("/api/remote/pairing/wizard", json={
        "device_label": "厨房手机",
        "ttl_seconds": 120,
        "session_ttl_seconds": 3600,
    })
    assert created.status_code == 200, created.text
    ticket = created.json()
    assert ticket["device_label"] == "厨房手机"
    assert ticket["status"] == "waiting"
    assert ticket["expires_at"] > ticket["created_at"]
    assert ticket["url"].endswith(f"/remote/#token={ticket['token']}")
    assert ticket["token"] and len(ticket["token"]) >= 32
    assert ra.remote_token_valid(ticket["token"])
    # The token embedded in the QR is a limited enrollment bearer, not an
    # owner token: it can claim, but it cannot use owner-only control routes.
    assert client.get(
        "/api/remote/status",
        headers={"X-Atlas-Api-Token": ticket["token"]},
    ).status_code == 403

    status = client.get(f"/api/remote/pairing/wizard/{ticket['pairing_id']}")
    assert status.status_code == 200 and status.json()["status"] == "waiting"
    listed = client.get("/api/remote/pairing/wizard").json()["pairings"]
    assert [row["pairing_id"] for row in listed] == [ticket["pairing_id"]]

    claimed = client.post(
        "/api/remote/pairing/claim",
        json={"device_label": "厨房手机", "device_id": "phone-kitchen"},
        headers={"X-Atlas-Api-Token": ticket["token"]},
    )
    assert claimed.status_code == 200, claimed.text
    session = claimed.json()
    assert session["pairing_id"] == ticket["pairing_id"]
    assert session["session_id"] != ticket["session_id"]
    assert session["token"] != ticket["token"]
    assert ra.remote_token_valid(session["token"])
    assert not ra.remote_token_valid(ticket["token"])  # enrollment bearer burned
    assert client.get(
        "/api/remote/tasks",
        headers={"X-Atlas-Api-Token": session["token"]},
    ).status_code == 200

    final = client.get(f"/api/remote/pairing/wizard/{ticket['pairing_id']}").json()
    assert final["status"] == "claimed"
    assert final["session_id"] == session["session_id"]
    assert final["claimed_device_id"] == "phone-kitchen"

    replay = client.post(
        "/api/remote/pairing/claim",
        json={"device_id": "phone-kitchen"},
        headers={"X-Atlas-Api-Token": ticket["token"]},
    )
    assert replay.status_code == 401


def test_pairing_wizard_is_owner_only() -> None:
    client = _client()
    limited = ra.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "conv-a"},
                 "actions": ["conversations/read"]}],
    )
    denied = client.post(
        "/api/remote/pairing/wizard",
        json={"device_label": "phone"},
        headers={"X-Atlas-Api-Token": limited["token"]},
    )
    assert denied.status_code == 403


def test_pairing_wizard_store_expires_and_cancels() -> None:
    now = [1_000.0]
    store = remote_pairing_wizard.PairingWizardStore(clock=lambda: now[0])
    expired = store.create("phone", ttl_seconds=60, session_ttl_seconds=600)
    now[0] += 61
    with pytest.raises(remote_pairing_wizard.PairingWizardError) as error:
        store.claim(expired["session_id"])
    assert error.value.reason == "expired"

    now[0] = 2_000.0
    active = store.create("tablet", ttl_seconds=120, session_ttl_seconds=600)
    cancelled = store.cancel(active["pairing_id"])
    assert cancelled["status"] == "revoked"
    with pytest.raises(remote_pairing_wizard.PairingWizardError) as error:
        store.claim(active["session_id"])
    assert error.value.reason == "revoked"


def test_task_view_projection_unread_and_expected_unread_cas() -> None:
    now = [1_700_000_000.0]
    store = remote_task_view.TaskViewStore(
        clock=lambda: now[0], epoch_factory=lambda: 7,
    )
    first = store.project("session:s1", [
        {"id": "conv-a", "title": "A", "workspace": "/a", "status": "idle"},
    ])
    assert first["epoch"] == 7
    assert first["seq"] == 1
    assert first["unread_count"] == 0

    store.note_event("conv-a", "run.completed", {})
    after = store.snapshot("session:s1")
    assert after["seq"] == 2
    task = after["tasks"][0]
    assert task["status"] == "completed"
    assert task["unread_at"] == 1_700_000_000_000
    assert after["unread_count"] == 1

    stale = store.mark_read("session:s1", [{
        "task_id": "conv-a", "expected_unread_at": task["unread_at"] - 1,
    }])
    assert stale["results"][0]["reason"] == "stale"
    assert stale["unread_count"] == 1

    marked = store.mark_read("session:s1", [{
        "task_id": "conv-a", "expected_unread_at": task["unread_at"],
    }])
    assert marked["results"][0] == {
        "task_id": "conv-a", "ok": True, "reason": "marked",
    }
    assert marked["unread_count"] == 0
    assert marked["seq"] == 3

    repeat = store.mark_read("session:s1", [{"task_id": "conv-a"}])
    assert repeat["results"][0]["reason"] == "already-read"
    assert repeat["seq"] == 3


def test_task_view_ignores_unread_for_the_task_open_on_the_phone() -> None:
    store = remote_task_view.TaskViewStore(clock=lambda: 10.0, epoch_factory=lambda: 1)
    store.project("session:s1", [{"id": "conv-a", "title": "A", "status": "running"}])
    store.set_view("session:s1", {"task_id": "conv-a", "workspace": "/a"})
    store.note_event("conv-a", "run.completed", {})
    snapshot = store.snapshot("session:s1")
    assert snapshot["tasks"][0]["status"] == "completed"
    assert snapshot["tasks"][0]["unread_at"] is None


def test_task_view_http_snapshot_mark_read_and_event_projection() -> None:
    client = _client()
    first = client.get("/api/remote/task-view")
    assert first.status_code == 200, first.text
    view = first.json()
    assert view["type"] == "task-view.snapshot"
    assert [task["id"] for task in view["tasks"]] == ["conv-a", "conv-b"]
    assert view["unread_count"] == 0

    assert publish_remote_event(
        "run.completed", {"conversation_id": "conv-a"},
        [{"kind": "session", "id": "conv-a"}],
    )["subscribers"] == 0
    after = client.get("/api/remote/task-view").json()
    task = next(row for row in after["tasks"] if row["id"] == "conv-a")
    assert task["unread_at"] is not None
    assert after["unread_count"] == 1

    marked = client.post("/api/remote/task-view/mark-read", json={
        "task_id": "conv-a", "expected_unread_at": task["unread_at"],
    })
    assert marked.status_code == 200, marked.text
    payload = marked.json()
    assert payload["unread_count"] == 0
    assert payload["results"][0]["reason"] == "marked"


def test_task_view_websocket_snapshot_then_delta() -> None:
    client = _client()
    session = ra.create_remote_session(600)
    with client.websocket_connect(
        "/ws/remote/task-view", subprotocols=["atlas", session["token"]],
    ) as socket:
        snapshot = socket.receive_json()
        assert snapshot["type"] == "task-view.snapshot"
        assert [task["id"] for task in snapshot["tasks"]] == ["conv-a", "conv-b"]
        publish_remote_event(
            "run.failed", {},
            [{"kind": "session", "id": "conv-b"}],
        )
        delta = socket.receive_json()
        assert delta["type"] == "task-view.update"
        assert delta["seq"] == snapshot["seq"] + 1
        assert delta["tasks"][0]["id"] == "conv-b"
        assert delta["tasks"][0]["unread_at"] is not None


def test_attachment_selection_round_trip(tmp_path) -> None:
    client = _client()
    created = client.post("/api/remote/attachments", json={"workspace": str(tmp_path)})
    assert created.status_code == 200, created.text
    attachment_id = created.json()["attachment"]["attachmentId"]

    selected = client.post(f"/api/remote/attachments/{attachment_id}/select")
    assert selected.status_code == 200
    assert selected.json()["selected"] is True
    listed = client.get("/api/remote/attachments").json()
    assert listed["selected_attachment_id"] == attachment_id

    assert client.delete(f"/api/remote/attachments/{attachment_id}").status_code == 200
    assert client.get("/api/remote/attachments").json()["selected_attachment_id"] is None


def test_mobile_page_exposes_pairing_task_view_and_attachment_contract() -> None:
    client = _client()
    html = client.get("/remote").text
    assert "/api/remote/pairing/claim" in html
    assert "/api/remote/task-view" in html
    assert "/api/remote/task-view/mark-read" in html
    assert "/ws/remote/task-view" in html
    assert "attachment_id" in html
