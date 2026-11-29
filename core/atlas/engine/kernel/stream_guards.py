"""Small streaming safety primitives: repetition, empty completion, think scrubbing and writer fence.

This module also owns the pure stream-journal contracts used by the model step:

* :class:`ModelStreamEventQueue` - the ordered write queue between provider SSE
  deltas and the durable session journal.  It has a hard high-water mark: when
  the producer outruns persistence it awaits the write side instead of growing
  memory without bound.  Sequence numbers are stamped at admission so a
  recovered snapshot can resume from ``last_written_seq`` without gaps.
* :class:`StreamRecoveryController` - the recovery anchor / tail-discard event
  contract (``StreamRecoveryStarted``, ``RecoveryAnchorSelected``,
  ``TailDiscarded``, ``RetryStarted``).  Partial reasoning/text/tool output from
  a failed transport attempt is discarded, never folded into the assistant
  history; recovery resumes from the latest committed tool result or the
  previous message.
* :func:`ordered_assistant_history_blocks` - preserves the streamed order of
  reasoning, text and tool calls instead of rebuilding a fixed
  reasoning/text/tools order.
"""

from __future__ import annotations
import asyncio
import inspect
import re
import threading
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal
from atlas.engine.kernel.awake_clock import awake_seconds, wait_first_awake

#: ZCode's model streaming event queue uses a 128-event high-water mark.
DEFAULT_STREAM_EVENT_HIGH_WATER = 128
#: Flush a bounded batch so a long stream does not require one fsync per token.
DEFAULT_STREAM_EVENT_BATCH = 32
#: ZCode caps stream recovery retries per turn at ten.
MAX_STREAM_RECOVERY_RETRIES = 10


class RepetitionGuard:
    def __init__(self, max_repeats: int = 8):
        self.max_repeats = max(2, max_repeats)
        self._last = ""
        self._count = 0
        self._recent = ""

    def observe(self, text: str) -> bool:
        key = text.strip()
        if not key:
            return False
        self._count = self._count + 1 if key == self._last else 1
        self._last = key
        if self._count >= (min(self.max_repeats, 2) if len(key) >= 32 else self.max_repeats):
            return True
        self._recent = (self._recent + text)[-2048:]
        # Detect a repeating phrase across provider chunk boundaries.
        for size in (32, 64, 128, 256):
            if len(self._recent) >= size * 4 and self._recent.endswith(self._recent[-size:] * 4):
                return True
        return False


class StreamLifetime:
    def __init__(self, seconds: float):
        self.seconds = max(0.0, float(seconds))
        self.started = awake_seconds()

    def remaining(self) -> float:
        if not self.seconds:
            return float("inf")
        return max(0.0, self.seconds - (awake_seconds() - self.started))

    def exceeded(self) -> bool:
        return self.remaining() <= 0

    async def wait(self, awaitable):
        if not self.seconds:
            return await awaitable
        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await wait_first_awake(awaitables=[task], timeout=self.remaining())
            if task in done:
                return task.result()
            raise TimeoutError(f"stream exceeded {self.seconds:g}s awake lifetime")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def empty_output_attempts_gate(text: str | None, attempts: int, max_attempts: int = 2) -> bool:
    return not (text or "").strip() and attempts < max_attempts


def empty_response_needs_recovery(text: str | None) -> bool:
    return not (text or "").strip()


class ThinkScrubber:
    """Discard reasoning tags and enclosed content across arbitrary chunk boundaries."""

    _tags = ("think", "thinking", "reasoning", "thought", "mm:think")
    _tag = re.compile(r"</?(?:think(?:ing)?|reasoning|thought|mm:think)\s*>", re.IGNORECASE)
    _prefixes = tuple(f"{prefix}{name}" for name in _tags for prefix in ("<", "</"))

    def __init__(self):
        self._pending = ""
        self._depth = 0

    def feed(self, chunk: str) -> str:
        data = self._pending + chunk
        self._pending = ""
        visible: list[str] = []
        cursor = 0
        for tag in self._tag.finditer(data):
            if not self._depth:
                visible.append(data[cursor : tag.start()])
            if tag.group().startswith("</"):
                self._depth = max(0, self._depth - 1)
            else:
                self._depth += 1
            cursor = tag.end()
        tail = data[cursor:]
        tag_at = tail.rfind("<")
        if tag_at >= 0:
            candidate = tail[tag_at:].lower().rstrip()
            if (
                any(prefix.startswith(candidate) for prefix in self._prefixes)
                and len(tail) - tag_at <= 64
            ):
                self._pending = tail[tag_at:]
                tail = tail[:tag_at]
        if not self._depth:
            visible.append(tail)
        return "".join(visible)

    def flush(self) -> str:
        tail = "" if self._depth else self._pending
        self._depth = 0
        self._pending = ""
        return tail


