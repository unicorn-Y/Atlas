"""HPACK-56: bounded WebSocket fan-out and concurrent-run admission.

Every test drives the real asyncio hub: a real consumer task awaits a real
``send_json`` coroutine, and only the socket object itself is an in-process
double (there is no HTTP server in this module).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from atlas.api.ws_backpressure import (
    DEFAULT_MAX_QUEUE,
    TOO_MANY_RUNS_DETAIL,
    ConcurrentRunLimiter,
    WSBackpressureHub,
    _resolve_max_concurrent_runs,
)

pytestmark = pytest.mark.unit


def _delta(content: str, sequence: int, *, attempt_id: str = "a1") -> dict[str, Any]:
    return {
        "type": "agent_event",
        "run_id": "run-1",
        "sequence": sequence,
        "event": "message.delta",
        "data": {"content": content, "attempt_id": attempt_id},
    }


def _terminal(event: str, sequence: int) -> dict[str, Any]:
    return {
        "type": "agent_event",
        "run_id": "run-1",
        "sequence": sequence,
        "event": event,
        "data": {"result": event.removeprefix("run.")},
    }


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition did not become true in time")
        await asyncio.sleep(0.01)


class _RecordingWS:
    def __init__(self, release: asyncio.Event | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._release = release

    async def send_json(self, data: dict[str, Any]) -> None:
        if self._release is not None:
            await self._release.wait()
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


class _HangingWS:
    def __init__(self, never: asyncio.Event) -> None:
        self._never = never
        self.closed = False

    async def send_json(self, data: dict[str, Any]) -> None:
        await self._never.wait()

    async def close(self) -> None:
        self.closed = True


async def test_enqueue_never_blocks_on_a_slow_consumer() -> None:
    hub = WSBackpressureHub(max_queue=256, send_timeout=5.0)
    release = asyncio.Event()
    ws = _RecordingWS(release)
    started = time.perf_counter()
    try:
        for index in range(50):
            assert hub.enqueue("conn-slow", ws, _delta(str(index), index))
        elapsed = time.perf_counter() - started
        assert elapsed < 0.1
        assert hub.active_connections == 1
    finally:
        hub.detach("conn-slow")
        await asyncio.sleep(0)
    assert hub.active_connections == 0


async def test_preview_deltas_merge_and_stay_bounded() -> None:
    hub = WSBackpressureHub(max_queue=4, send_timeout=5.0)
    release = asyncio.Event()
    ws = _RecordingWS(release)
    envelopes = [_delta(f"{index},", index) for index in range(20)]
    try:
        for envelope in envelopes:
            hub.enqueue("conn-merge", ws, envelope)
        # The consumer task has not been scheduled yet: 4 entries fit, the rest
        # were merged into the newest delta.
        assert hub.queue_depth("conn-merge") == 4
        assert envelopes[3]["data"]["content"] == "3,"  # envelope not mutated
        release.set()
        await _wait_until(lambda: len(ws.sent) == 4)
        assert hub.queue_depth("conn-merge") == 0
        joined = "".join(
            frame["data"]["content"] for frame in ws.sent
            if frame.get("event") == "message.delta"
        )
        assert joined == "".join(str(index) + "," for index in range(20))
        assert hub.stats()["dropped"] == 0
    finally:
        hub.detach("conn-merge")
        await asyncio.sleep(0)


async def test_preview_overflow_drops_before_evicting_state() -> None:
    hub = WSBackpressureHub(max_queue=2, send_timeout=5.0)
    release = asyncio.Event()
    ws = _RecordingWS(release)
    try:
        for index in range(2):  # different attempts cannot merge
            hub.enqueue("conn-drop", ws, _delta(str(index), index, attempt_id=f"a{index}"))
        assert hub.enqueue(
            "conn-drop", ws, _delta("dropped", 2, attempt_id="a2"),
        ) is False
        assert hub.queue_depth("conn-drop") == 2
        assert hub.stats()["dropped"] == 1
        release.set()
        await _wait_until(lambda: len(ws.sent) == 2)
        contents = [
            frame["data"]["content"] for frame in ws.sent
            if frame.get("event") == "message.delta"
        ]
        # Reserving capacity for the control frame may evict one already queued
        # preview; the missing sequence is recovered from the run event log.
        assert contents == ["1"]
        assert any(frame.get("control") == "resync_required" for frame in ws.sent)
    finally:
        hub.detach("conn-drop")
        await asyncio.sleep(0)


async def test_terminal_event_is_delivered_from_a_full_queue() -> None:
    hub = WSBackpressureHub(max_queue=3, send_timeout=5.0)
    release = asyncio.Event()
    ws = _RecordingWS(release)
    try:
        for index in range(3):
            hub.enqueue(
                "conn-terminal", ws, _delta(str(index), index, attempt_id=f"a{index}"),
            )
        assert hub.enqueue("conn-terminal", ws, _terminal("run.completed", 4)) is True
        assert hub.queue_depth("conn-terminal") == 3  # oldest preview evicted
        release.set()
        await _wait_until(lambda: len(ws.sent) == 3)
        events = [frame.get("event") for frame in ws.sent if frame.get("type") == "agent_event"]
        assert events[-1] == "run.completed"
        assert events == ["message.delta", "run.completed"]
        assert any(frame.get("control") == "resync_required" for frame in ws.sent)
        # One preview made room for the terminal frame and another for the
        # explicit resync control frame.
        assert hub.stats()["evicted"] == 2
    finally:
        hub.detach("conn-terminal")
        await asyncio.sleep(0)


async def test_terminal_event_survives_a_queue_of_only_critical_frames() -> None:
    hub = WSBackpressureHub(max_queue=1, send_timeout=5.0)
    release = asyncio.Event()
    ws = _RecordingWS(release)
    approval = {
        "type": "agent_event", "run_id": "run-1", "sequence": 1,
        "event": "approval.required", "data": {"event_id": "ev-1"},
    }
    try:
        assert hub.enqueue("conn-critical", ws, approval) is True
        assert hub.enqueue("conn-critical", ws, _terminal("run.cancelled", 2)) is True
        assert hub.queue_depth("conn-critical") == 2  # soft bound yields to lifecycle
        release.set()
        await _wait_until(lambda: len(ws.sent) == 2)
        assert [frame["event"] for frame in ws.sent] == [
            "approval.required", "run.cancelled",
        ]
    finally:
        hub.detach("conn-critical")
        await asyncio.sleep(0)


async def test_send_timeout_closes_and_detaches_the_connection() -> None:
    hub = WSBackpressureHub(max_queue=4, send_timeout=0.05)
    never = asyncio.Event()
    ws = _HangingWS(never)
    hub.enqueue("conn-dead", ws, _delta("x", 1))
    await _wait_until(lambda: ws.closed and hub.active_connections == 0)
    assert hub.stats()["sent"] == 0
    hub.detach("conn-dead")  # idempotent after the consumer detached it


def test_limiter_admits_ten_and_releases_slots() -> None:
    limiter = ConcurrentRunLimiter(10)
    for index in range(10):
        assert limiter.try_acquire(f"run-{index}")
    assert limiter.active_count == 10
    assert limiter.try_acquire("run-0") is True  # same id is idempotent
    assert limiter.active_count == 10
    assert limiter.try_acquire("run-10") is False
    assert limiter.acquire_or_none("run-10") is None
    limiter.release("run-3")
    assert limiter.acquire_or_none("run-10") == "run-10"
    assert limiter.active_count == 10
    assert limiter.too_many_runs_detail() == TOO_MANY_RUNS_DETAIL
    assert limiter.too_many_runs_detail() == "Too many concurrent runs"
    limiter.release("run-does-not-exist")  # no-op


def test_limiter_reads_environment_with_defaults_for_invalid_values(monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_MAX_CONCURRENT_RUNS", "3")
    assert _resolve_max_concurrent_runs() == 3
    monkeypatch.setenv("ATLAS_MAX_CONCURRENT_RUNS", "not-a-number")
    assert _resolve_max_concurrent_runs() == 10
    monkeypatch.setenv("ATLAS_MAX_CONCURRENT_RUNS", "0")
    assert _resolve_max_concurrent_runs() == 10
    monkeypatch.setenv("ATLAS_MAX_CONCURRENT_RUNS", "-4")
    assert _resolve_max_concurrent_runs() == 10
    monkeypatch.delenv("ATLAS_MAX_CONCURRENT_RUNS")
    assert _resolve_max_concurrent_runs() == 10
    assert DEFAULT_MAX_QUEUE == 256
