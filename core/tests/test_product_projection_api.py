"""Backend-authoritative ProductProjection: snapshot, revision and HTTP surface."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import product_projection as projection_module
from atlas.api.app_services import AppServices
from atlas.api.product_projection import ProductProjection, router as projection_router
from atlas.engine.kernel.inbox import DurableInbox
from atlas.engine.state.atlas_state import SessionDB
from atlas.runtime.commands import CommandAck, CommandAckLedger
from atlas.safety.approval_service import ApprovalRisk

pytestmark = pytest.mark.unit


class _Memory:
    def __init__(self, conversations: dict[str, dict]):
        self._conversations = conversations

    async def get_conversation(self, conversation_id: str):
        return self._conversations.get(conversation_id)


class _Approvals:
    def pending_requests(self, session_id: str | None = None):
        request = SimpleNamespace(
            id="approval-1",
            session_id="conv-1",
            tool_name="terminal",
            call_id="call-1",
            reason="write outside workspace",
            risk=ApprovalRisk.HIGH,
            operation="execute",
            path_prefix="",
            created_at=1_700_000_000.0,
            arguments={"api_key": "sk-live-supersecret", "command": "echo hi"},
        )
        return (request,)


def _seed_engine(home, conversation_id: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.append_message(conversation_id, "user", "hello", ensure_session=True)
        db.append_message(conversation_id, "assistant", "hi there", ensure_session=True)
        db.append_session_event(conversation_id, "hook.ran", {
            "event": "hook.ran",
            "name": "pre-commit",
            "sourceKind": "project",
            "status": "ok",
            "duration_ms": 12,
            "exit_code": 0,
            "run_id": "run-1",
            "turn_id": "turn-1",
            # Must never leak through the whitelist:
            "stdout": "SECRET STDOUT",
            "command": "rm -rf /",
            "path": "C:/secret",
        })


async def _seed_inbox(home, conversation_id: str) -> None:
    inbox = DurableInbox(home, conversation_id)
    await inbox.inject("queued follow up", lane="next-turn", request_id="queue-1")
    await inbox.set_queue_state(auto_drain=False, pause_reason="manual")


def _services() -> AppServices:
    services = AppServices(
        memory=_Memory({"conv-1": {
            "id": "conv-1", "title": "Projection Test", "created_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:01", "workspace": "C:/work",
            "archived": False, "pinned": True,
        }}),
        approval_service=_Approvals(),
    )
    services.runtime_mgr = SimpleNamespace(runs={})
    return services


@pytest.mark.asyncio
async def test_snapshot_folds_messages_queue_interactions_commands_and_hooks(tmp_path):
    home = tmp_path / "engine"
    _seed_engine(home, "conv-1")
    await _seed_inbox(home, "conv-1")
    command_path = tmp_path / "command-invocations.sqlite3"
    ledger = CommandAckLedger(command_path)
    ledger.record_ack(CommandAck(
        "cmd-1", "accepted", session_id="conv-1", result={"ok": True},
    ))

    projector = ProductProjection()
    services = _services()
    snapshot = await projector.snapshot(
        services, "conv-1", engine_home=home, command_db_path=command_path,
    )
    assert snapshot is not None
    assert snapshot["projectionVersion"] == 1
    assert snapshot["seq"] > 0
    assert snapshot["revision"] >= 1
    assert snapshot["stale"] is False
    assert snapshot["conversation"]["title"] == "Projection Test"
    assert snapshot["window"]["total"] >= 2
    assert [message["content"] for message in snapshot["messages"]] == ["hello", "hi there"]

    queue = snapshot["queue"]
    assert queue["autoDrain"] is False
    assert queue["paused"] is True
    assert queue["pauseReason"] == "manual"
    assert [item["content"] for item in queue["items"]] == ["queued follow up"]
    assert queue["items"][0]["delivery"] == "queue"

    assert [item["request_id"] for item in snapshot["pendingInteractions"]] == ["approval-1"]
    assert "sk-live-supersecret" not in repr(snapshot["pendingInteractions"])
    assert "echo hi" in repr(snapshot["pendingInteractions"])
    assert [item["commandId"] for item in snapshot["commandResults"]] == ["cmd-1"]
    assert snapshot["commandResults"][0]["result"] == {"ok": True}
    assert [hook["payload"]["name"] for hook in snapshot["hooks"]] == ["pre-commit"]
    assert "stdout" not in snapshot["hooks"][0]["payload"]
    assert "command" not in snapshot["hooks"][0]["payload"]
    assert snapshot["availability"]["rewind"]["allowed"] is True


@pytest.mark.asyncio
async def test_revision_is_stable_for_identical_content_and_bumps_on_queue_state(tmp_path):
    home = tmp_path / "engine"
    _seed_engine(home, "conv-1")
    await _seed_inbox(home, "conv-1")
    projector = ProductProjection()
    services = _services()

    first = await projector.snapshot(services, "conv-1", engine_home=home)
    second = await projector.snapshot(services, "conv-1", engine_home=home)
    assert second["revision"] == first["revision"]
    assert second["contentChecksum"] == first["contentChecksum"]

    inbox = DurableInbox(home, "conv-1")
    await inbox.resume_queue()
    third = await projector.snapshot(services, "conv-1", engine_home=home)
    assert third["revision"] > first["revision"]
    assert third["seq"] > first["seq"]
    assert third["queue"]["autoDrain"] is True

    assert await projector.snapshot(services, "missing", engine_home=home) is None


def test_product_projection_router_returns_snapshot_and_not_modified(tmp_path, monkeypatch):
    home = tmp_path / "engine"
    _seed_engine(home, "conv-1")
    asyncio.run(_seed_inbox(home, "conv-1"))
    command_path = tmp_path / "command-invocations.sqlite3"
    monkeypatch.setattr(projection_module, "_engine_home", lambda _home=None: home)
    monkeypatch.setattr(
        projection_module, "_command_db_path", lambda _path=None: command_path,
    )

    app = FastAPI()
    app.state.services = _services()
    app.include_router(projection_router)
    client = TestClient(app)

    response = client.get("/api/conversations/conv-1/product-projection")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["notModified"] is False
    assert body["conversationId"] == "conv-1"
    assert body["queue"]["pauseReason"] == "manual"
    assert body["revision"] >= body["seq"]

    unchanged = client.get(
        "/api/conversations/conv-1/product-projection",
        params={"sinceRevision": body["revision"]},
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["notModified"] is True
    assert unchanged.json()["revision"] == body["revision"]

    revision = client.get("/api/conversations/conv-1/product-projection/revision")
    assert revision.status_code == 200
    assert revision.json()["revision"] == body["revision"]

    missing = client.get("/api/conversations/missing/product-projection")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_incremental_delta_reports_rows_queue_and_resync(tmp_path):
    home = tmp_path / "engine"
    _seed_engine(home, "conv-1")
    await _seed_inbox(home, "conv-1")
    projector = ProductProjection()
    services = _services()
    first = await projector.snapshot(services, "conv-1", engine_home=home)

    inbox = DurableInbox(home, "conv-1")
    await inbox.inject("another queued item", lane="next-turn", request_id="queue-2")
    with SessionDB(db_path=home / "state.db") as db:
        db.append_message("conv-1", "assistant", "a new reply")

    delta = await projector.delta(
        services, "conv-1", since_revision=first["revision"], engine_home=home,
    )
    assert delta is not None
    assert delta["notModified"] is False and delta["resync"] is False
    assert delta["fromRevision"] == first["revision"]
    assert delta["revision"] > first["revision"]
    added = delta["delta"]["messages"]["added"]
    assert [row["content"] for row in added] == ["a new reply"]
    queue_added = delta["delta"]["queue"]["items"]["added"]
    assert [row["content"] for row in queue_added] == ["another queued item"]

    unknown = await projector.delta(
        services, "conv-1", since_revision=999_999, engine_home=home,
    )
    assert unknown["resync"] is True and unknown["snapshot"]["revision"] == unknown["revision"]