class SingleWriter:
    def __init__(self):
        self._lock = threading.Lock()
        self._owner = None

    def acquire(self, owner: object) -> bool:
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = owner
            return True

    def release(self, owner: object) -> bool:
        with self._lock:
            if self._owner is not owner:
                return False
            self._owner = None
            return True

    @contextmanager
    def claim(self, owner: object):
        if not self.acquire(owner):
            raise RuntimeError("The model stream already has a writer")
        try:
            yield
        finally:
            self.release(owner)


async def wait_task_or_cancel(
    task: asyncio.Task, cancel_event: asyncio.Event | None, timeout: float | None = None
) -> bool:
    """Return True when task completed; cancel task on user/event cancellation or timeout."""
    if task.done():
        return True
    waiters = {task}
    cancel_task = None
    if cancel_event is not None:
        if cancel_event.is_set():
            task.cancel()
            return False
        cancel_task = asyncio.create_task(cancel_event.wait())
        waiters.add(cancel_task)
    try:
        done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return True
        task.cancel()
        return False
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Model stream event write queue (provider SSE -> durable session journal)
# ---------------------------------------------------------------------------


class StreamEventQueueError(RuntimeError):
    """Base class for stream-journal queue failures."""


class StreamEventQueueClosed(StreamEventQueueError):
    """The queue was closed before the caller tried to append another event."""


class StreamEventQueueWriteError(StreamEventQueueError):
    """The persistence sink failed; the first unwritten event is still pending."""


@dataclass(frozen=True, slots=True)
class StreamEventQueueStats:
    name: str
    pending: int
    high_water: int
    enqueued: int
    written: int
    high_water_waits: int
    max_pending: int
    last_enqueued_seq: int
    last_written_seq: int
    failed: bool


class ModelStreamEventQueue:
    """Ordered, bounded handoff from the provider stream to the durable writer.

    Events are admitted in call order and stamped with a monotonically
    increasing ``seq`` (starting at 1).  The queue drains in FIFO order through
    one sink at a time.  When ``pending`` reaches ``high_water`` the producer's
    :meth:`put` awaits the drain, which is the backpressure signal: memory stays
    bounded by ``high_water`` events even if the journal is slower than the
    provider.  Terminal attempt events drain eagerly so a committed reply is
    durable before the model call returns.

    The sink may be sync or async.  A sync sink blocks the calling task; the
    kernel supplies an async sink that offloads SQLite writes with
    ``asyncio.to_thread``.  Sink failures raise :class:`StreamEventQueueWriteError`
    and leave the first failed event pending so nothing after it can overtake.
    """

    _TERMINAL_EVENTS = frozenset({"attempt_committed", "attempt_discarded"})

    def __init__(
        self,
        sink: Callable[[dict[str, Any]], Awaitable[None] | None],
        *,
        high_water: int = DEFAULT_STREAM_EVENT_HIGH_WATER,
        auto_drain_batch: int = DEFAULT_STREAM_EVENT_BATCH,
        name: str = "model-stream",
    ) -> None:
        if not callable(sink):
            raise TypeError("stream event sink must be callable")
        if type(high_water) is not int or high_water < 1:
            raise ValueError("high_water must be a positive integer")
        if type(auto_drain_batch) is not int or not 1 <= auto_drain_batch <= high_water:
            raise ValueError("auto_drain_batch must be between 1 and high_water")
        self._sink = sink
        self._high_water = high_water
        self._auto_drain_batch = auto_drain_batch
        self._name = str(name)
        self._pending: deque[dict[str, Any]] = deque()
        self._enqueued = 0
        self._written = 0
        self._high_water_waits = 0
        self._max_pending = 0
        self._last_enqueued_seq = 0
        self._last_written_seq = 0
        self._failed = False
        self._closed = False

    @property
    def pending(self) -> int:
        return len(self._pending)

    @property
    def last_written_seq(self) -> int:
        return self._last_written_seq

    @property
    def last_enqueued_seq(self) -> int:
        return self._last_enqueued_seq

    def stats(self) -> StreamEventQueueStats:
        return StreamEventQueueStats(
            name=self._name,
            pending=len(self._pending),
            high_water=self._high_water,
            enqueued=self._enqueued,
            written=self._written,
            high_water_waits=self._high_water_waits,
            max_pending=self._max_pending,
            last_enqueued_seq=self._last_enqueued_seq,
            last_written_seq=self._last_written_seq,
            failed=self._failed,
        )

    async def put(self, event: Mapping[str, Any]) -> int:
        """Admit one event in order and return its stamped sequence number."""
        if self._closed:
            raise StreamEventQueueClosed("model stream event queue is closed")
        if not isinstance(event, Mapping):
            raise TypeError("stream event must be a mapping")
        self._last_enqueued_seq += 1
        seq = self._last_enqueued_seq
        payload = dict(event)
        payload["seq"] = seq
        self._pending.append(payload)
        self._enqueued += 1
        self._max_pending = max(self._max_pending, len(self._pending))
        kind = str(payload.get("type") or "")
        if len(self._pending) >= self._high_water:
            self._high_water_waits += 1
            await self._drain(limit=None)
        elif kind in self._TERMINAL_EVENTS:
            await self._drain(limit=None)
        elif len(self._pending) >= self._auto_drain_batch:
            await self._drain(limit=self._auto_drain_batch)
        return seq

    async def flush(self) -> int:
        """Drain every pending event; returns the number written by this call."""
        return await self._drain(limit=None)

    async def aclose(self, *, flush: bool = True) -> None:
        """Stop admitting events and (by default) drain what is already queued."""
        if self._closed:
            return
        self._closed = True
        if flush:
            await self._drain(limit=None)

    async def _drain(self, *, limit: int | None) -> int:
        written = 0
        while self._pending and (limit is None or written < limit):
            event = self._pending[0]
            try:
                result = self._sink(dict(event))
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - re-raised with queue context
                self._failed = True
                raise StreamEventQueueWriteError(
                    f"model stream journal write failed at seq {event.get('seq')}: {exc}"
                ) from exc
            self._pending.popleft()
            self._written += 1
            self._last_written_seq = int(event.get("seq") or self._last_written_seq)
            written += 1
        return written


