"""Durable Ralph task definitions, statuses, transitions, and round results.

The foreground Ralph loop (:mod:`atlas.agent.ralph_loop`) is a single call that
cannot survive a process restart.  This module holds the durable half of the
contract: a task definition (immutable objective, completion promise, iteration
and resource budgets), a closed set of statuses, an explicit transition matrix
that every controller operation is checked against, and the typed round result
the injected runner returns.

Statuses
--------
``running``        a round may be started right now.
``paused``         the operator paused the task; no round starts.
``paused_budget``  iteration, token, or duration budget is exhausted.
``completed``      terminal: completion promise hit or the operator completed it.
``cancelled``      terminal: the operator cancelled the task.
``failed``         terminal: consecutive round failures tripped the circuit breaker.

Terminal statuses never leave; the only self-transitions allowed are the
idempotent ``cancel``/``complete`` repeats.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

RalphStatus = Literal[
    "running",
    "paused",
    "paused_budget",
    "completed",
    "cancelled",
    "failed",
]

STATUS_RUNNING: RalphStatus = "running"
STATUS_PAUSED: RalphStatus = "paused"
STATUS_PAUSED_BUDGET: RalphStatus = "paused_budget"
STATUS_COMPLETED: RalphStatus = "completed"
STATUS_CANCELLED: RalphStatus = "cancelled"
STATUS_FAILED: RalphStatus = "failed"

ALL_STATUSES: tuple[RalphStatus, ...] = (
    STATUS_RUNNING,
    STATUS_PAUSED,
    STATUS_PAUSED_BUDGET,
    STATUS_COMPLETED,
    STATUS_CANCELLED,
    STATUS_FAILED,
)

#: Statuses with no outgoing transitions except the idempotent self-repeat.
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {STATUS_COMPLETED, STATUS_CANCELLED, STATUS_FAILED})

#: Persisted state schema version; bump only with a migration.
STATE_VERSION = 1

DEFAULT_MAX_ITERATIONS = 256
MAX_ITERATIONS_LIMIT = 100_000
DEFAULT_FAILURE_THRESHOLD = 3
MAX_OBJECTIVE_CHARS = 20_000
MAX_PROMISE_CHARS = 1_000
MAX_TASK_ID_CHARS = 80
MAX_SUMMARY_CHARS = 2_048
MAX_ERROR_CHARS = 1_024
DEFAULT_MAX_REPORTS_KEPT = 50
DEFAULT_MAX_TASKS = 500

#: Which budget dimension stopped a task (``paused_budget`` detail).
BUDGET_ITERATIONS = "iterations"
BUDGET_TOKENS = "tokens"
BUDGET_DURATION = "duration"

STOP_REASON_PROMISE = "completion_promise"
STOP_REASON_MANUAL = "manual_complete"
STOP_REASON_PAUSE = "user_pause"
STOP_REASON_CANCEL = "user_cancel"
STOP_REASON_FAILURES = "failure_threshold"

TRUNCATION_NOTICE = "… [truncated]"

#: Operation -> current status -> every status the operation may end in.
#:
#: ``tick`` only starts rounds for ``running`` tasks but may end a round in any
#: non-paused outcome.  ``resume`` only leaves the two paused states, and only
#: ``pause`` may enter ``paused``.  Terminal states are reachable once and then
#: only repeat themselves through the same idempotent operation.
TRANSITION_MATRIX: dict[str, dict[str, frozenset[str]]] = {
    "tick": {
        STATUS_RUNNING: frozenset(
            {STATUS_RUNNING, STATUS_COMPLETED, STATUS_FAILED, STATUS_PAUSED_BUDGET}),
    },
    "pause": {
        STATUS_RUNNING: frozenset({STATUS_PAUSED}),
        STATUS_PAUSED: frozenset({STATUS_PAUSED}),
    },
    "resume": {
        STATUS_PAUSED: frozenset({STATUS_RUNNING}),
        STATUS_PAUSED_BUDGET: frozenset({STATUS_RUNNING}),
    },
    "cancel": {
        STATUS_RUNNING: frozenset({STATUS_CANCELLED}),
        STATUS_PAUSED: frozenset({STATUS_CANCELLED}),
        STATUS_PAUSED_BUDGET: frozenset({STATUS_CANCELLED}),
        STATUS_CANCELLED: frozenset({STATUS_CANCELLED}),
    },
    "complete": {
        STATUS_RUNNING: frozenset({STATUS_COMPLETED}),
        STATUS_PAUSED: frozenset({STATUS_COMPLETED}),
        STATUS_PAUSED_BUDGET: frozenset({STATUS_COMPLETED}),
        STATUS_COMPLETED: frozenset({STATUS_COMPLETED}),
    },
}


class RalphError(Exception):
    """Base for machine-routable Ralph failures (DSH ``RalphError`` parity).

    ``code`` is stable and safe to branch on; ``str(exc)`` is the operator-facing
    message.  HTTP and tool layers map the subclasses to their own surfaces.
    """

    code: str = "RALPH_FAILED"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class RalphValidationError(RalphError):
    """A task definition, resume request, or runner contract is invalid."""

    code = "RALPH_INVALID_TASK"


class RalphTransitionError(RalphError):
    """The requested operation is not allowed from the task's current status."""

    code = "RALPH_INVALID_TRANSITION"


