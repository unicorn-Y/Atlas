"""Topic history revision + authorized ReadTopicResource equivalent."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import channel_router
from atlas.channels.topic_history import TopicHistoryStore


def _message(event_id: str, ts: float, text: str = "hello") -> dict:
    return {
        "event_id": event_id, "ts": ts, "sender_id": "u1", "sender_name": "User",
        "text": text, "reply_to_event_id": "", "attachments": [],
    }


def test_revision_tracks_high_watermark_and_checkpoint(tmp_path: Path) -> None:
    store = TopicHistoryStore(tmp_path / "topic.sqlite")
    empty = store.revision("topic-A")
    assert empty["revision"] == "topic-A:0" and empty["message_count"] == 0
    store.record_message("topic-A", _message("m1", 5.0))
    store.record_message("topic-A", _message("m2", 9.0))
    ready = store.prepare_history("topic-A", consumer_id="c1")
    store.ack_history("topic-A", ready["request_id"], consumed=True, consumer_id="c1")
    revision = store.revision("topic-A", consumer_id="c1")
    assert revision["high_watermark"] == 9.0
    assert revision["checkpoint"] == 9.0
    assert revision["message_count"] == 2
    assert revision["revision"] == "topic-A:9000"


def test_read_resource_inline_and_transport(tmp_path: Path) -> None:
    store = TopicHistoryStore(tmp_path / "topic.sqlite")
    store.index_resource("topic-A", "history-1", {
        "kind": "topic_history", "filename": "history.json", "text": "[]",
    })
    store.index_resource("topic-A", "image-1", {"kind": "image", "media_id": "m-1"})
    inline = store.read_resource(
        "topic-A", "history-1", request_id="r1", task_id="t1",
    )
    assert inline["authorized"] is True and inline["text"] == "[]"
    assert inline["requires_transport"] is False
    binary = store.read_resource("topic-A", "image-1", request_id="r2", task_id="t2")
    assert binary["requires_transport"] is True and "text" not in binary
    assert binary["metadata"]["media_id"] == "m-1"
    with pytest.raises(KeyError):
        store.read_resource("topic-A", "unknown", request_id="r3", task_id="t3")
    with pytest.raises(KeyError):
        store.read_resource("topic-B", "image-1", request_id="r3", task_id="t3")
    with pytest.raises(ValueError):
        store.read_resource("topic-A", "image-1", request_id="", task_id="t3")


def test_topic_history_resource_and_revision_http(tmp_path: Path) -> None:
    store = TopicHistoryStore(tmp_path / "topic.sqlite")
    store.record_message("topic-A", _message("m1", 7.0))
    channel_router.set_topic_history_store(store)
    app = FastAPI()
    app.include_router(channel_router.router)
    client = TestClient(app)
    indexed = client.post("/api/channels/topic-history/resources", json={
        "topic_key": "topic-A", "resource_id": "res-1",
        "metadata": {"kind": "file", "filename": "a.pdf"},
    })
    assert indexed.status_code == 201, indexed.text
    read = client.post("/api/channels/topic-history/resources/res-1/read", json={
        "topic_key": "topic-A", "request_id": "r1", "task_id": "t1",
    })
    assert read.status_code == 200
    assert read.json()["authorized"] is True and read.json()["requires_transport"] is True
    missing = client.post("/api/channels/topic-history/resources/missing/read", json={
        "topic_key": "topic-A", "request_id": "r1", "task_id": "t1",
    })
    assert missing.status_code == 404
    revision = client.get("/api/channels/topic-history/revision", params={"topic_key": "topic-A"})
    assert revision.status_code == 200
    assert revision.json()["high_watermark"] == 7.0
    channel_router.set_topic_history_store(None)