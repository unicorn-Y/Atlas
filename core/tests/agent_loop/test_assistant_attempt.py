from __future__ import annotations

import pytest

from atlas.engine.kernel.agent_loop.assistant_attempt import AssistantAttemptFrames


def frame_sink():
    frames: list[dict] = []
    revision = 0

    def next_revision() -> int:
        nonlocal revision
        revision += 1
        return revision

    return frames, next_revision


def test_attempt_settlement_is_published_only_after_durable_commit():
    frames, next_revision = frame_sink()
    order: list[str] = []
    attempt = AssistantAttemptFrames(
        "session-a:1", turn=1, step=1, next_revision=next_revision,
        emit=lambda frame: (frames.append(frame), order.append(f"frame:{frame['type']}")),
        now_ms=lambda: 123,
    )
    attempt.start()
    chunk = {"type": "text_delta", "text": "hello"}
    attempt.push(chunk)
    chunk["text"] = "mutated after delivery"

    def append_message() -> int:
        order.append("commit")
        return 42

    assert attempt.settle("assistant/message", append_message) == 42
    assert order[-2:] == ["commit", "frame:end"]
    assert frames[0] == {
        "type": "start", "attempt_id": "session-a:1", "revision": 1, "turn": 1, "step": 1,
    }
    assert frames[1]["chunk"] == {"type": "text_delta", "text": "hello"}
    assert frames[2] == {
        "type": "end", "attempt_id": "session-a:1", "revision": 3, "index": 1,
        "outcome": {"kind": "committed", "event_type": "assistant/message", "seq": 42},
    }
    assert attempt.stream == [{"time": 123, "chunk": {"type": "text_delta", "text": "hello"}}]
    assert attempt.ended is True


def test_failed_durable_append_emits_abandonment_and_preserves_original_error():
    frames, next_revision = frame_sink()
    attempt = AssistantAttemptFrames(
        "session-b:2", turn=2, step=1, next_revision=next_revision, emit=frames.append,
    )
    attempt.start()
    attempt.push({"type": "reasoning_delta", "text": "private"})
    failure = OSError("session append failed")

    def fail_append() -> int:
        raise failure

    with pytest.raises(OSError, match="session append failed") as raised:
        attempt.settle("assistant/attempt", fail_append)

    assert raised.value is failure
    assert frames[-1]["outcome"] == {"kind": "abandoned"}
    assert attempt.ended is True
    assert attempt.abandon() is False
    assert len([frame for frame in frames if frame["type"] == "end"]) == 1


def test_attempt_requires_start_and_rejects_double_terminal_settlement():
    frames, next_revision = frame_sink()
    attempt = AssistantAttemptFrames(
        "session-c:3", turn=1, step=2, next_revision=next_revision, emit=frames.append,
    )
    with pytest.raises(RuntimeError, match="not started"):
        attempt.push({"type": "text_delta", "text": "x"})
    attempt.start()
    assert attempt.settle("assistant/attempt", lambda: 7) == 7
    with pytest.raises(RuntimeError, match="has ended"):
        attempt.settle("assistant/message", lambda: 8)
    with pytest.raises(RuntimeError, match="has ended"):
        attempt.push({"type": "text_delta", "text": "late"})


def test_attempt_rejects_non_monotonic_frame_revisions():
    frames: list[dict] = []
    revisions = iter([2, 1])
    attempt = AssistantAttemptFrames(
        "session-d:4", turn=1, step=1, next_revision=lambda: next(revisions), emit=frames.append,
    )
    attempt.start()
    with pytest.raises(ValueError, match="revisions must increase"):
        attempt.push({"type": "text_delta", "text": "x"})
    assert [frame["type"] for frame in frames] == ["start"]
