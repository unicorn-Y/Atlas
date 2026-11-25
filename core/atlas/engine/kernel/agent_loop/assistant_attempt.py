"""Transient assistant stream frames settled only after durable session append.

The frame sink is process-local UI transport. The append callback is the
source-of-truth commit boundary; a terminal frame never claims success before
that callback returns its committed session sequence.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

SettlementEventType = Literal["assistant/message", "assistant/attempt"]
FrameSink = Callable[[dict[str, Any]], None]
RevisionSource = Callable[[], int]


class AssistantAttemptFrames:
    """Fold one model attempt into transient start/chunk/end frames."""

    def __init__(
        self,
        attempt_id: str,
        *,
        turn: int,
        step: int,
        next_revision: RevisionSource,
        emit: FrameSink,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        identity = str(attempt_id or "").strip()
        if not identity:
            raise ValueError("attempt_id must not be empty")
        if type(turn) is not int or turn < 1 or type(step) is not int or step < 1:
            raise ValueError("turn and step must be positive integers")
        self.attempt_id = identity
        self.turn = turn
        self.step = step
        self._next_revision = next_revision
        self._emit = emit
        self._now_ms = now_ms or (lambda: time.time_ns() // 1_000_000)
        self._last_revision = 0
        self._index = 0
        self._started = False
        self._ended = False
        self._stream: list[dict[str, Any]] = []

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def stream(self) -> list[dict[str, Any]]:
        """Return a detached copy suitable for a durable `assistant/attempt` event."""
        return copy.deepcopy(self._stream)

    def start(self) -> None:
        if self._started or self._ended:
            raise RuntimeError("assistant attempt has already started or ended")
        self._started = True
        self._emit({
            "type": "start",
            "attempt_id": self.attempt_id,
            "revision": self._revision(),
            "turn": self.turn,
            "step": self.step,
        })

    def push(self, chunk: Mapping[str, Any]) -> None:
        self._require_open()
        if not isinstance(chunk, Mapping):
            raise TypeError("assistant stream chunk must be a mapping")
        snapshot = copy.deepcopy(dict(chunk))
        timestamp = self._now_ms()
        if type(timestamp) is not int or timestamp < 0:
            raise ValueError("assistant chunk timestamp must be a non-negative integer")
        self._stream.append({"time": timestamp, "chunk": snapshot})
        self._emit({
            "type": "chunk",
            "attempt_id": self.attempt_id,
            "revision": self._revision(),
            "index": self._index,
            "time": timestamp,
            "chunk": copy.deepcopy(snapshot),
        })
        self._index += 1

    def settle(self, event_type: SettlementEventType, append: Callable[[], int]) -> int:
        """Append durable state first, then publish its committed sequence."""
        self._require_open()
        if event_type not in {"assistant/message", "assistant/attempt"}:
            raise ValueError("unsupported assistant settlement event")
        try:
            sequence = append()
            if type(sequence) is not int or sequence < 1:
                raise ValueError("durable assistant append must return a positive session sequence")
        except BaseException:
            self.abandon()
            raise
        self._ended = True
        self._emit({
            "type": "end",
            "attempt_id": self.attempt_id,
            "revision": self._revision(),
            "index": self._index,
            "outcome": {"kind": "committed", "event_type": event_type, "seq": sequence},
        })
        return sequence

    def abandon(self) -> bool:
        """Publish a single abandonment frame when no durable settlement committed."""
        if self._ended:
            return False
        self._ended = True
        self._emit({
            "type": "end",
            "attempt_id": self.attempt_id,
            "revision": self._revision(),
            "index": self._index,
            "outcome": {"kind": "abandoned"},
        })
        return True

    def _require_open(self) -> None:
        if not self._started:
            raise RuntimeError("assistant attempt has not started")
        if self._ended:
            raise RuntimeError("assistant attempt has ended")

    def _revision(self) -> int:
        revision = self._next_revision()
        if type(revision) is not int or revision <= self._last_revision:
            raise ValueError("assistant frame revisions must increase")
        self._last_revision = revision
        return revision
