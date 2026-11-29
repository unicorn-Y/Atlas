"""Replayable mobile delivery: idempotent events, tail windows, session isolation."""

from __future__ import annotations

import pytest

from atlas import remote_access as ra
from atlas.api import remote_router
from atlas.remote import task_view as remote_task_view

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    ra.replay_reset_for_tests(max_events=10)
    remote_task_view.reset_for_tests()
    yield
    ra._reset_state_for_tests()
    ra.replay_reset_for_tests()
    remote_task_view.reset_for_tests()


def test_duplicate_producer_event_returns_original_sequence_once() -> None:
    first = ra.replay_append("conv-a", "message.delta", {"content": "one"}, event_id="evt-1")
    duplicate = ra.replay_append("conv-a", "message.delta", {"content": "one"}, event_id="evt-1")
    second = ra.replay_append("conv-a", "message.delta", {"content": "two"})
    assert first["sequence"] == 1
    assert duplicate["sequence"] == 1 and duplicate["duplicate"] is True
    assert second["sequence"] == 2

    page = ra.replay_resume("conv-a", after_sequence=0)
    assert [event["sequence"] for event in page["events"]] == [1, 2]
    assert page["tail_window_rows"] == 2


def test_publish_duplicate_does_not_double_project_or_buffer() -> None:
    remote_task_view.project("session:s1", [
        {"id": "conv-a", "title": "A", "workspace": "/a", "status": "running"},
    ])
    payload = {"conversation_id": "conv-a", "event_id": "run-evt-1", "status": "completed"}
    first = remote_router.publish_remote_event(
        "run.completed", payload, [{"kind": "session", "id": "conv-a"}],
    )
    second = remote_router.publish_remote_event(
        "run.completed", payload, [{"kind": "session", "id": "conv-a"}],
    )
    assert first["buffered"] == 1 and second["host_duplicate"] is True
    page = ra.replay_resume("conv-a", after_sequence=0)
    assert len(page["events"]) == 1
    snapshot = remote_task_view.snapshot("session:s1")
    assert snapshot["unread_count"] == 1
    assert snapshot["tasks"][0]["unread_at"] is not None


def test_replay_tails_are_isolated_between_conversations_and_sessions() -> None:
    ra.replay_append("conv-a", "message.delta", {"content": "a"})
    ra.replay_append("conv-b", "message.delta", {"content": "b"})
    ra.replay_append("conv-b", "message.delta", {"content": "b2"})
    a = ra.replay_resume("conv-a", after_sequence=0)
    b = ra.replay_resume("conv-b", after_sequence=0)
    assert [event["data"]["content"] for event in a["events"]] == ["a"]
    assert [event["data"]["content"] for event in b["events"]] == ["b", "b2"]
    assert a["watermark"] == 1 and b["watermark"] == 2
    assert ra.replay_resume("conv-c", after_sequence=0)["reason"] == "no-buffer"


def test_task_view_tail_window_keeps_newest_rows() -> None:
    store = remote_task_view.TaskViewStore(clock=lambda: 1.0, epoch_factory=lambda: 7)
    store.project("session:s1", [
        {"id": f"conv-{index}", "title": f"T{index}", "status": "idle"}
        for index in range(5)
    ])
    full = store.snapshot("session:s1")
    assert len(full["tasks"]) == 5
    tail = store.snapshot("session:s1", 2)
    assert [task["id"] for task in tail["tasks"]] == ["conv-3", "conv-4"]
    assert tail["tail_window_rows"] == 2 and tail["total_tasks"] == 5
    assert tail["seq"] == full["seq"]