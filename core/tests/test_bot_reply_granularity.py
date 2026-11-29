"""ZCode reply granularity on bot config (including bot-config.v3 migration)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import channel_router
from atlas.channels.bots import BotError, BotStore


@pytest.fixture()
def store(tmp_path: Path) -> BotStore:
    return BotStore(tmp_path / "bots.sqlite")


def test_default_granularity_is_assistant_changes(store: BotStore) -> None:
    bot = store.create_bot({"name": "Default", "provider": "telegram"})
    assert bot["reply_granularity"] == "assistantChanges"
    assert bot["reply_mode"] == "final"


def test_streaming_card_only_for_feishu_and_lark(store: BotStore) -> None:
    with pytest.raises(BotError, match="feishu/lark"):
        store.create_bot({
            "name": "TG", "provider": "telegram", "reply_granularity": "streamingCard",
        })
    feishu = store.create_bot({
        "name": "Feishu", "provider": "feishu", "reply_granularity": "streamingCard",
    })
    assert feishu["reply_granularity"] == "streamingCard"
    assert feishu["reply_mode"] == "stream"  # progressive delivery is implied
    lark = store.create_bot({
        "name": "Lark", "provider": "lark",
        "reply_mode": "final", "reply_granularity": "streamingCard",
    })
    assert lark["reply_mode"] == "stream"


def test_granularity_patch_and_invalid_values(store: BotStore) -> None:
    bot = store.create_bot({"name": "Bot", "provider": "telegram"})
    patched = store.update_bot(bot["id"], {"reply_granularity": "summaryChanges"})
    assert patched["reply_granularity"] == "summaryChanges"
    with pytest.raises(BotError, match="reply_granularity"):
        store.update_bot(bot["id"], {"reply_granularity": "verbose"})
    with pytest.raises(BotError, match="feishu/lark"):
        store.update_bot(bot["id"], {"reply_granularity": "streamingCard"})


def test_provider_switch_revalidates_streaming_card(store: BotStore) -> None:
    bot = store.create_bot({
        "name": "Feishu", "provider": "feishu", "reply_granularity": "streamingCard",
    })
    with pytest.raises(BotError, match="feishu/lark"):
        store.update_bot(bot["id"], {"provider": "telegram"})
    assert store.get_bot(bot["id"])["provider"] == "feishu"  # unchanged on rejection


def test_reply_command_accepts_granularity(store: BotStore) -> None:
    bot = store.create_bot({"name": "Lark", "provider": "lark"})
    result = store.handle_command(bot["id"], "/reply streamingCard", provider_user_id="u1")
    assert result["ok"] is True
    assert "颗粒度" in result["reply"]
    assert store.get_bot(bot["id"])["reply_granularity"] == "streamingCard"
    assert store.get_bot(bot["id"])["reply_mode"] == "stream"

    status = store.handle_command(bot["id"], "/status")
    assert "granularity=streamingCard" in status["reply"]

    invalid = store.handle_command(bot["id"], "/reply verbose")
    assert invalid["ok"] is False and invalid["code"] == "invalid_value"

    telegram = store.create_bot({"name": "TG", "provider": "telegram"})
    rejected = store.handle_command(telegram["id"], "/reply streamingCard")
    assert rejected["ok"] is False
    assert "feishu/lark" in rejected["reply"]


def test_bot_config_v3_migration_adds_granularity_column(tmp_path: Path) -> None:
    path = tmp_path / "old-bots.sqlite"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE bots (id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, "
            "account TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, "
            "reply_mode TEXT NOT NULL DEFAULT 'final', "
            "allowed_commands TEXT NOT NULL DEFAULT '[]', "
            "allowed_workspaces TEXT NOT NULL DEFAULT '{}', "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO bots(id,name,provider,enabled,reply_mode,allowed_commands,"
            "allowed_workspaces,created_at,updated_at) VALUES('old','Old','telegram',1,"
            "'stream','[]','{}','2025-01-01','2025-01-01')"
        )
    store = BotStore(path)
    old = store.get_bot("old")
    assert old["reply_granularity"] == "assistantChanges"
    assert old["reply_mode"] == "stream"
    # The migrated column accepts writes.
    store.update_bot("old", {"reply_granularity": "assistantToolcallsChanges"})
    assert store.get_bot("old")["reply_granularity"] == "assistantToolcallsChanges"


def test_router_accepts_reply_granularity(tmp_path: Path) -> None:
    channel_router.set_bot_store(BotStore(tmp_path / "api-bots.sqlite"))
    app = FastAPI()
    app.include_router(channel_router.router)
    try:
        with TestClient(app) as client:
            created = client.post("/api/channels/bots", json={
                "name": "Feishu Bot", "provider": "feishu",
                "reply_granularity": "streamingCard",
            })
            assert created.status_code == 201
            bot = created.json()["bot"]
            assert bot["reply_granularity"] == "streamingCard"
            assert bot["reply_mode"] == "stream"

            rejected = client.post("/api/channels/bots", json={
                "name": "TG Bot", "provider": "telegram",
                "reply_granularity": "streamingCard",
            })
            assert rejected.status_code == 422

            patched = client.patch(
                f"/api/channels/bots/{bot['id']}",
                json={"reply_granularity": "summaryChanges"},
            )
            assert patched.status_code == 200
            assert patched.json()["bot"]["reply_granularity"] == "summaryChanges"
    finally:
        channel_router.set_bot_store(None)
