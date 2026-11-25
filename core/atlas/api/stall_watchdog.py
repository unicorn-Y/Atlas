"""Per-run stall detection: one actionable notice per stuck episode.

The watchdog owns only the notify-once policy for "a run has outstanding
inbound work but has produced no progress". Progress comes from real run
events: every emitted frame calls :meth:`StallWatchdog.note_activity`, and the
watchdog never invents a parallel clock from turn-start or inbound timestamps.

Pending inbound is a policy gate, not a delivery obligation. A progress
snapshot that lost its timestamp is *unknown*, not recovered: an observation
gap holds the latch instead of clearing it, so one stall episode can never
produce a second notice without genuine activity in between.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog

log = structlog.get_logger(__name__)

DEFAULT_STALL_TIMEOUT_SECONDS = 300.0
STALL_EVENT = "run.stalled"
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})

_STALL_TIMEOUT_ENV = "ATLAS_SESSION_STALL_TIMEOUT"
_STALL_HINT = "发送 /stop 取消当前任务，或发送 /new 开始一个新对话。"


def should_emit_session_stall_notification(
    *,
    timeout_seconds: float,
    idle_seconds: float | None,
    has_pending_inbound: bool,
    already_notified: bool,
) -> bool:
    """True when this run should receive its one stall notice."""
    return (
        timeout_seconds > 0
        and has_pending_inbound
        and not already_notified
        and idle_seconds is not None
        and idle_seconds >= timeout_seconds
    )


def should_clear_session_stall_notification(
    *,
    timeout_seconds: float,
    idle_seconds: float | None,
    has_pending_inbound: bool,
) -> bool:
    """True when a prior notice may be cleared because the episode ended.

    Unknown progress (``idle_seconds is None``) holds the latch: an
    observation gap is not recovery.
    """
    if not has_pending_inbound or timeout_seconds <= 0:
        return True
    return idle_seconds is not None and idle_seconds < timeout_seconds


def format_session_stall_notification(idle_seconds: float) -> str:
    """User-facing stall warning with the two ways out (/stop, /new)."""
    minutes = max(1, int(float(idle_seconds) // 60))
    return (
        f"⚠️ 我似乎卡住了（已经 {minutes} 分钟没有新的进展）。"
        "发送 /stop 取消当前任务，或发送 /new 开始一个新对话。"
    )


def _finite_float(value: Any) -> float | None:
    """``value`` as a finite float; bools and non-numeric values are unknown."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


@dataclass(frozen=True, slots=True)
class StallNotice:
    """One ``run.stalled`` payload: what stalled, for how long, and what to do."""

    run_id: str
    idle_seconds: float
    message: str
    hint: str = _STALL_HINT
    event: str = STALL_EVENT

    def as_payload(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "idle_seconds": round(self.idle_seconds, 1),
            "message": self.message,
            "hint": self.hint,
            "event": self.event,
        }


@dataclass
class _RunStallState:
    run_id: str
    last_activity: float | None = None
    has_pending_inbound: bool = False
    notified: bool = False


