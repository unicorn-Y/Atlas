"""Durable turn/step lifecycle journal with typed terminal reasons.

The kernel already tracked a :class:`~atlas.engine.kernel.state.TurnLifecycle`
in memory, but the durable session log only carried ``turn/start`` and
``turn/end``: a replayed session could not tell how many model steps a turn
actually ran, nor which step ended in a retry versus a tool call. DSH writes
``turn/start`` → repeated ``step/start`` / ``step/end`` → ``turn/end`` with a
structured reason; this module gives the Atlas kernel the same ordered,
idempotent journal without moving the loop's lifecycle bookkeeping.

The journal never invents a terminal state: every reason is a
:class:`~atlas.engine.kernel.state.StepEndReason` /
:class:`~atlas.engine.kernel.state.TurnEndReason` member, invalid transitions
are refused before anything is appended, and ``turn/end`` can be recorded at
most once even when cancellation and failure race in the kernel's ``finally``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from atlas.engine.kernel.state import StepEndReason, TurnEndReason

AppendEvent = Callable[[str, dict[str, Any]], int | None]


class TurnJournal:
    """Ordered, idempotent writer for one durable user turn.

    ``append`` is the durable seam (``append_session_event`` in production). It
    may be ``None`` for an ephemeral run: the journal still validates ordering
    and reasons, it just records nothing.
    """

    def __init__(
        self,
        turn_id: str,
        *,
        append: AppendEvent | None,
        turn: int = 1,
    ) -> None:
        identity = str(turn_id or "").strip()
        if not identity:
            raise ValueError("turn_id must not be empty")
        if type(turn) is not int or turn < 1:
            raise ValueError("turn must be a positive integer")
        self.turn_id = identity
        self.turn = turn
        self._append = append
        self._started = False
        self._ended = False
        self._active_step: int | None = None
        self._step_count = 0
        self._step_reasons: dict[int, StepEndReason] = {}
        self._end_reason: TurnEndReason | None = None

    @property
    def started(self) -> bool:
        return self._started

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def active_step(self) -> int | None:
        return self._active_step

    @property
    def step_count(self) -> int:
        return self._step_count

    @property
    def step_reasons(self) -> dict[int, StepEndReason]:
        return dict(self._step_reasons)

    @property
    def end_reason(self) -> TurnEndReason | None:
        return self._end_reason

    def start_turn(self, metadata: Mapping[str, Any] | None = None) -> bool:
        """Record ``turn/start`` once; subsequent calls are a no-op."""
        if self._ended:
            raise ValueError("cannot start a turn that has already ended")
        if self._started:
            return False
        if self._active_step is not None:
            raise ValueError("cannot start a turn with an active step")
        payload: dict[str, Any] = {}
        if metadata:
            payload.update({str(key): value for key, value in metadata.items()})
        # Identity fields are owned by the journal, not by caller metadata.
        payload.update({"turn_id": self.turn_id, "turn": self.turn})
        self._write("turn/start", payload)
        self._started = True
        return True

    def begin_step(self, step: int) -> bool:
        """Record ``step/start`` for the next monotonic model step."""
        if not self._started:
            raise ValueError("cannot begin a step before the turn starts")
        if self._ended:
            raise ValueError("cannot begin a step after the turn ended")
        if type(step) is not int or step < 1:
            raise ValueError("step must be a positive integer")
        if self._active_step is not None:
            raise ValueError("cannot begin a model step before ending the active step")
        if step <= self._step_count:
            raise ValueError("step numbers must increase strictly")
        self._write("step/start", {"turn_id": self.turn_id, "turn": self.turn, "step": step})
        self._active_step = step
        self._step_count = step
        return True

    def end_step(self, step: int, reason: StepEndReason) -> bool:
        """Record ``step/end`` only for the step that is actually active."""
        if type(step) is not int:
            raise TypeError("step must be an integer")
        if not isinstance(reason, StepEndReason):
            raise TypeError("step end reason must be a StepEndReason")
        if self._active_step != step:
            return False
        payload = {
            "turn_id": self.turn_id, "turn": self.turn, "step": step,
            "reason": reason.value,
        }
        # Advance the in-memory lifecycle before the durable append: a journal
        # write failure must not leave the journal claiming an active step and
        # thereby block the one terminal ``turn/end`` record.
        self._step_reasons[step] = reason
        self._active_step = None
        self._write("step/end", payload)
        return True

    def end_turn(self, reason: TurnEndReason) -> bool:
        """Record the single ``turn/end``; a second call records nothing."""
        if not isinstance(reason, TurnEndReason):
            raise TypeError("turn end reason must be a TurnEndReason")
        if self._ended:
            return False
        if self._active_step is not None:
            raise ValueError("cannot end a turn while a model step is active")
        payload = {
            "turn_id": self.turn_id, "turn": self.turn, "reason": reason.value,
            "steps": self._step_count,
        }
        self._end_reason = reason
        self._ended = True
        self._write("turn/end", payload)
        return True

    def _write(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._append is not None:
            self._append(event_type, payload)


__all__ = ["AppendEvent", "TurnJournal"]