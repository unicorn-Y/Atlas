"""Bot group sessions, pending permission/elicitation, inbound resolution/routing."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import channel_router
from atlas.channels.bots import BotError, BotNotFoundError, BotStore


def _store(tmp_path: Path) -> BotStore:
    return BotStore(tmp_path / "bots.sqlite")


def _bound_bot(store: BotStore, *, provider: str = "telegram", account: str = "") -> dict:
    bot = store.create_bot({"name": "Group Bot", "provider": provider, "account": account})
    code = store.issue_bind_code(bot["id"])["code"]
    store.bind(bot["id"], code, provider_user_id="user-1", chat_id="dm-1")
    return bot


def test_group_session_binding_and_workspace_scope(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = store.create_bot({
        "name": "Scoped", "provider": "telegram",
        "allowed_workspaces": {"mode": "selected", "paths": ["C:/Projects/one"]},
    })
    group = store.bind_group(
        bot["id"], "group-1", thread_id="topic-1",
        task_id="task-1", workspace="C:/Projects/one", authorization_id="auth-1",
    )
    assert group["active"] is True
    assert group["task_id"] == "task-1"
    assert store.resolve_group_task(bot["id"], "group-1", thread_id="topic-1")["task_id"] == "task-1"
    # A root binding serves its topic replies.
    assert store.resolve_group_task(bot["id"], "group-1") is None
    store.bind_group(bot["id"], "group-1", task_id="root-task")
    assert store.resolve_group_task(bot["id"], "group-1", thread_id="topic-1")["task_id"] == "task-1"
    assert store.resolve_group_task(bot["id"], "group-1")["task_id"] == "root-task"
    assert len(store.group_sessions(bot["id"])) == 2
    assert store.unbind_group(bot["id"], "group-1") is True
    assert len(store.group_sessions(bot["id"])) == 1

    with pytest.raises(BotError, match="allowedWorkspaces"):
        store.bind_group(bot["id"], "group-2", workspace="D:/Other")
    store.update_bot(bot["id"], {"enabled": False})
    with pytest.raises(BotError, match="停用"):
        store.bind_group(bot["id"], "group-3")


def test_pending_permission_state_machine(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = _bound_bot(store)
    pending = store.create_pending(
        bot["id"], kind="permission", request_id="req-1",
        payload={"tool": "write_file"}, ttl_seconds=300,
    )
    assert pending["status"] == "pending" and pending["payload"]["tool"] == "write_file"
    # Duplicate create returns the same row (idempotent).
    assert store.create_pending(bot["id"], request_id="req-1")["status"] == "pending"
    resolved = store.resolve_pending(bot["id"], "req-1", decision="approved", resolved_by="u")
    assert resolved["status"] == "approved" and resolved["resolved_by"] == "u"
    # Duplicate decision is idempotent; conflicting decision is rejected.
    assert store.resolve_pending(bot["id"], "req-1", decision="approved")["status"] == "approved"
    with pytest.raises(BotError, match="已处理"):
        store.resolve_pending(bot["id"], "req-1", decision="denied")
    assert store.list_pending(bot["id"]) == []
    assert len(store.list_pending(bot["id"], include_resolved=True)) == 1
    with pytest.raises(BotNotFoundError):
        store.resolve_pending(bot["id"], "missing", decision="approved")

    expired = store.create_pending(bot["id"], request_id="req-2", ttl_seconds=5)
    import sqlite3

    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE bot_pending_requests SET expires_at=? WHERE request_id='req-2'", (time.time() - 1,))
    assert store.pending_request(bot["id"], "req-2")["expired"] is True
    with pytest.raises(BotError, match="过期"):
        store.resolve_pending(bot["id"], "req-2", decision="approved")
    assert store.expire_pending(bot["id"]) == 0  # resolve path already marked it
    assert store.pending_request(bot["id"], "req-2")["status"] == "expired"
    _ = expired


def test_resolve_inbound_requires_unambiguous_provider_account(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.create_bot({"name": "A", "provider": "telegram", "account": "acct-a"})
    second = store.create_bot({"name": "B", "provider": "telegram", "account": "acct-b"})
    assert store.resolve_inbound("telegram")["reason"] == "ambiguous"
    assert store.resolve_inbound("telegram", account="acct-a")["bot"]["id"] == first["id"]
    assert store.resolve_inbound("telegram", account="acct-b")["bot"]["id"] == second["id"]
    assert store.resolve_inbound("telegram", account="acct-c")["reason"] == "not_found"
    store.update_bot(first["id"], {"enabled": False})
    assert store.resolve_inbound("telegram", account="acct-a")["reason"] == "not_found"


def test_route_inbound_commands_dm_and_groups(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = _bound_bot(store)
    # Unbound user fails closed, but /bind works from the private chat.
    assert store.route_inbound(bot["id"], "hello", provider_user_id="user-1", chat_id="dm-1")["dispatch"] is True
    assert store.route_inbound(bot["id"], "hello", provider_user_id="other", chat_id="dm-1")["reason"] == "other-user"

    # A command goes through the bot command surface, never dispatch.
    status = store.route_inbound(bot["id"], "/status", provider_user_id="user-1", chat_id="dm-1")
    assert status["handled"] is True and status["dispatch"] is False

    # Group messages need a binding; once bound they carry task/workspace.
    denied = store.route_inbound(
        bot["id"], "hi all", provider_user_id="user-1", chat_id="group-9",
        thread_id="topic-1", is_group=True,
    )
    assert denied["denied"] is True and denied["reason"] == "group-not-bound"
    store.bind_group(bot["id"], "group-9", thread_id="topic-1", task_id="g-task", workspace="C:/w")
    routed = store.route_inbound(
        bot["id"], "hi all", provider_user_id="user-1", chat_id="group-9",
        thread_id="topic-1", is_group=True,
    )
    assert routed["dispatch"] is True and routed["task_id"] == "g-task"
    assert routed["workspace"] == "C:/w"
    store.update_bot(bot["id"], {"enabled": False})
    assert store.route_inbound(bot["id"], "hello", chat_id="group-9", is_group=True)["reason"] == "bot-disabled"


def test_bot_group_pending_and_inbound_http_surface(tmp_path: Path) -> None:
    channel_router.set_bot_store(_store(tmp_path))
    app = FastAPI()
    app.include_router(channel_router.router)
    client = TestClient(app)
    created = client.post("/api/channels/bots", json={"name": "HTTP", "provider": "telegram"}).json()
    bot_id = created["bot"]["id"]
    code = client.post(f"/api/channels/bots/{bot_id}/bind-code", json={}).json()
    client.post(f"/api/channels/bots/{bot_id}/bind", json={
        "code": code["code"], "provider_user_id": "u1", "chat_id": "dm",
    })

    group = client.post(f"/api/channels/bots/{bot_id}/groups", json={
        "chat_id": "g1", "thread_id": "t1", "task_id": "task-x", "workspace": "C:/w",
    })
    assert group.status_code == 201, group.text
    assert client.get(f"/api/channels/bots/{bot_id}/groups").json()["count"] == 1
    assert client.delete(f"/api/channels/bots/{bot_id}/groups", params={
        "chat_id": "g1", "thread_id": "t1",
    }).json()["deleted"] is True

    pending = client.post(f"/api/channels/bots/{bot_id}/pending", json={
        "kind": "elicitation", "request_id": "ask-1", "payload": {"prompt": "选哪个?"},
    })
    assert pending.status_code == 201, pending.text
    assert client.get(f"/api/channels/bots/{bot_id}/pending").json()["count"] == 1
    resolved = client.post(f"/api/channels/bots/{bot_id}/pending/ask-1/resolve", json={
        "decision": "denied", "resolved_by": "ui",
    })
    assert resolved.status_code == 200
    assert resolved.json()["request"]["status"] == "denied"
    assert client.post(f"/api/channels/bots/{bot_id}/pending/ask-1/resolve", json={
        "decision": "approved",
    }).status_code == 409

    routed = client.post(f"/api/channels/bots/{bot_id}/inbound", json={
        "text": "/status", "provider_user_id": "u1", "chat_id": "dm",
    })
    assert routed.status_code == 200 and routed.json()["handled"] is True
    resolved_bot = client.get("/api/channels/bot-inbound/resolve", params={"provider": "telegram"})
    assert resolved_bot.json()["bot"]["id"] == bot_id
    channel_router.set_bot_store(None)