"""MCP server liveness probing with bounded reconnect (self-healing).

A single probe decides whether a server is healthy, degraded (some failures),
or dead (too many consecutive failures). The first transition to dead triggers
one reconnect attempt; a later successful probe returns the server to healthy
while keeping the reconnect history. Sleep/clock are injected for tests, and
``run`` exits as soon as its stop event is set.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

import structlog

log = structlog.get_logger()

__all__ = [
    "LivenessMonitor",
    "LivenessPolicy",
    "LivenessReport",
    "LivenessState",
]

LivenessState = Literal["healthy", "degraded", "dead"]


@dataclass(frozen=True, slots=True)
class LivenessPolicy:
    """Probe cadence and failure thresholds for one MCP server."""

    interval: float = 30.0
    timeout: float = 10.0
    failures_before_dead: int = 3
    backoff_factor: float = 1.5
    max_interval: float = 300.0

    def __post_init__(self) -> None:
        for name in ("interval", "timeout", "max_interval"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"liveness policy {name} must be a number")
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise ValueError(f"liveness policy {name} must be positive")
        if self.max_interval < self.interval:
            raise ValueError("liveness policy max_interval must be >= interval")
        if (
            not isinstance(self.failures_before_dead, int)
            or isinstance(self.failures_before_dead, bool)
            or self.failures_before_dead < 1
        ):
            raise ValueError("liveness policy failures_before_dead must be a positive integer")
        if (
            isinstance(self.backoff_factor, bool)
            or not isinstance(self.backoff_factor, (int, float))
            or not math.isfinite(float(self.backoff_factor))
            or float(self.backoff_factor) < 1.0
        ):
            raise ValueError("liveness policy backoff_factor must be >= 1")


@dataclass(frozen=True, slots=True)
class LivenessReport:
    """A read-only snapshot of one server's liveness state."""

    state: LivenessState
    consecutive_failures: int
    total_failures: int
    last_ok_at: float | None
    last_error: str | None
    next_interval: float
    reconnects: int


class _ProbeError(Exception):
    """Internal marker: the probe failed (timeout or exception)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ReconnectError(Exception):
    """Internal marker: the reconnect callback failed; the reason is safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LivenessMonitor:
    """Track one server's probe outcomes and trigger a single reconnect on death."""

    def __init__(
        self,
        policy: LivenessPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
        reconnect: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not isinstance(policy, LivenessPolicy):
            raise ValueError("LivenessMonitor requires a LivenessPolicy")
        if not callable(clock):
            raise ValueError("LivenessMonitor clock must be callable")
        if reconnect is not None and not callable(reconnect):
            raise ValueError("LivenessMonitor reconnect must be callable")
        self._policy = policy
        self._clock = clock
        self._reconnect = reconnect
        self._state: LivenessState = "healthy"
        self._consecutive_failures = 0
        self._total_failures = 0
        self._last_ok_at: float | None = None
        self._last_error: str | None = None
        self._next_interval = policy.interval
        self._reconnects = 0
        self._reconnect_attempted = False

    @property
    def policy(self) -> LivenessPolicy:
        return self._policy

    def state(self) -> LivenessReport:
        """Read-only snapshot of the current liveness facts."""
        return LivenessReport(
            state=self._state,
            consecutive_failures=self._consecutive_failures,
            total_failures=self._total_failures,
            last_ok_at=self._last_ok_at,
            last_error=self._last_error,
            next_interval=self._next_interval,
            reconnects=self._reconnects,
        )

    def reset(self) -> None:
        """Forget all history (a restarted server starts from a clean slate)."""
        self._state = "healthy"
        self._consecutive_failures = 0
        self._total_failures = 0
        self._last_ok_at = None
        self._last_error = None
        self._next_interval = self._policy.interval
        self._reconnects = 0
        self._reconnect_attempted = False

    async def check(self, probe: Callable[[], Awaitable[Any]]) -> LivenessReport:
        """Run one probe and update the state machine."""
        if not callable(probe):
            raise ValueError("LivenessMonitor probe must be callable")
        try:
            await self._run_probe(probe)
        except _ProbeError as failure:
            await self._note_failure(failure.reason)
        else:
            self._note_success()
        return self.state()

    async def _run_probe(self, probe: Callable[[], Awaitable[Any]]) -> None:
        try:
            await asyncio.wait_for(probe(), timeout=self._policy.timeout)
        except TimeoutError as exc:
            raise _ProbeError("timeout") from exc
        except Exception as exc:  # noqa: BLE001 - re-raised as the internal marker
            raise _ProbeError(type(exc).__name__) from exc

    def _note_success(self) -> None:
        recovered = self._state == "dead"
        self._state = "healthy"
        self._consecutive_failures = 0
        self._last_ok_at = self._clock()
        self._last_error = None
        self._next_interval = self._policy.interval
        self._reconnect_attempted = False
        if recovered:
            log.info("mcp.liveness_recovered", reconnects=self._reconnects)

    async def _note_failure(self, reason: str) -> None:
        self._total_failures += 1
        self._consecutive_failures += 1
        self._last_error = reason
        exponent = min(self._consecutive_failures, 32)
        backoff = float(self._policy.interval) * float(self._policy.backoff_factor) ** exponent
        self._next_interval = min(backoff, float(self._policy.max_interval))
        if self._consecutive_failures >= self._policy.failures_before_dead:
            self._state = "dead"
            if not self._reconnect_attempted and self._reconnect is not None:
                self._reconnect_attempted = True
                await self._attempt_reconnect()
        else:
            self._state = "degraded"

    async def _attempt_reconnect(self) -> None:
        try:
            await self._run_reconnect()
        except _ReconnectError as failure:
            # A failed reconnect is a recorded fact, not an error for the probe
            # caller: the next successful probe still heals the server.
            self._last_error = failure.reason
            log.warning("mcp.liveness_reconnect_failed", error=failure.reason)
            return
        self._reconnects += 1
        log.info("mcp.liveness_reconnect", reconnects=self._reconnects)

    async def _run_reconnect(self) -> None:
        reconnect = self._reconnect
        assert reconnect is not None
        try:
            await asyncio.wait_for(reconnect(), timeout=self._policy.timeout)
        except TimeoutError as exc:
            raise _ReconnectError("reconnect:timeout") from exc
        except Exception as exc:  # noqa: BLE001 - re-raised as the internal marker
            raise _ReconnectError(f"reconnect:{type(exc).__name__}") from exc

    async def run(
        self,
        stop: asyncio.Event,
        probe: Callable[[], Awaitable[Any]],
    ) -> None:
        """Probe until ``stop`` is set, waiting ``next_interval`` between checks."""
        while not stop.is_set():
            report = await self.check(probe)
            if stop.is_set():
                return
            timed_out = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=report.next_interval)
            except TimeoutError:
                timed_out = True
            if timed_out:
                continue
