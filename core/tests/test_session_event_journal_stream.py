"""Session-event journal read surface: turn/step and model-stream retention."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.api.conversations_router import (
    get_conversation_session_event_page,
    get_conversation_session_events,
)
from atlas.engine import session_sync

pytestmark = pytest.mark.unit


class _Memory:
    def __init__(self, exists: bool = True) -> None:
        self.exists = exists

    async def get_conversation(self, conversation_id: str):
        return {"id": conversation_id} if self.exists else None


def _services(exists: bool = True) -> SimpleNamespace:
    return SimpleNamespace(memory=_Memory(exists))


def _append(home, conversation_id: str, event_type: str, payload: dict) -> int:
    return session_sync.append_session_event(
        home / "engine", conversation_id, event_type, payload,
    )


async def test_model_stream_read_surface_keeps_only_latest_turn(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    _append(tmp_path, "conv-1", "turn/start", {"turn_id": "old", "turn": 1})
    _append(tmp_path, "conv-1", "model/stream", {
        "type": "text_delta", "delta": "old text", "attempt": 1,
    })
    _append(tmp_path, "conv-1", "model/stream", {
        "type": "reasoning_delta", "delta": "SECRET_REASONING", "attempt": 1,
    })
    _append(tmp_path, "conv-1", "turn/end", {"turn_id": "old", "turn": 1})
    _append(tmp_path, "conv-1", "turn/start", {"turn_id": "new", "turn": 2})
    _append(tmp_path, "conv-1", "model/stream", {
        "type": "text_delta", "delta": "new text", "attempt": 2,
    })

    rows = await get_conversation_session_events(
        _services(), "conv-1", kinds="model/stream", limit=10,
    )
    assert [row["payload"].get("delta") for row in rows] == ["new text"]
    assert rows[0]["sequenceNumber"] == 6
    assert rows[0]["eventId"] == "conv-1:6"
    assert rows[0]["type"] == "model/stream"
    # Legacy aliases remain present for existing renderers.
    assert rows[0]["seq"] == 6 and rows[0]["event_type"] == "model/stream"

    # Explicitly disabling retention sees the old delta too, but reasoning
    # text never leaves the journal.
    everything = await get_conversation_session_events(
        _services(), "conv-1", kinds="model/stream", limit=10,
        latest_turn_only=False,
    )
    serialized = str(everything)
    assert "SECRET_REASONING" not in serialized
    reasoning = next(
        row for row in everything
        if row["payload"].get("type") == "reasoning_delta"
    )
    assert "delta" not in reasoning["payload"]
    assert reasoning["payload"]["delta_chars"] == len("SECRET_REASONING")


async def test_turn_family_read_and_cursor_page(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    _append(tmp_path, "conv-2", "turn/start", {"turn_id": "a", "turn": 1})
    _append(tmp_path, "conv-2", "step/start", {"turn_id": "a", "turn": 1, "step": 1})
    _append(tmp_path, "conv-2", "step/end", {"turn_id": "a", "step": 1, "reason": "response"})
    _append(tmp_path, "conv-2", "turn/end", {"turn_id": "a", "turn": 1, "reason": "completed"})

    rows = await get_conversation_session_events(
        _services(), "conv-2", kinds="turn/start,turn/end", limit=10,
    )
    assert [row["type"] for row in rows] == ["turn/start", "turn/end"]
    assert rows[0]["payload"]["turn_id"] == "a"

    page = await get_conversation_session_event_page(
        _services(), "conv-2", kinds="turn/start,step/start,step/end,turn/end",
        limit=2,
    )
    assert [item["sequenceNumber"] for item in page["items"]] == [1, 2]
    assert page["has_more"] is True
    assert page["next_cursor"] == 2

    second = await get_conversation_session_event_page(
        _services(), "conv-2", kinds="turn/start,step/start,step/end,turn/end",
        after_seq=page["next_cursor"], limit=2,
    )
    assert [item["sequenceNumber"] for item in second["items"]] == [3, 4]
    assert second["has_more"] is False


async def test_message_append_is_not_available_through_singular_kind(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await get_conversation_session_events(
            _services(), "conv-1", kind="message/append",
        )
    assert error.value.status_code == 422


def test_cold_replay_rebuilds_latest_turn_and_hides_reasoning(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    _append(tmp_path, "conv-replay", "turn/start", {"turn_id": "t1", "turn": 1})
    _append(tmp_path, "conv-replay", "step/start", {"turn_id": "t1", "turn": 1, "step": 1})
    _append(tmp_path, "conv-replay", "model/stream", {
        "type": "text_delta", "delta": "hello ", "attempt": 1,
    })
    _append(tmp_path, "conv-replay", "model/stream", {
        "type": "reasoning_delta", "delta": "SECRET", "attempt": 1,
    })
    _append(tmp_path, "conv-replay", "model/stream", {
        "type": "text_delta", "delta": "world", "attempt": 1,
    })
    _append(tmp_path, "conv-replay", "model/stream", {
        "type": "attempt_committed", "attempt": 1,
    })
    _append(tmp_path, "conv-replay", "step/end", {"turn_id": "t1", "step": 1, "reason": "response"})
    _append(tmp_path, "conv-replay", "turn/end", {"turn_id": "t1", "turn": 1, "reason": "completed"})

    replay = session_sync.replay_session_events(tmp_path / "engine", "conv-replay")
    assert replay["high_water"] == 8
    assert replay["turns"][0]["turnId"] == "t1"
    assert replay["turns"][0]["endReason"] == "completed"
    assert replay["steps"]["t1"][0]["endReason"] == "response"
    assert replay["model_stream"]["text"] == "hello world"
    assert replay["model_stream"]["reasoning_chars"] == len("SECRET")
    assert "SECRET" not in str(replay)
    assert replay["attempts"][0]["event"] == "attempt_committed"

    incremental = session_sync.replay_session_events(
        tmp_path / "engine", "conv-replay", after_seq=4, latest_turn_only=False,
    )
    assert incremental["replayed_events"] == 4
    assert incremental["model_stream"]["text"] == "world"
    assert incremental["model_stream"]["turn_id"] == "t1"
