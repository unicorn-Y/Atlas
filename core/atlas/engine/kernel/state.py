# Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/agent/turn-state.ts (Apache-2.0)
# Ported from openai/codex@6c0c6759d0617d7670826b61aca0a931bbb6db1f: codex-rs/core/src/session/turn.rs (Apache-2.0)
# SPDX-License-Identifier: Apache-2.0
"""Turn phases and run events for the Atlas kernel.

The phase graph follows ZCode's explicit turn machine. Codex's turn driver
informs the interruption and completion boundaries used by the kernel loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


class RunPhase(StrEnum):
    PREPARING = "preparing"
    AWAITING_MODEL_RESPONSE = "awaiting_model_response"
    STREAMING = "streaming"
    SCHEDULING_TOOLS = "scheduling_tools"
    TOOLS = "tools"
    WAITING_APPROVAL = "waiting_approval"
    AGGREGATING_RESULTS = "aggregating_results"
    COMPACTING = "compacting"
    DONE = "done"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class RunTerminalStatus(StrEnum):
    COMPLETED = "completed"
    USER_INTERRUPTED = "user_interrupted"
    ERROR = "error"
    BUDGET_EXCEEDED = "budget_exceeded"
    TIMEOUT = "timeout"


class TurnEndReason(StrEnum):
    """Typed terminal reason for a user-visible kernel turn."""

    COMPLETED = "completed"
    USER_INTERRUPTED = "user_interrupted"
    BUDGET_EXCEEDED = "budget_exceeded"
    TIMEOUT = "timeout"
    FAILED = "failed"

    @classmethod
    def from_terminal_status(cls, status: RunTerminalStatus) -> "TurnEndReason":
        if status is RunTerminalStatus.COMPLETED:
            return cls.COMPLETED
        if status is RunTerminalStatus.USER_INTERRUPTED:
            return cls.USER_INTERRUPTED
        if status is RunTerminalStatus.BUDGET_EXCEEDED:
            return cls.BUDGET_EXCEEDED
        if status is RunTerminalStatus.TIMEOUT:
            return cls.TIMEOUT
        return cls.FAILED


class StepEndReason(StrEnum):
    """Typed reason one model invocation stopped."""

    RESPONSE = "response"
    TOOL_CALLS = "tool_calls"
    RETRIED = "retried"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


@dataclass(slots=True)
class TurnLifecycle:
    """Track the ordered model-call steps within one user-message turn."""

    turn_id: str
    step_count: int = 0
    active_step: int | None = None
    step_reasons: dict[int, StepEndReason] = field(default_factory=dict)
    end_reason: TurnEndReason | None = None

    def begin_step(self) -> int:
        if self.end_reason is not None:
            raise ValueError("turn has ended")
        if self.active_step is not None:
            raise ValueError("cannot begin a model step before ending the active step")
        self.step_count += 1
        self.active_step = self.step_count
        return self.active_step

    def end_step(self, step: int, reason: StepEndReason) -> bool:
        if self.active_step != step:
            return False
        if not isinstance(reason, StepEndReason):
            raise TypeError("step end reason must be a StepEndReason")
        self.active_step = None
        self.step_reasons[step] = reason
        return True

    def end_turn(self, reason: TurnEndReason) -> bool:
        if self.end_reason is not None:
            return False
        if self.active_step is not None:
            raise ValueError("cannot end a turn while a model step is active")
        if not isinstance(reason, TurnEndReason):
            raise TypeError("turn end reason must be a TurnEndReason")
        self.end_reason = reason
        return True


@dataclass(slots=True)
class TurnConclusion:
    """Explicit final response requested by a tool in the current turn."""

    requested: bool = False
    response: str = ""

    def conclude(self, response: Any) -> None:
        self.response = str(response or "")
        self.requested = True


_TRANSITIONS: dict[RunPhase, frozenset[RunPhase]] = {
    RunPhase.PREPARING: frozenset({
        RunPhase.AWAITING_MODEL_RESPONSE, RunPhase.STREAMING, RunPhase.TOOLS, RunPhase.WAITING_APPROVAL,
        RunPhase.COMPACTING, RunPhase.DONE, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.AWAITING_MODEL_RESPONSE: frozenset({
        RunPhase.STREAMING, RunPhase.COMPACTING, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.STREAMING: frozenset({
        RunPhase.AWAITING_MODEL_RESPONSE, RunPhase.SCHEDULING_TOOLS,
        RunPhase.TOOLS, RunPhase.WAITING_APPROVAL, RunPhase.COMPACTING,
        RunPhase.DONE, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.SCHEDULING_TOOLS: frozenset({
        RunPhase.TOOLS, RunPhase.WAITING_APPROVAL, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.TOOLS: frozenset({
        RunPhase.WAITING_APPROVAL, RunPhase.AGGREGATING_RESULTS,
        RunPhase.STREAMING, RunPhase.COMPACTING,
        RunPhase.DONE, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.WAITING_APPROVAL: frozenset({
        RunPhase.TOOLS, RunPhase.AGGREGATING_RESULTS, RunPhase.STREAMING,
        RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.AGGREGATING_RESULTS: frozenset({
        RunPhase.AWAITING_MODEL_RESPONSE, RunPhase.STREAMING, RunPhase.COMPACTING,
        RunPhase.DONE, RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.COMPACTING: frozenset({
        RunPhase.AWAITING_MODEL_RESPONSE, RunPhase.STREAMING,
        RunPhase.FAILED, RunPhase.INTERRUPTED,
    }),
    RunPhase.DONE: frozenset(),
    RunPhase.FAILED: frozenset(),
    RunPhase.INTERRUPTED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class RunTermination:
    """Structured reason a run stopped, carried by the result/error events.

    ``status`` is the canonical terminal status; ``code`` is a stable machine
    code so a consumer can distinguish, for example, a model timeout from a
    tool timeout without parsing prose. ``category`` mirrors the
    ``ModelCallError`` category when one caused the stop.
    """

    status: RunTerminalStatus
    code: str
    reason: str
    category: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "code": self.code,
            "reason": self.reason,
            "category": self.category,
        }


@dataclass(slots=True)
class RunState:
    run_id: str
    session_id: str
    phase: RunPhase = RunPhase.PREPARING
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    response_text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    streamed_text: str = ""
    streamed_reasoning: str = ""
    streamed_refusal: str = ""
    streamed_tool_calls: dict[tuple[int, int], dict[str, str]] = field(default_factory=dict)
    usage_rows: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    terminal_status: RunTerminalStatus | None = None
    termination: RunTermination | None = None

    def transition(self, phase: RunPhase) -> None:
        if phase not in _TRANSITIONS[self.phase]:
            raise ValueError(f"invalid kernel phase transition: {self.phase} -> {phase}")
        self.phase = phase


@dataclass(frozen=True, slots=True)
class KernelEvent:
    """An event that can be translated to the existing run_turn dict shape."""

    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_run_event(self) -> dict[str, Any]:
        return {"type": self.type, **self.data}


@dataclass(frozen=True, slots=True)
class ToolReceipt:
    """Terminal record for one tool call.

    ``state`` keeps its historical per-call meaning (``completed`` / ``failed`` /
    ``cancelled``) so existing consumers keep working. Everything after
    ``output_ref`` is additive: structured failure detail, cost accounting, and
    the batch-level outcome, which is where a partial batch is reported.
    """

    id: str
    name: str
    state: str
    duration_ms: int
    output_ref: str | None = None
    #: Structured failure classification (``timeout``, ``nonzero_exit``, ...).
    error_code: str | None = None
    #: True when a plain retry can plausibly succeed.
    retryable: bool = False
    #: Attempts made beyond the first one; the scheduler does not retry itself.
    retry_count: int = 0
    #: Model token usage attributed to this call, when the host provides it.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    #: Batch outcome: ``completed`` / ``partial`` / ``failed`` / ``cancelled``.
    batch_state: str = "completed"
    #: Call ids in the same batch that failed, and specifically timed out.
    failed_calls: tuple[str, ...] = ()
    timed_out_calls: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "duration_ms": self.duration_ms,
            "output_ref": self.output_ref,
            "error_code": self.error_code,
            "retryable": self.retryable,
            "retry_count": self.retry_count,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "batch_state": self.batch_state,
            "failed_calls": list(self.failed_calls),
            "timed_out_calls": list(self.timed_out_calls),
        }
