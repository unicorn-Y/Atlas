from __future__ import annotations

import asyncio
import json
import types

import pytest

from atlas.channels.topic_collaboration import (
    MAX_TOPIC_HISTORY,
    TopicCollaborationEngine,
    resolve_mention_candidates,
)


def test_history_watermark_advances_only_after_successful_ack_and_caps_at_200():
    engine = TopicCollaborationEngine(clock=lambda: 9999.0)
    for index in range(MAX_TOPIC_HISTORY + 2):
        engine.record_message("feishu:a:c:t", {
            "event_id": f"e{index}", "ts": float(index + 1), "text": f"m{index}",
        })
    batch = engine.prepare_history("feishu:a:c:t", limit=900)
    assert batch["count"] == 200
    assert batch["cursor"] == 0
    assert engine.ack_history("feishu:a:c:t", batch["request_id"], consumed=False) == 0
    retry = engine.prepare_history("feishu:a:c:t")
    assert retry["count"] == 200
    assert engine.ack_history("feishu:a:c:t", retry["request_id"], consumed=True) == 200
    tail = engine.prepare_history("feishu:a:c:t")
    assert tail["count"] == 2


@pytest.mark.asyncio
async def test_resource_read_is_topic_scoped_and_cancel_binds_request_and_task():
    engine = TopicCollaborationEngine()
    engine.index_resource("topic-a", "file-1", {"path": "authorized"})
    started = asyncio.Event()

    async def reader(metadata):
        assert metadata["path"] == "authorized"
        started.set()
        await asyncio.Future()

    read = asyncio.create_task(engine.read_resource(
        topic="topic-a", resource_id="file-1", request_id="req", task_id="task-a", reader=reader,
    ))
    await started.wait()
    assert engine.cancel_resource_read("req", "wrong-task") is False
    assert engine.cancel_resource_read("req", "task-a") is True
    with pytest.raises(asyncio.CancelledError):
        await read
    with pytest.raises(KeyError, match="not indexed"):
        await engine.read_resource(
            topic="topic-b", resource_id="file-1", request_id="req2", task_id="task-b", reader=reader,
        )


@pytest.mark.asyncio
async def test_topic_batch_dedupes_debounces_and_stop_continue_replaces_old_input():
    engine = TopicCollaborationEngine()
    first = engine.schedule_batch("t", {"event_id": "1", "text": "old"}, debounce_seconds=5)
    assert engine.push_batch("t", {"event_id": "1", "text": "duplicate"}) is False
    result = engine.stop_and_continue("t", [
        {"event_id": "2", "text": "new context"}, {"event_id": "2", "text": "duplicate"},
    ])
    assert result["stopped_count"] == 1
    assert result["continued_count"] == 1
    assert result["continue"] is True
    await asyncio.sleep(0)
    assert first.cancelled()
    assert [item["event_id"] for item in engine.drain_batch("t")] == ["2"]


def test_mention_resolution_returns_candidates_for_duplicate_names():
    result = resolve_mention_candidates("Alex", [
        {"id": "a", "name": "Alex"}, {"id": "b", "name": "alex"},
    ])
    assert result["status"] == "ambiguous"
    assert {item["id"] for item in result["candidates"]} == {"a", "b"}


def test_feishu_thread_and_embedded_post_file_are_normalized():
    from atlas.channels.adapters.feishu import FeishuAdapter

    adapter = FeishuAdapter({"account": "test", "bot_open_id": "bot"}, lambda event: None)
    data = types.SimpleNamespace(
        header=types.SimpleNamespace(event_id="evt", create_time="10000"),
        event=types.SimpleNamespace(
            sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="u1"), name="Sam"),
            message=types.SimpleNamespace(
                message_id="msg", chat_id="chat", chat_type="group", thread_id="root", root_id="root",
                message_type="post", mentions=[],
                content=json.dumps({"content": [[{"tag": "text", "text": "hello"},
                                                   {"tag": "file", "file": {"file_key": "f1", "file_name": "a.txt"}}]]}),
            ),
        ),
    )
    event = adapter._normalize_event(data)
    assert event is not None
    assert event.thread_id == "root"
    assert event.sender_name == "Sam"
    assert event.text == "hello"
    assert event.attachments[0].meta["file_key"] == "f1"


def test_collaborator_bot_message_is_accepted_only_in_group_topic():
    from atlas.channels.adapters.feishu import FeishuAdapter

    adapter = FeishuAdapter({"bot_open_id": "self"}, lambda event: None)
    data = types.SimpleNamespace(
        header=types.SimpleNamespace(event_id="evt", create_time="10000"),
        event=types.SimpleNamespace(
            sender=types.SimpleNamespace(sender_type="app", sender_id=types.SimpleNamespace(open_id="other")),
            message=types.SimpleNamespace(message_id="msg", chat_id="chat", chat_type="group", thread_id="root",
                                          root_id="root", message_type="text", content='{"text":"collab"}', mentions=[]),
        ),
    )
    assert adapter._normalize_event(data).sender_is_bot is True
    data.event.sender.sender_id.open_id = "self"
    assert adapter._normalize_event(data) is None


def test_feishu_topic_history_respects_collaboration_setting(monkeypatch):
    from atlas.channels import topic_collaboration
    from atlas.channels.adapters.feishu import FeishuAdapter

    engine = TopicCollaborationEngine()
    monkeypatch.setattr(topic_collaboration, "_default_engine", engine)
    data = types.SimpleNamespace(
        header=types.SimpleNamespace(event_id="evt-topic", create_time="10000"),
        event=types.SimpleNamespace(
            sender=types.SimpleNamespace(sender_type="user", sender_id=types.SimpleNamespace(open_id="u1")),
            message=types.SimpleNamespace(
                message_id="msg-topic", chat_id="chat", chat_type="group", thread_id="root",
                message_type="text", content='{"text":"hello"}', mentions=[],
            ),
        ),
    )
    disabled = FeishuAdapter({}, lambda event: None)
    disabled_event = disabled._normalize_event(data)
    assert disabled_event is not None
    disabled_key = topic_collaboration.topic_key(
        disabled_event.channel, disabled_event.account, disabled_event.chat_id, disabled_event.thread_id,
    )
    assert engine.prepare_history(disabled_key)["count"] == 0

    enabled = FeishuAdapter({"topic_collaboration": True}, lambda event: None)
    enabled_event = enabled._normalize_event(data)
    assert enabled_event is not None
    enabled_key = topic_collaboration.topic_key(
        enabled_event.channel, enabled_event.account, enabled_event.chat_id, enabled_event.thread_id,
    )
    assert engine.prepare_history(enabled_key)["count"] == 1