class RalphNotFoundError(RalphError):
    """No persisted or cached task carries that id."""

    code = "RALPH_TASK_NOT_FOUND"


class RalphRunnerUnavailableError(RalphError):
    """A round was requested but no runner is injected."""

    code = "RALPH_RUNNER_UNAVAILABLE"


class RalphStoreError(RalphError):
    """The task store could not be read or written."""

    code = "RALPH_STORE_FAILED"


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 ``Z`` string."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def bound_text(text: str, max_chars: int) -> str:
    """Bound one free-text field, keeping the truncation marker inside the limit."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(TRUNCATION_NOTICE):
        return TRUNCATION_NOTICE[:max_chars]
    return f"{text[: max_chars - len(TRUNCATION_NOTICE)]}{TRUNCATION_NOTICE}"


def check_transition(operation: str, current: str, target: str) -> bool:
    """Whether ``operation`` may take a task from ``current`` to ``target``."""
    allowed = TRANSITION_MATRIX.get(operation, {}).get(current, frozenset())
    return target in allowed


def ensure_transition(operation: str, current: str, target: str) -> None:
    """Raise :class:`RalphTransitionError` unless the transition is declared."""
    if check_transition(operation, current, target):
        return
    allowed = sorted(TRANSITION_MATRIX.get(operation, {}).get(current, frozenset()))
    detail = ", ".join(allowed) if allowed else "none"
    raise RalphTransitionError(
        f"Ralph operation {operation!r} is not allowed from status {current!r} "
        f"towards {target!r} (allowed: {detail})")


@dataclass(frozen=True)
class RoundResult:
    """One round's outcome, produced by an injected runner.

    A runner is ``runner(task, iteration) -> RoundResult`` (sync return accepted
    for deterministic drivers; async is the production shape).  It never sees
    the live task object -- the controller passes a snapshot copy.

    Contract:
      * ``tokens_used`` is the round's own spend, not a running total.
      * ``failure`` is a non-empty string to *signal* a failed round; the
        controller only counts signalled failures towards the circuit breaker.
        A runner that raises ``Exception`` instead of signalling has produced
        the same kind of failed round: the controller records the exception as
        the failure, so both signalled failures and runner exceptions count
        towards the breaker.  ``BaseException`` (``asyncio.CancelledError``,
        ``KeyboardInterrupt``) is never caught and does not produce a round.
      * ``promise_hit`` means the completion promise was met this round.  The
        controller also treats an occurence of the promise phrase in ``summary``
        as a hit, so a sentinel such as ``<promise>DONE</promise>`` works even
        when the runner does not inspect it.
      * ``summary`` is the bounded round report; it becomes the task's progress.
      * ``duration_seconds`` overrides the wall-clock measurement when given;
        this keeps budget tests deterministic.  ``None`` means "measure".
      * ``handoff`` is the bounded structured report that should cross into the
        next round's prompt (the delegation bridge passes the child's full
        report).  It is persisted on the task so a restarted controller still
        hands the last round's report to the next child.
    """

    tokens_used: int = 0
    promise_hit: bool = False
    failure: str = ""
    summary: str = ""
    duration_seconds: float | None = None
    progress: str = ""
    handoff: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.tokens_used, bool) or not isinstance(self.tokens_used, int):
            raise ValueError("RoundResult.tokens_used must be a non-negative integer")
        if self.tokens_used < 0:
            raise ValueError("RoundResult.tokens_used must be a non-negative integer")
        if not isinstance(self.promise_hit, bool):
            raise ValueError("RoundResult.promise_hit must be a boolean")
        for name in ("failure", "summary", "progress"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"RoundResult.{name} must be a string")
        if self.duration_seconds is not None:
            value = self.duration_seconds
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("RoundResult.duration_seconds must be a number or None")
            if value < 0:
                raise ValueError("RoundResult.duration_seconds must not be negative")
        if self.handoff is not None:
            if not isinstance(self.handoff, dict):
                raise ValueError("RoundResult.handoff must be an object or None")
            try:
                json.dumps(self.handoff)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"RoundResult.handoff must be JSON-serializable: {exc}") from exc


def _require_text(
    value: Any,
    name: str,
    *,
    max_chars: int,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Ralph task {name} must be a string")
    if not allow_empty and not value.strip():
        raise ValueError(f"Ralph task {name} must be a non-empty string")
    if len(value) > max_chars:
        raise ValueError(f"Ralph task {name} must be at most {max_chars} characters")
    return value


def _require_metric_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Ralph task {name} must be an integer")
    if value < minimum:
        raise ValueError(f"Ralph task {name} must be >= {minimum}")
    return value


def _require_metric_float(value: Any, name: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Ralph task {name} must be a number")
    if value < minimum:
        raise ValueError(f"Ralph task {name} must be >= {minimum}")
    return float(value)


def _optional_limit_int(value: Any, name: str) -> int | None:
    """Normalize a token limit: ``None`` or ``0`` means unlimited."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Ralph task {name} must be a non-negative integer or None")
    if value < 0:
        raise ValueError(f"Ralph task {name} must be a non-negative integer or None")
    return value or None


