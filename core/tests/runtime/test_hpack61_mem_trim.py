"""HPACK-61: rate-limited heap release with real garbage and injected clocks.

No trim behaviour is mocked: cycles are real objects collected by the real collector,
the platform allocator is the real ``malloc_trim`` probe, and only the clock and the
allocator seam are injected (the documented seams).
"""

from __future__ import annotations

import gc
import platform
import sys
import threading
import weakref

import pytest

from atlas.runtime.mem_trim import (
    _reset_state_for_tests,
    collect_memory_snapshot,
    mark_activity,
    note_agent_closed,
    trim_memory,
    trim_memory_when_idle,
)

pytestmark = pytest.mark.unit

ENABLED = {
    "runtime": {
        "mem_trim": {"enabled": True, "cooldown_seconds": 60.0, "force_floor_seconds": 5.0}
    }
}
DISABLED = {"runtime": {"mem_trim": {"enabled": False}}}


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class _Cycle:
    pass


def _leaked_cycle() -> weakref.ref:
    """A reference cycle reachable only from itself; only a full collection frees it."""
    obj = _Cycle()
    obj.self = obj  # type: ignore[attr-defined]
    return weakref.ref(obj)


@pytest.fixture(autouse=True)
def _clean_trim_state():
    _reset_state_for_tests()
    yield
    gc.enable()  # a failed assertion must not leave the collector disabled
    _reset_state_for_tests()


def test_cooldown_and_force_floor_with_injected_clock():
    calls: list[int] = []

    def allocator() -> bool:
        calls.append(1)
        return True

    clock = Clock(100.0)
    assert trim_memory(force=True, clock=clock, config=ENABLED, allocator=allocator) is True
    clock.now = 102.0  # inside the 5 s forced floor
    assert trim_memory(force=True, clock=clock, config=ENABLED, allocator=allocator) is False
    clock.now = 106.0
    assert trim_memory(force=True, clock=clock, config=ENABLED, allocator=allocator) is True
    clock.now = 110.0  # 4 s since the last collection > floor but far inside the 60 s cooldown
    assert trim_memory(clock=clock, config=ENABLED, allocator=allocator) is False
    clock.now = 170.0
    assert trim_memory(clock=clock, config=ENABLED, allocator=allocator) is True
    assert len(calls) == 3


def test_collect_false_skips_the_full_collection():
    gc.disable()
    try:
        reference = _leaked_cycle()
        assert reference() is not None
        assert (
            trim_memory(
                force=True,
                collect=False,
                clock=Clock(100.0),
                config=ENABLED,
                allocator=lambda: False,
            )
            is False
        )
        assert reference() is not None, "collect=False must not walk the heap"
        assert (
            trim_memory(
                force=True,
                collect=True,
                clock=Clock(106.0),
                config=ENABLED,
                allocator=lambda: False,
            )
            is False
        )
        assert reference() is None, "collect=True must reclaim the cycle"
    finally:
        gc.enable()


@pytest.mark.skipif(
    sys.platform == "linux" and platform.libc_ver()[0].lower() == "glibc",
    reason="on glibc the real malloc_trim may legitimately release pages",
)
def test_platform_without_malloc_trim_returns_false_but_still_collects():
    gc.disable()
    try:
        reference = _leaked_cycle()
        assert trim_memory(force=True, clock=Clock(100.0), config=ENABLED) is False
        assert reference() is None, "the collection is allocator-independent"
    finally:
        gc.enable()


def test_disabled_config_is_inert():
    gc.disable()
    try:
        reference = _leaked_cycle()
        calls: list[int] = []
        assert (
            trim_memory(
                force=True,
                config=DISABLED,
                allocator=lambda: calls.append(1) or True,
            )
            is False
        )
        assert calls == []
        assert reference() is not None
    finally:
        gc.enable()


def test_allocator_failure_is_contained_and_stamped():
    attempts: list[str] = []

    def failing_allocator() -> bool:
        attempts.append("called")
        raise RuntimeError("allocator unavailable")

    clock = Clock(100.0)
    assert (
        trim_memory(
            force=True,
            collect=False,
            clock=clock,
            config=ENABLED,
            allocator=failing_allocator,
        )
        is False
    )
    clock.now = 101.0  # inside the floor: no second call, no escaping exception
    assert (
        trim_memory(
            force=True,
            collect=False,
            clock=clock,
            config=ENABLED,
            allocator=failing_allocator,
        )
        is False
    )
    clock.now = 106.0
    assert (
        trim_memory(
            force=True,
            collect=False,
            clock=clock,
            config=ENABLED,
            allocator=failing_allocator,
        )
        is False
    )
    assert attempts == ["called", "called"]


def test_idle_collects_once_per_quiet_period_and_rearms_on_agent_close():
    gc.disable()
    try:
        clock = Clock(2000.0)

        def provider() -> tuple[float, float | None]:
            return (600.0, 1000.0)

        first = _leaked_cycle()
        assert (
            trim_memory_when_idle(
                reason="timer",
                quiet_state_provider=provider,
                config=ENABLED,
                clock=clock,
                allocator=lambda: False,
            )
            is False
        )
        assert first() is None, "the first quiet period earns a full collection"

        second = _leaked_cycle()
        trim_memory_when_idle(
            reason="timer",
            quiet_state_provider=provider,
            config=ENABLED,
            clock=clock,
            allocator=lambda: False,
        )
        assert second() is not None, "a second tick in the same quiet period only trims pages"

        note_agent_closed()
        trim_memory_when_idle(
            reason="timer",
            quiet_state_provider=provider,
            config=ENABLED,
            clock=clock,
            allocator=lambda: False,
        )
        assert second() is None, "an agent close re-arms the full collection"
    finally:
        gc.enable()


def test_idle_below_threshold_never_runs_a_full_collection():
    gc.disable()
    try:
        reference = _leaked_cycle()
        assert (
            trim_memory_when_idle(
                reason="timer",
                quiet_state_provider=lambda: (299.0, 1.0),
                idle_after=300.0,
                config=ENABLED,
                clock=Clock(1000.0),
                allocator=lambda: False,
            )
            is False
        )
        assert reference() is not None
    finally:
        gc.enable()


def test_default_provider_measures_from_marked_activity():
    gc.disable()
    try:
        reference = _leaked_cycle()
        mark_activity(clock=Clock(100.0))
        assert (
            trim_memory_when_idle(
                reason="timer",
                config=ENABLED,
                clock=Clock(500.0),
                allocator=lambda: False,
            )
            is False
        )
        assert reference() is None
    finally:
        gc.enable()


def test_memory_snapshot_reports_threads_and_optional_history():
    snapshot = collect_memory_snapshot(history_bytes=4096)
    assert snapshot["thread_count"] == threading.active_count()
    assert snapshot["history_bytes"] == 4096
    assert set(snapshot) >= {"rss_kib", "rss_anon_kib", "thread_count", "history_bytes"}
