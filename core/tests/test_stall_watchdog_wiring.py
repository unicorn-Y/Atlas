"""Production wiring for the per-run stall watchdog (HPACK-56).

The watchdog policy module already had unit tests; these tests pin the runtime
side that used to not exist at all:

* ``run.started`` registers the run, every other non-stall event records
  activity, and a terminal event drops the run;
* the tick emits ``run.stalled`` on the run's socket and replay log, at most
  once per stalled episode;
* a stall notice is not itself activity (otherwise every tick would re-notify);
* pending inbound comes from the live steer queue, falling back to the run's
  ``waiting`` status when no queue item exists;
* the periodic task started by the server lifespan emits the notice and can be
  cancelled;
* the event name is identical in the backend, the renderer ``known`` set, and
  the ``AgentEventType`` union.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from atlas.api import event_names
from atlas.api.runtime import RuntimeManager, RunState
from atlas.api.stall_watchdog import STALL_EVENT, StallWatchdog

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_EVENTS_TS = _REPO_ROOT / "frontend/src/renderer/services/runtimeEvents.ts"
_RUNTIME_TS = _REPO_ROOT / "frontend/src/types/runtime.ts"


class _Clock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class _RecordingWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.accepted = False
        self.closed = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition did not become true in time")
        await asyncio.sleep(0.01)


async def _wired_manager(
    clock: _Clock, *, stall_timeout: float = 60.0,
) -> tuple[RuntimeManager, RunState, _RecordingWS, StallWatchdog]:
    watchdog = StallWatchdog(stall_timeout=stall_timeout, clock=clock)
    manager = RuntimeManager(stall_watchdog=watchdog)
    run = RunState("run-stall", "conversation-1", "model-1")
    manager.runs[run.run_id] = run
    ws = _RecordingWS()
    await manager.connect(ws, "conn-1")
    manager.conn_runs["conn-1"] = run.run_id
    return manager, run, ws, watchdog


async def _start_run(manager: RuntimeManager, run: RunState) -> None:
    envelope = run.next_envelope("run.started", {"status": "running"})
    await manager.send_run(run, envelope, fallback_conn_id="conn-1")


@pytest.mark.asyncio
async def test_run_started_registers_and_every_event_records_activity() -> None:
    clock = _Clock(0.0)
    manager, run, _ws, watchdog = await _wired_manager(clock)
    assert manager.stall_watchdog is watchdog
    try:
        assert not watchdog.is_registered(run.run_id)
        await _start_run(manager, run)
        assert watchdog.is_registered(run.run_id)
        assert watchdog.activity_known(run.run_id)

        clock.value = 30.0
        envelope = run.next_envelope("message.delta", {"content": "still working"})
        await manager.send_run(run, envelope, fallback_conn_id="conn-1")
        assert watchdog.idle_seconds(run.run_id) == 0.0

        # No pending inbound: a silent run is not reported as stalled.
        clock.value = 200.0
        assert await manager.check_stalled_runs() == []
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_tick_emits_one_run_stalled_per_episode_for_queued_inbound() -> None:
    clock = _Clock(0.0)
    manager, run, ws, watchdog = await _wired_manager(clock)
    try:
        await _start_run(manager, run)
        # The real steer queue is the pending-inbound signal: the user asked for
        # work the kernel has not applied yet.
        run.steer_queue.put_nowait({"content": "please continue", "event_id": "steer-1"})

        clock.value = 61.0
        emitted = await manager.check_stalled_runs()
        assert len(emitted) == 1
        payload = emitted[0]
        assert payload["run_id"] == run.run_id
        assert payload["idle_seconds"] == 61.0
        assert "/stop" in payload["message"] and "/new" in payload["hint"]
        assert payload["event"] == STALL_EVENT

        # The wire frame and the replay log both carry the notice.
        assert ws.sent[-1]["event"] == "run.stalled"
        assert ws.sent[-1]["data"] == payload
        assert run.events[-1]["event"] == "run.stalled"
        assert run.events[-1]["data"] == payload

        # One notice per episode: more idle time must not repeat it.
        clock.value = 500.0
        assert await manager.check_stalled_runs() == []

        # A notice is not progress; its own emission did not reset the clock.
        assert watchdog.idle_seconds(run.run_id) >= 61.0
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_steer_drain_clears_the_latch_and_new_inbound_rearms_it() -> None:
    clock = _Clock(0.0)
    manager, run, _ws, watchdog = await _wired_manager(clock, stall_timeout=30.0)
    try:
        await _start_run(manager, run)
        run.steer_queue.put_nowait({"content": "one", "event_id": "steer-1"})
        clock.value = 31.0
        assert len(await manager.check_stalled_runs()) == 1
        assert watchdog.is_notified(run.run_id)

        run.steer_queue.get_nowait()
        clock.value = 32.0
        assert await manager.check_stalled_runs() == []
        assert not watchdog.is_notified(run.run_id)

        # A later inbound item is a new episode and may notify again.
        run.steer_queue.put_nowait({"content": "two", "event_id": "steer-2"})
        clock.value = 100.0
        assert len(await manager.check_stalled_runs()) == 1
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_waiting_status_is_the_documented_pending_inbound_fallback() -> None:
    clock = _Clock(0.0)
    manager, run, _ws, _watchdog = await _wired_manager(clock, stall_timeout=30.0)
    try:
        await _start_run(manager, run)
        # No queue item, but the run is waiting (approval/plan/input): the
        # fallback treats that as outstanding inbound work.
        run.status = "waiting"
        clock.value = 31.0
        emitted = await manager.check_stalled_runs()
        assert len(emitted) == 1
        assert emitted[0]["run_id"] == run.run_id
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_terminal_event_drops_the_run_from_the_watchdog() -> None:
    clock = _Clock(0.0)
    manager, run, _ws, watchdog = await _wired_manager(clock, stall_timeout=30.0)
    try:
        await _start_run(manager, run)
        run.steer_queue.put_nowait({"content": "pending", "event_id": "steer-1"})
        clock.value = 31.0
        assert len(await manager.check_stalled_runs()) == 1

        run.status = "cancelled"
        envelope = run.next_envelope("run.cancelled", {})
        await manager.send_run(run, envelope, fallback_conn_id="conn-1")
        assert run.run_id not in watchdog
        assert watchdog.tick(now=10_000.0) == []
        assert await manager.check_stalled_runs(now=10_000.0) == []
    finally:
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_lifespan_started_tick_task_emits_and_cancels() -> None:
    clock = _Clock(0.0)
    manager, run, _ws, _watchdog = await _wired_manager(clock, stall_timeout=5.0)
    try:
        await _start_run(manager, run)
        run.steer_queue.put_nowait({"content": "stuck", "event_id": "steer-1"})
        clock.value = 100.0
        task = manager.start_stall_watchdog(tick_seconds=0.01)
        assert task is not None
        await _wait_until(
            lambda: any(event["event"] == "run.stalled" for event in run.events),
        )
        await manager.stop_stall_watchdog()
        assert task.done()
        assert manager.stall_tick_task is None
    finally:
        await manager.stop_stall_watchdog()
        manager.disconnect("conn-1")


@pytest.mark.asyncio
async def test_manager_uses_the_process_watchdog_by_default() -> None:
    from atlas.api.stall_watchdog import get_stall_watchdog, reset_stall_watchdog

    reset_stall_watchdog()
    manager = RuntimeManager()
    try:
        assert manager.stall_watchdog is get_stall_watchdog()
        # No tick task without the lifespan: attaching the policy is inert.
        assert manager.stall_tick_task is None
        assert await manager.check_stalled_runs() == []
    finally:
        await manager.close()
        reset_stall_watchdog()


def test_run_stalled_is_registered_in_all_three_event_sources() -> None:
    assert STALL_EVENT == "run.stalled"
    assert "run.stalled" in event_names.DESKTOP_EVENTS
    assert event_names.is_renderer_event("run.stalled")
    assert "'run.stalled'" in _RUNTIME_EVENTS_TS.read_text(encoding="utf-8")
    assert "'run.stalled'" in _RUNTIME_TS.read_text(encoding="utf-8")