def _optional_limit_seconds(value: Any, name: str) -> float | None:
    """Normalize a duration limit: ``None`` or ``0`` means unlimited."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Ralph task {name} must be a non-negative number or None")
    if value < 0:
        raise ValueError(f"Ralph task {name} must be a non-negative number or None")
    return float(value) or None


def _require_status(value: Any) -> RalphStatus:
    if value not in ALL_STATUSES:
        raise ValueError(f"Ralph task status {value!r} is not a known status")
    return value  # type: ignore[return-value]


@dataclass
class RalphTask:
    """One durable Ralph long task and everything needed to resume it."""

    id: str
    objective: str
    completion_promise: str = ""
    max_iterations: int = DEFAULT_MAX_ITERATIONS
    status: RalphStatus = STATUS_RUNNING
    max_tokens: int | None = None
    max_duration_seconds: float | None = None
    iteration: int = 0
    tokens_used: int = 0
    duration_seconds: float = 0.0
    consecutive_failures: int = 0
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD
    last_error: str = ""
    progress: str = ""
    last_handoff: dict[str, Any] = field(default_factory=dict)
    reports: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = ""
    stop_detail: str = ""
    resume_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        self.max_tokens = _optional_limit_int(self.max_tokens, "max_tokens")
        self.max_duration_seconds = _optional_limit_seconds(
            self.max_duration_seconds, "max_duration_seconds")
        if self.max_iterations < 1:
            raise ValueError("Ralph task max_iterations must be >= 1")
        if self.failure_threshold < 1:
            raise ValueError("Ralph task failure_threshold must be >= 1")
        if not isinstance(self.last_handoff, dict):
            raise ValueError("Ralph task last_handoff must be an object")

    @property
    def is_terminal(self) -> bool:
        """Whether the task has stopped for good."""
        return self.status in TERMINAL_STATUSES

    def budget_exhausted(self) -> str | None:
        """Name the first exhausted budget dimension, or ``None``.

        ``max_tokens`` / ``max_duration_seconds`` of ``None`` mean unlimited;
        ``max_iterations`` is always a positive integer.
        """
        if self.iteration >= self.max_iterations:
            return BUDGET_ITERATIONS
        if self.max_tokens is not None and self.tokens_used >= self.max_tokens:
            return BUDGET_TOKENS
        if (
            self.max_duration_seconds is not None
            and self.duration_seconds >= self.max_duration_seconds
        ):
            return BUDGET_DURATION
        return None

    def budget_remaining(self) -> dict[str, int | float | None]:
        """Remaining budget per dimension; ``None`` means unlimited."""
        tokens = None
        if self.max_tokens is not None:
            tokens = max(0, self.max_tokens - self.tokens_used)
        duration: float | None = None
        if self.max_duration_seconds is not None:
            duration = round(max(0.0, self.max_duration_seconds - self.duration_seconds), 6)
        return {
            "iterations": max(0, self.max_iterations - self.iteration),
            "tokens": tokens,
            "duration_seconds": duration,
        }

    def touch(self) -> None:
        """Refresh ``updated_at`` before a persist."""
        self.updated_at = utc_now_iso()

    def copy(self) -> RalphTask:
        """Return a detached deep copy (what callers and runners receive)."""
        return copy.deepcopy(self)

    def to_dict(self) -> dict[str, Any]:
        """The persisted shape.  Derived fields are not stored."""
        return {
            "version": STATE_VERSION,
            "id": self.id,
            "objective": self.objective,
            "completion_promise": self.completion_promise,
            "status": self.status,
            "max_iterations": self.max_iterations,
            "max_tokens": self.max_tokens,
            "max_duration_seconds": self.max_duration_seconds,
            "iteration": self.iteration,
            "tokens_used": self.tokens_used,
            "duration_seconds": self.duration_seconds,
            "consecutive_failures": self.consecutive_failures,
            "failure_threshold": self.failure_threshold,
            "last_error": self.last_error,
            "progress": self.progress,
            "last_handoff": copy.deepcopy(self.last_handoff),
            "reports": [dict(item) for item in self.reports],
            "stop_reason": self.stop_reason,
            "stop_detail": self.stop_detail,
            "resume_count": self.resume_count,
            "metadata": copy.deepcopy(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_view(self) -> dict[str, Any]:
        """The API/tool shape: persisted fields plus derived status helpers."""
        view = self.to_dict()
        view.pop("version", None)
        view["is_terminal"] = self.is_terminal
        view["budget_remaining"] = self.budget_remaining()
        return view

    @classmethod
    def from_dict(cls, data: Any) -> RalphTask:
        """Decode and validate one persisted task.

        Raises :class:`ValueError` for anything malformed; callers wrap that in
        :class:`RalphStoreError` with the file path so corruption is locatable.
        """
        if not isinstance(data, dict):
            raise ValueError("Ralph task state must be a JSON object")
        version = data.get("version", STATE_VERSION)
        if version != STATE_VERSION:
            raise ValueError(f"unsupported Ralph task state version {version!r}")
        status = _require_status(data.get("status"))
        reports_raw = data.get("reports", [])
        if not isinstance(reports_raw, list) or any(
            not isinstance(item, dict) for item in reports_raw
        ):
            raise ValueError("Ralph task reports must be a list of objects")
        metadata_raw = data.get("metadata", {})
        if not isinstance(metadata_raw, dict):
            raise ValueError("Ralph task metadata must be an object")
        handoff_raw = data.get("last_handoff", {})
        if not isinstance(handoff_raw, dict):
            raise ValueError("Ralph task last_handoff must be an object")
        budget = _optional_limit_int(data.get("max_tokens"), "max_tokens")
        duration_limit = _optional_limit_seconds(
            data.get("max_duration_seconds"), "max_duration_seconds")
        return cls(
            id=_require_text(data.get("id"), "id", max_chars=MAX_TASK_ID_CHARS),
            objective=_require_text(
                data.get("objective"), "objective", max_chars=MAX_OBJECTIVE_CHARS),
            completion_promise=_require_text(
                data.get("completion_promise", ""),
                "completion_promise",
                max_chars=MAX_PROMISE_CHARS,
                allow_empty=True,
            ),
            max_iterations=_require_metric_int(
                data.get("max_iterations"), "max_iterations", minimum=1),
            status=status,
            max_tokens=budget,
            max_duration_seconds=duration_limit,
            iteration=_require_metric_int(data.get("iteration", 0), "iteration"),
            tokens_used=_require_metric_int(data.get("tokens_used", 0), "tokens_used"),
            duration_seconds=_require_metric_float(
                data.get("duration_seconds", 0), "duration_seconds"),
            consecutive_failures=_require_metric_int(
                data.get("consecutive_failures", 0), "consecutive_failures"),
            failure_threshold=_require_metric_int(
                data.get("failure_threshold", DEFAULT_FAILURE_THRESHOLD),
                "failure_threshold",
                minimum=1,
            ),
            last_error=str(data.get("last_error", "")),
            progress=str(data.get("progress", "")),
            last_handoff=copy.deepcopy(handoff_raw),
            reports=[dict(item) for item in reports_raw],
            stop_reason=str(data.get("stop_reason", "")),
            stop_detail=str(data.get("stop_detail", "")),
            resume_count=_require_metric_int(data.get("resume_count", 0), "resume_count"),
            metadata=copy.deepcopy(metadata_raw),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )
