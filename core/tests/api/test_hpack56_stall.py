"""HPACK-56: run stall policy and the notify-once watchdog."""

from __future__ import annotations

import pytest

from atlas.api.stall_watchdog import (
    STALL_EVENT,
    StallNotice,
    StallWatchdog,
    format_session_stall_notification,
    should_clear_session_stall_notification,
    should_emit_session_stall_notification,
)

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def test_policy_requires_pending_timeout_and_unknown_is_not_recovery() -> None:
    assert should_emit_session_stall_notification(
        timeout_seconds=60, idle_seconds=60, has_pending_inbound=True,
        already_notified=False,
    )
    assert not should_emit_session_stall_notification(
        timeout_seconds=60, idle_seconds=59, has_pending_inbound=True,
        already_notified=False,
    )
    assert not should_emit_session_stall_notification(
        timeout_seconds=60, idle_seconds=600, has_pending_inbound=False,
        already_notified=False,
    )
    assert not should_emit_session_stall_notification(
        timeout_seconds=0, idle_seconds=600, has_pending_inbound=True,
        already_notified=False,
    )
    assert not should_emit_session_stall_notification(
        timeout_seconds=60, idle_seconds=600, has_pending_inbound=True,
        already_notified=True,
    )
    # Unknown progress holds the latch; only a known idle below the line recovers.
    assert not should_clear_session_stall_notification(
        timeout_seconds=60, idle_seconds=None, has_pending_inbound=True,
    )
    assert should_clear_session_stall_notification(
        timeout_seconds=60, idle_seconds=10, has_pending_inbound=True,
    )
    assert should_clear_session_stall_notification(
        timeout_seconds=60, idle_seconds=600, has_pending_inbound=False,
    )


def test_format_names_both_ways_out() -> None:
    message = format_session_stall_notification(125)
    assert "/stop" in message and "/new" in message
    assert "2 分钟" in message
    assert "取消当前任务" in message and "新对话" in message


def test_notice_only_once_per_episode_and_rearmed_after_activity() -> None:
    clock = _Clock(0.0)
    watchdog = StallWatchdog(stall_timeout=60, clock=clock)
    watchdog.register("run-1")
    watchdog.note_activity("run-1", now=0.0)
    watchdog.note_pending_inbound("run-1", True)

    clock.value = 61.0
    notices = watchdog.tick()
    assert len(notices) == 1
    notice = notices[0]
    assert isinstance(notice, StallNotice)
    assert notice.run_id == "run-1"
    assert notice.idle_seconds == 61.0
    assert notice.event == STALL_EVENT == "run.stalled"
    payload = notice.as_payload()
    assert payload["run_id"] == "run-1"
    assert "/stop" in payload["hint"] and "/new" in payload["hint"]

    clock.value = 500.0
    assert watchdog.tick() == []  # one notice per episode
    assert watchdog.is_notified("run-1")

    # Genuine progress clears the latch; the run may stall again later.
    watchdog.note_activity("run-1", now=clock.value)
    assert not watchdog.is_notified("run-1")
    assert watchdog.tick() == []
    clock.value += 90.0
    assert len(watchdog.tick()) == 1


def test_pending_drain_clears_the_latch() -> None:
    clock = _Clock(0.0)
    watchdog = StallWatchdog(stall_timeout=30, clock=clock)
    watchdog.register("run-1")
    watchdog.note_activity("run-1", now=0.0)
    watchdog.note_pending_inbound("run-1", True)
    clock.value = 31.0
    assert len(watchdog.tick()) == 1
    watchdog.note_pending_inbound("run-1", False)
    assert watchdog.tick() == []
    assert not watchdog.is_notified("run-1")


def test_unknown_progress_never_clears_the_latch() -> None:
    clock = _Clock(0.0)
    watchdog = StallWatchdog(stall_timeout=10, clock=clock)
    watchdog.register("run-1")
    watchdog.note_activity("run-1", now=0.0)
    watchdog.note_pending_inbound("run-1", True)
    clock.value = 11.0
    assert len(watchdog.tick()) == 1

    watchdog.mark_progress_unknown("run-1")
    assert watchdog.activity_known("run-1") is False
    clock.value = 10_000.0
    assert watchdog.tick() == []
    assert watchdog.is_notified("run-1")  # an observation gap is not recovery

    # Real activity ends the episode and allows a later one.
    watchdog.note_activity("run-1", now=10_000.0)
    assert not watchdog.is_notified("run-1")
    clock.value += 11.0
    assert len(watchdog.tick()) == 1


def test_terminal_status_removes_the_run() -> None:
    watchdog = StallWatchdog(stall_timeout=10, clock=_Clock())
    watchdog.register("run-1")
    watchdog.register("run-2")
    watchdog.note_terminal("run-1", "completed")
    assert "run-1" not in watchdog
    assert len(watchdog) == 1

    watchdog.note_terminal("run-2", "running")  # not terminal: stay registered
    assert "run-2" in watchdog
    watchdog.note_terminal("run-2", "failed")
    assert "run-2" not in watchdog
    assert watchdog.tick() == []


def test_unregistered_runs_are_silent_and_registration_keeps_state() -> None:
    watchdog = StallWatchdog(stall_timeout=10, clock=_Clock())
    assert watchdog.tick() == []
    watchdog.register("run-1")
    watchdog.note_activity("run-1", now=0.0)
    watchdog.note_pending_inbound("run-1", True)
    # Re-registering (resume/restart) must not erase the episode or activity.
    watchdog.register("run-1")
    assert watchdog.activity_known("run-1")
    assert watchdog.has_pending_inbound("run-1")
