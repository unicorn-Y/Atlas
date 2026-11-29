"""Bot config / bind code / allowedWorkspaces / task mapping."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import channel_router
from atlas.channels.bots import BotError, BotStore


def _store(tmp_path: Path) -> BotStore:
    return BotStore(tmp_path / "bots.sqlite")


def test_bot_crud_and_defaults(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = store.create_bot({"name": "Atlas Telegram", "provider": "telegram"})
    assert bot["enabled"] is True
    assert bot["reply_mode"] == "final"
    assert "/bind" not in bot["allowed_commands"]
    assert bot["allowed_workspaces"] == {"mode": "all", "paths": []}

    patched = store.update_bot(bot["id"], {
        "name": "Renamed", "enabled": False, "reply_mode": "stream",
        "allowed_commands": ["/status", "/reply"],
        "allowed_workspaces": {"mode": "selected", "paths": ["C:/work/one"]},
    })
    assert patched["name"] == "Renamed" and patched["enabled"] is False
    assert patched["allowed_commands"] == ["/status", "/reply"]
    assert patched["allowed_workspaces"]["mode"] == "selected"
    assert store.delete_bot(bot["id"]) is True
    assert store.list_bots() == []


def test_bind_code_ttl_and_single_use(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = store.create_bot({"name": "Bind", "provider": "telegram"})
    issued = store.issue_bind_code(bot["id"], ttl_seconds=30)
    assert issued["command"] == f"/bind {issued['code']}"
    assert issued["ttl_seconds"] == 30
    with pytest.raises(BotError, match="不存在"):
        store.bind(bot["id"], "000000", provider_user_id="u1")
    state = store.bind(bot["id"], issued["code"], provider_user_id="u1", chat_id="dm-1")
    assert state["provider_user_id"] == "u1"
    with pytest.raises(BotError, match="已被使用"):
        store.bind(bot["id"], issued["code"], provider_user_id="u2")


def test_allowed_workspaces_and_task_mapping(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = store.create_bot({
        "name": "Scoped", "provider": "telegram",
        "allowed_workspaces": {"mode": "selected", "paths": ["C:/Projects/one"]},
    })
    assert store.check_workspace(bot["id"], "C:/Projects/one/sub") is True
    with pytest.raises(BotError, match="allowedWorkspaces"):
        store.check_workspace(bot["id"], "D:/Other")
    with pytest.raises(BotError, match="allowedWorkspaces"):
        store.set_active_task(bot["id"], "task-1", workspace="D:/Other")

    state = store.set_active_task(bot["id"], "task-1", workspace="C:/Projects/one")
    assert state["active_task_id"] == "task-1"
    assert state["task_ids"] == ["task-1"]
    assert state["group_task_workspaces"]["task-1"] == "C:/Projects/one"
    assert store.clear_active_task(bot["id"])["active_task_id"] == ""


def test_command_surface_bind_status_workspace_reply(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bot = store.create_bot({"name": "Commands", "provider": "telegram"})
    code = store.issue_bind_code(bot["id"])["code"]
    bound = store.handle_command(bot["id"], f"/bind {code}", provider_user_id="u1", chat_id="dm")
    assert bound["ok"] is True and bound["state"]["provider_user_id"] == "u1"

    status = store.handle_command(bot["id"], "/status", provider_user_id="u1")
    assert "Commands" in status["reply"]

    workspace = store.handle_command(bot["id"], "/workspace C:/tmp/work", provider_user_id="u1")
    assert workspace["ok"] is True
    assert workspace["state"]["group_task_workspaces"][workspace["state"]["active_task_id"]] == "C:/tmp/work"

    reply = store.handle_command(bot["id"], "/reply stream", provider_user_id="u1")
    assert reply["ok"] is True
    assert store.get_bot(bot["id"])["reply_mode"] == "stream"

    new_task = store.handle_command(bot["id"], "/new", provider_user_id="u1")
    assert new_task["state"]["active_task_id"] == ""
    not_command = store.handle_command(bot["id"], "hello", provider_user_id="u1")
    assert not_command["handled"] is False


def test_bot_http_surface(tmp_path: Path) -> None:
    channel_router.set_bot_store(_store(tmp_path))
    app = FastAPI()
    app.include_router(channel_router.router)
    client = TestClient(app)

    created = client.post("/api/channels/bots", json={"name": "HTTP Bot", "provider": "telegram"})
    assert created.status_code == 201, created.text
    bot_id = created.json()["bot"]["id"]

    code = client.post(f"/api/channels/bots/{bot_id}/bind-code", json={"ttl_seconds": 30})
    assert code.status_code == 200
    assert code.json()["command"].startswith("/bind ")

    bound = client.post(f"/api/channels/bots/{bot_id}/bind", json={
        "code": code.json()["code"], "provider_user_id": "user-9", "chat_id": "dm",
    })
    assert bound.status_code == 200
    assert bound.json()["state"]["provider_user_id"] == "user-9"

    patched = client.patch(f"/api/channels/bots/{bot_id}", json={"reply_mode": "stream", "enabled": False})
    assert patched.status_code == 200
    assert patched.json()["bot"]["reply_mode"] == "stream"
    assert patched.json()["bot"]["enabled"] is False

    state = client.get(f"/api/channels/bots/{bot_id}/state")
    assert state.status_code == 200
    assert client.delete(f"/api/channels/bots/{bot_id}").json()["deleted"] is True
    channel_router.set_bot_store(None)