# ---------------------------------------------------------------------------
# Stream recovery anchor / tail-discard contract
# ---------------------------------------------------------------------------

RecoveryAnchorKind = Literal["tool-result", "previous-message"]


@dataclass(frozen=True, slots=True)
class RecoveryAnchor:
    """The durable point a resumed model stream may safely continue from."""

    kind: RecoveryAnchorKind
    reference: str
    seq: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "reference": self.reference, "seq": self.seq}


@dataclass(frozen=True, slots=True)
class StreamRecoveryPlan:
    """One recovery decision plus the ordered events a host should journal."""

    attempt: int
    anchor: RecoveryAnchor
    events: tuple[dict[str, Any], ...]
    discarded_text: str = ""
    discarded_reasoning: str = ""
    discarded_tool_call_ids: tuple[str, ...] = ()

    @property
    def discard_text_chars(self) -> int:
        return len(self.discarded_text)

    @property
    def discard_reasoning_chars(self) -> int:
        return len(self.discarded_reasoning)


def _message_identity(message: Mapping[str, Any], index: int) -> str:
    for key in ("message_id", "id", "_row_id", "message_uid"):
        value = message.get(key)
        if value not in (None, ""):
            return str(value)
    role = str(message.get("role") or "message")
    return f"{role}:{index}"