class StallWatchdog:
    """Per-run stall policy; the clock and stall timeout are injectable."""

    def __init__(
        self,
        *,
        stall_timeout: float = DEFAULT_STALL_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stall_timeout = float(stall_timeout)
        self._clock = clock
        self._states: dict[str, _RunStallState] = {}

    @property
    def stall_timeout(self) -> float:
        return self._stall_timeout

    def __len__(self) -> int:
        return len(self._states)

    def __contains__(self, run_id: object) -> bool:
        return run_id in self._states

    # -- state updates -----------------------------------------------------

    def register(self, run_id: str) -> None:
        """Track a run. Re-registering an existing run keeps its episode state."""
        if run_id:
            self._states.setdefault(run_id, _RunStallState(run_id=run_id))

    def note_activity(self, run_id: str, now: float | None = None) -> None:
        """Record genuine progress: it starts a new episode and clears the latch."""
        if not run_id:
            return
        state = self._states.get(run_id)
        if state is None:
            state = self._states[run_id] = _RunStallState(run_id=run_id)
        timestamp = _finite_float(now)
        state.last_activity = self._clock() if timestamp is None else timestamp
        state.notified = False

    def mark_progress_unknown(self, run_id: str) -> None:
        """The shared progress snapshot lost its timestamp; hold the latch."""
        state = self._states.get(run_id)
        if state is None:
            state = self._states[run_id] = _RunStallState(run_id=run_id)
        state.last_activity = None

    def note_pending_inbound(self, run_id: str, has_pending_inbound: bool) -> None:
        """Set whether the run has inbound work that has not been applied yet."""
        if not run_id:
            return
        state = self._states.get(run_id)
        if state is None:
            state = self._states[run_id] = _RunStallState(run_id=run_id)
        state.has_pending_inbound = bool(has_pending_inbound)

    def note_terminal(self, run_id: str, status: str = "completed") -> None:
        """Drop a finished run; a non-terminal status is left alone."""
        if status in TERMINAL_RUN_STATUSES:
            self.discard(run_id)

    def discard(self, run_id: str) -> None:
        self._states.pop(run_id, None)

    # -- observation -------------------------------------------------------

    def is_registered(self, run_id: str) -> bool:
        return run_id in self._states

    def is_notified(self, run_id: str) -> bool:
        state = self._states.get(run_id)
        return bool(state and state.notified)

    def activity_known(self, run_id: str) -> bool:
        state = self._states.get(run_id)
        return bool(state and state.last_activity is not None)

    def has_pending_inbound(self, run_id: str) -> bool:
        state = self._states.get(run_id)
        return bool(state and state.has_pending_inbound)

    def idle_seconds(self, run_id: str, now: float | None = None) -> float | None:
        """Seconds since the last activity, or ``None`` when progress is unknown."""
        state = self._states.get(run_id)
        if state is None or state.last_activity is None:
            return None
        current = self._clock() if now is None else float(now)
        return max(0.0, current - state.last_activity)

    def tick(self, now: float | None = None) -> list[StallNotice]:
        """Advance every run's policy and return the notices due this tick.

        Recovery (new activity) clears the latch eagerly in
        :meth:`note_activity`; here a run whose inbound drained or whose idle
        time fell back under the threshold is also cleared. A run with no
        activity timestamp never clears and never notified.
        """
        current = self._clock() if now is None else float(now)
        notices: list[StallNotice] = []
        for run_id, state in list(self._states.items()):
            idle = None if state.last_activity is None else max(0.0, current - state.last_activity)
            if state.notified and should_clear_session_stall_notification(
                timeout_seconds=self._stall_timeout,
                idle_seconds=idle,
                has_pending_inbound=state.has_pending_inbound,
            ):
                state.notified = False
            if should_emit_session_stall_notification(
                timeout_seconds=self._stall_timeout,
                idle_seconds=idle,
                has_pending_inbound=state.has_pending_inbound,
                already_notified=state.notified,
            ):
                state.notified = True
                idle_value = float(idle or 0.0)
                notices.append(StallNotice(
                    run_id=run_id,
                    idle_seconds=idle_value,
                    message=format_session_stall_notification(idle_value),
                ))
        return notices


_WATCHDOG: StallWatchdog | None = None


def _resolve_stall_timeout() -> float:
    raw = os.environ.get(_STALL_TIMEOUT_ENV)
    if raw is None:
        return DEFAULT_STALL_TIMEOUT_SECONDS
    value = _finite_float(raw)
    return value if value is not None and value > 0 else DEFAULT_STALL_TIMEOUT_SECONDS


def get_stall_watchdog() -> StallWatchdog:
    """Process-wide watchdog used by the run event funnel."""
    global _WATCHDOG
    if _WATCHDOG is None:
        _WATCHDOG = StallWatchdog(stall_timeout=_resolve_stall_timeout())
    return _WATCHDOG


def reset_stall_watchdog() -> None:
    """Drop the process-wide watchdog (tests and lifespan resets only)."""
    global _WATCHDOG
    _WATCHDOG = None
