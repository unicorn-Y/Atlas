"""Durable bot topic history: messages, checkpoints, attachment, resources."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.channels.topic_collaboration import TopicCollaborationEngine
from atlas.channels.topic_history import TopicHistoryStore


def _message(event_id: str, ts: float, text: str) -> dict:
    return {
        "event_id": event_id, "ts": ts, "sender_id": "u1", "sender_name": "User",
        "text": text, "reply_to_event_id": "", "attachments": [],
    }


def test_store_persists_messages_and_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "topic-history.sqlite"
    store = TopicHistoryStore(path)
    assert store.record_message("feishu:acct:chat:thread", _message("m1", 10.0, "hello")) is True
    assert store.record_message("feishu:acct:chat:thread", _message("m1", 10.0, "hello")) is False
    assert store.message_count("feishu:acct:chat:thread") == 1

    ready = store.prepare_history("feishu:acct:chat:thread", consumer_id="c1")
    assert ready["count"] == 1
    assert ready["attachment"]["mime_type"] == "application/json"
    assert ready["attachment"]["filename"].endswith(".json")
    assert json.loads(ready["attachment"]["text"])[0]["event_id"] == "m1"
    assert store.checkpoint("feishu:acct:chat:thread", "c1") == 0.0

    # Failed ACK keeps the cursor; a new store instance keeps messages.
    store.ack_history("feishu:acct:chat:thread", ready["request_id"], consumed=False, consumer_id="c1")
    reopened = TopicHistoryStore(path)
    assert reopened.checkpoint("feishu:acct:chat:thread", "c1") == 0.0
    second = reopened.prepare_history("feishu:acct:chat:thread", consumer_id="c1")
    assert second["count"] == 1
    assert reopened.ack_history("feishu:acct:chat:thread", second["request_id"], consumed=True, consumer_id="c1") == 10.0
    assert reopened.prepare_history("feishu:acct:chat:thread", consumer_id="c1")["count"] == 0


def test_resources_are_indexed_per_topic(tmp_path: Path) -> None:
    store = TopicHistoryStore(tmp_path / "topic-history.sqlite")
    store.index_resource("topic-A", "file-1", {"filename": "a.pdf", "kind": "file"})
    assert store.resource("topic-A", "file-1")["filename"] == "a.pdf"
    assert store.list_resources("topic-A")[0]["resource_id"] == "file-1"
    assert store.resource("topic-B", "file-1") is None


def test_engine_uses_store_across_restart(tmp_path: Path) -> None:
    path = tmp_path / "topic-history.sqlite"
    engine = TopicCollaborationEngine(store=TopicHistoryStore(path), consumer_id="c1")
    assert engine.record_message("topic", _message("m1", 1.0, "first")) is True
    engine.index_resource("topic", "res-1", {"filename": "x.txt"})
    first = engine.prepare_history("topic")
    assert first["count"] == 1

    restarted = TopicCollaborationEngine(store=TopicHistoryStore(path), consumer_id="c1")
    assert restarted.prepare_history("topic")["count"] == 1  # not ACKed -> replay
    restarted.ack_history("topic", first["request_id"], consumed=True)
    assert restarted.prepare_history("topic")["count"] == 0


@pytest.mark.asyncio
async def test_engine_read_resource_from_store(tmp_path: Path) -> None:
    engine = TopicCollaborationEngine(store=TopicHistoryStore(tmp_path / "topic.sqlite"), consumer_id="c1")
    engine.index_resource("topic", "res-1", {"filename": "x.txt"})

    async def reader(metadata: dict) -> str:
        return metadata["filename"]

    assert await engine.read_resource(topic="topic", resource_id="res-1", request_id="r1", task_id="t1", reader=reader) == "x.txt"


def test_topic_history_http_surface(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api import channel_router

    store = TopicHistoryStore(tmp_path / "topic.sqlite")
    store.record_message("feishu:acct:chat:thread", _message("m1", 5.0, "hello"))
    channel_router.set_topic_history_store(store)
    app = FastAPI()
    app.include_router(channel_router.router)
    client = TestClient(app)
    prepared = client.post("/api/channels/topic-history/prepare", json={
        "topic_key": "feishu:acct:chat:thread", "consumer_id": "c1",
    })
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["count"] == 1
    ack = client.post("/api/channels/topic-history/ack", json={
        "topic_key": "feishu:acct:chat:thread", "request_id": prepared.json()["request_id"],
        "consumer_id": "c1", "consumed": True,
    })
    assert ack.status_code == 200 and ack.json()["cursor"] == 5.0
    channel_router.set_topic_history_store(None)
