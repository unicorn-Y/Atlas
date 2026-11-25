"""HPACK-43: liveness probing, bounded reconnect, and stop-driven run loop."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from atlas.mcp.liveness import LivenessMonitor, LivenessPolicy, LivenessReport


def _policy(**overrides: Any) -> LivenessPolicy:
    values: dict[str, Any] = {
        "interval": 0.01,
        "timeout": 0.5,
        "failures_before_dead": 2,
        "backoff_factor": 2.0,
        "max_interval": 0.05,
    }
    values.update(overrides)
    return LivenessPolicy(**values)


@pytest.mark.unit
def test_policy_validation() -> None:
    with pytest.raises(ValueError):
        LivenessPolicy(interval=0)
    with pytest.raises(ValueError):
        LivenessPolicy(failures_before_dead=0)
    with pytest.raises(ValueError):
        LivenessPolicy(backoff_factor=0.5)
    with pytest.raises(ValueError):
        LivenessPolicy(interval=10.0, max_interval=5.0)


@pytest.mark.unit
async def test_dead_transition_triggers_reconnect_once_then_recovers() -> None:
    reconnects: list[int] = []

    async def reconnect() -> None:
        reconnects.append(len(reconnects) + 1)

    monitor = LivenessMonitor(_policy(), reconnect=reconnect)

    async def failing() -> None:
        raise ConnectionError("server went away")

    first = await monitor.check(failing)
    assert first.state == "degraded"
    assert first.consecutive_failures == 1
    assert first.total_failures == 1
    assert first.last_error == "ConnectionError"
    assert first.next_interval == pytest.approx(0.02)
    assert reconnects == []

    dead = await monitor.check(failing)
    assert dead.state == "dead"
    assert dead.consecutive_failures == 2
    assert dead.total_failures == 2
    assert dead.reconnects == 1
    assert reconnects == [1]
    assert dead.next_interval == pytest.approx(0.04)

    still_dead = await monitor.check(failing)
    assert still_dead.state == "dead"
    assert still_dead.reconnects == 1
    assert reconnects == [1]
    assert still_dead.next_interval == pytest.approx(0.05)

    async def healthy() -> None:
        return None

    recovered = await monitor.check(healthy)
    assert recovered.state == "healthy"
    assert recovered.consecutive_failures == 0
    assert recovered.reconnects == 1
    assert recovered.last_ok_at is not None
    assert recovered.next_interval == pytest.approx(0.01)
    assert recovered.last_error is None


@pytest.mark.unit
async def test_reconnect_failure_is_recorded_not_raised() -> None:
    async def reconnect() -> None:
        raise RuntimeError("cannot attach")

    monitor = LivenessMonitor(_policy(failures_before_dead=1), reconnect=reconnect)

    async def failing() -> None:
        raise TimeoutError()

    report = await monitor.check(failing)
    assert report.state == "dead"
    assert report.last_error == "reconnect:RuntimeError"
    assert report.reconnects == 0


@pytest.mark.unit
async def test_probe_timeout_counts_as_failure() -> None:
    policy = _policy(timeout=0.05, failures_before_dead=5)
    monitor = LivenessMonitor(policy)

    async def slow_probe() -> None:
        await asyncio.sleep(0.2)

    report = await monitor.check(slow_probe)
    assert report.state == "degraded"
    assert report.last_error == "timeout"


@pytest.mark.unit
async def test_backoff_is_exponential_and_capped() -> None:
    monitor = LivenessMonitor(_policy(failures_before_dead=99))

    async def failing() -> None:
        raise OSError("no route")

    intervals = []
    for _ in range(6):
        report = await monitor.check(failing)
        intervals.append(round(report.next_interval, 4))
    assert intervals[:3] == [0.02, 0.04, 0.05]
    assert intervals[-1] == 0.05


@pytest.mark.unit
async def test_state_snapshot_and_reset() -> None:
    monitor = LivenessMonitor(_policy())
    snapshot = monitor.state()
    assert isinstance(snapshot, LivenessReport)
    assert snapshot.state == "healthy"
    assert snapshot.next_interval == pytest.approx(0.01)

    async def failing() -> None:
        raise ValueError("bad")

    await monitor.check(failing)
    assert monitor.state().total_failures == 1
    monitor.reset()
    reset = monitor.state()
    assert reset.state == "healthy"
    assert reset.total_failures == 0
    assert reset.reconnects == 0


@pytest.mark.unit
async def test_run_exits_immediately_when_stop_is_already_set() -> None:
    monitor = LivenessMonitor(_policy())
    calls: list[int] = []

    async def probe() -> None:
        calls.append(1)

    stop = asyncio.Event()
    stop.set()
    started = time.monotonic()
    await asyncio.wait_for(monitor.run(stop, probe), timeout=1.0)
    assert calls == []
    assert time.monotonic() - started < 0.5


@pytest.mark.unit
async def test_run_probes_once_then_stops_from_the_probe() -> None:
    monitor = LivenessMonitor(_policy(interval=30.0, max_interval=30.0))
    stop = asyncio.Event()
    calls: list[int] = []

    async def probe() -> None:
        calls.append(1)
        stop.set()

    started = time.monotonic()
    await asyncio.wait_for(monitor.run(stop, probe), timeout=1.0)
    assert calls == [1]
    assert time.monotonic() - started < 0.5
    assert monitor.state().state == "healthy"


@pytest.mark.unit
def test_monitor_requires_policy_and_callables() -> None:
    with pytest.raises(ValueError):
        LivenessMonitor(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        LivenessMonitor(_policy(), clock=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        LivenessMonitor(_policy(), reconnect=1)  # type: ignore[arg-type]