def select_recovery_anchor(
    messages: Sequence[Mapping[str, Any]],
) -> RecoveryAnchor | None:
    """Pick the latest committed tool result, else the previous message.

    Only a *committed* tool result is a safe resume point: an assistant tool
    call without its result must never be replayed as history.  ``messages`` is
    the canonical model history in chronological order.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, Mapping) or str(message.get("role") or "") != "tool":
            continue
        raw_seq = message.get("seq", message.get("_row_id", 0))
        try:
            seq = int(raw_seq) if str(raw_seq).isdigit() else 0
        except (TypeError, ValueError):
            seq = 0
        reference = str(
            message.get("tool_call_id") or message.get("call_id")
            or _message_identity(message, index)
        )
        return RecoveryAnchor("tool-result", reference, seq)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "")
        if role not in {"assistant", "user"}:
            continue
        raw_seq = message.get("seq", message.get("_row_id", 0))
        try:
            seq = int(raw_seq) if str(raw_seq).isdigit() else 0
        except (TypeError, ValueError):
            seq = 0
        return RecoveryAnchor("previous-message", _message_identity(message, index), seq)
    return None


class StreamRecoveryController:
    """Emit ZCode's stream recovery event contract and bound the retry count.

    The controller is pure apart from its retry counter.  A host calls
    :meth:`recover` when a streamed attempt fails after partial output; the
    returned :class:`StreamRecoveryPlan` carries the four events in contract
    order and the exact tail buffers the caller must discard.  The caller is
    responsible for actually retrying from the anchor; nothing here mutates
    conversation history.
    """

    def __init__(self, *, max_retries: int = MAX_STREAM_RECOVERY_RETRIES) -> None:
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        self.max_retries = max_retries
        self._used = 0

    @property
    def used(self) -> int:
        return self._used

    @property
    def remaining(self) -> int:
        return max(0, self.max_retries - self._used)

    def reset(self) -> None:
        self._used = 0

    def recover(
        self,
        *,
        attempt: int,
        reason: str,
        error: str = "",
        messages: Sequence[Mapping[str, Any]] = (),
        partial_text: str = "",
        partial_reasoning: str = "",
        partial_tool_call_ids: Sequence[str] = (),
    ) -> StreamRecoveryPlan | None:
        """Return the next recovery plan, or ``None`` when retries are exhausted."""
        if self._used >= self.max_retries:
            return None
        anchor = select_recovery_anchor(messages)
        if anchor is None:
            return None
        self._used += 1
        event_attempt = int(attempt or 1)
        common = {
            "attempt": event_attempt,
            "recoveryAttempt": self._used,
            "maxRetries": self.max_retries,
            "reason": str(reason or "stream_error"),
        }
        tool_ids = tuple(str(item) for item in partial_tool_call_ids if str(item))
        events = (
            {
                "type": "StreamRecoveryStarted",
                **common,
                "error": str(error or ""),
                "remainingRetries": self.remaining,
            },
            {
                "type": "RecoveryAnchorSelected",
                **common,
                "anchor": anchor.as_dict(),
            },
            {
                "type": "TailDiscarded",
                **common,
                "textChars": len(partial_text),
                "reasoningChars": len(partial_reasoning),
                "toolCallIds": list(tool_ids),
                "policy": "partial_output_never_enters_assistant_history",
            },
            {
                "type": "RetryStarted",
                **common,
                "nextAttempt": event_attempt + 1,
            },
        )
        return StreamRecoveryPlan(
            attempt=event_attempt,
            anchor=anchor,
            events=events,
            discarded_text=partial_text,
            discarded_reasoning=partial_reasoning,
            discarded_tool_call_ids=tool_ids,
        )

    def exhausted_event(
        self, *, attempt: int, reason: str = "stream_error", error: str = "",
    ) -> dict[str, Any]:
        return {
            "type": "StreamRecoveryExhausted",
            "attempt": int(attempt or 1),
            "recoveryAttempts": self._used,
            "maxRetries": self.max_retries,
            "reason": str(reason or "stream_error"),
            "error": str(error or ""),
        }


def ordered_assistant_history_blocks(
    segments: Sequence[Mapping[str, Any]] | None = None,
    *,
    reasoning: str = "",
    text: str = "",
    tool_calls: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Build assistant history blocks in the order the stream produced them.

    ``segments`` is the exact stream order (each item ``{"type": "reasoning" |
    "text" | "tool_call", ...}``).  Adjacent text/reasoning segments merge, so
    provider chunking does not create one history block per token.  When
    ``segments`` is omitted the conventional (non-interleaved) reasoning -> text
    -> tool-call order is produced from the three shortcut arguments.
    """
    if segments is None:
        segments = []
        if reasoning:
            segments.append({"type": "reasoning", "text": reasoning})
        if text:
            segments.append({"type": "text", "text": text})
        for call in tool_calls:
            segments.append({"type": "tool_call", "tool_call": call})

    blocks: list[dict[str, Any]] = []
    for item in segments:
        if not isinstance(item, Mapping):
            raise TypeError("assistant history segment must be a mapping")
        kind = str(item.get("type") or "")
        if kind in {"reasoning", "text"}:
            value = str(item.get("text", item.get("content", "")) or "")
            if not value:
                continue
            if blocks and blocks[-1]["type"] == kind:
                blocks[-1]["text"] += value
            else:
                blocks.append({"type": kind, "text": value})
        elif kind == "tool_call":
            call = item.get("tool_call", item.get("call", item))
            if not isinstance(call, Mapping):
                raise TypeError("tool_call history block requires a mapping")
            blocks.append({"type": "tool_call", "tool_call": dict(call)})
        else:
            raise ValueError(f"unsupported assistant history segment type: {kind!r}")
    return blocks
