"""Bounded per-connection WebSocket fan-out and run admission control.

``RuntimeManager.send_run`` persists and fans an event out while holding
``run.event_lock``. A slow or half-dead client used to block that lock on
``await ws.send_json``, which stalled the run's persistence and every later
event for every other connection. This module moves the socket write onto a
per-connection consumer task with a bounded queue:

* ``enqueue`` is synchronous and never waits for the socket;
* preview traffic (token/tool deltas, phases) is coalesced or dropped under
  pressure, while lifecycle frames (terminal runs, approvals, questions,
  plans) are never dropped;
* a send that exceeds ``send_timeout`` closes and detaches the connection
  instead of leaking a task;
* ``ConcurrentRunLimiter`` bounds simultaneously admitted runs.

The WebSocket write is the only thing that becomes lossy for previews; the
durable event log in ``RunState.events`` is untouched.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import structlog

log = structlog.get_logger(__name__)

DEFAULT_MAX_QUEUE = 256
DEFAULT_SEND_TIMEOUT = 30.0

#: Frames that are re-derivable progress rather than state. They may be merged
#: or dropped when a connection's queue is full.
PREVIEW_EVENTS = frozenset({
    "message.delta",
    "reasoning.delta",
    "tool.output.delta",
    "run.phase",
    "run.compaction.progress",
    "run.usage",
    "run.todos",
    "subtask.progress",
    "tool.output",
    "computer.step",
    "browser.step",
    "media.ocr.progress",
    "mcp.startup.progress",
})

#: Preview frames whose text payload can be concatenated with an adjacent
#: frame of the same identity (run, event, attempt/tool call).
_MERGEABLE_EVENTS = frozenset({"message.delta", "reasoning.delta", "tool.output.delta"})

#: Frames that must reach the client even when the queue is full. Approval and
#: question frames unblock the run; terminal frames end it.
TERMINAL_EVENTS = frozenset({
    "run.completed",
    "run.failed",
    "run.cancelled",
    "approval.required",
    "input.required",
    "run.plan.proposed",
    "rules.trust_required",
    "mcp.oauth.required",
    "computer.foreground_required",
    "browser.handoff_required",
})

#: Delta text lives under one of these payload keys.
_DELTA_TEXT_KEYS = ("content", "text", "delta", "chunk")
#: Payload keys that identify the logical stream a delta belongs to.
_DELTA_IDENTITY_KEYS = ("attempt_id", "tool_call_id", "tool", "id", "call_id")


def _event_name(data: Mapping[str, Any]) -> str:
    event = data.get("event")
    if isinstance(event, str) and event:
        return event
    kind = data.get("type")
    return kind if isinstance(kind, str) else ""


def _payload(data: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = data.get("data")
    return payload if isinstance(payload, Mapping) else data


def _delta_field(payload: Mapping[str, Any]) -> str | None:
    for key in _DELTA_TEXT_KEYS:
        if isinstance(payload.get(key), str):
            return key
    return None


def _merge_identity(data: Mapping[str, Any], event: str) -> tuple[Any, str, str]:
    payload = _payload(data)
    identity = ""
    for key in _DELTA_IDENTITY_KEYS:
        value = payload.get(key)
        if value not in (None, ""):
            identity = str(value)
            break
    return (data.get("run_id"), event, identity)


@dataclass(slots=True)
class _Entry:
    """One queued frame plus the routing facts needed under pressure."""

    data: dict[str, Any]
    event: str
    identity: tuple[Any, str, str]
    droppable: bool
    mergeable: bool

    @classmethod
    def from_envelope(cls, data: dict[str, Any]) -> _Entry:
        event = _event_name(data)
        droppable = event in PREVIEW_EVENTS and event not in TERMINAL_EVENTS
        return cls(
            # Shallow copy: the caller also keeps this envelope in the durable
            # run log, so merging must never mutate it in place.
            data=dict(data),
            event=event,
            identity=_merge_identity(data, event),
            droppable=droppable,
            mergeable=droppable and event in _MERGEABLE_EVENTS,
        )


@dataclass
class _ConnectionState:
    conn_id: str
    ws: Any
    entries: deque[_Entry] = field(default_factory=deque)
    wakeup: asyncio.Queue[None] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[None] | None = None
    closed: bool = False
    resync_signalled: bool = False


class WSBackpressureHub:
    """Per-connection bounded send queues with a single consumer each."""

    def __init__(self, *, max_queue: int = DEFAULT_MAX_QUEUE,
                 send_timeout: float = DEFAULT_SEND_TIMEOUT) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be at least 1")
        if send_timeout <= 0:
            raise ValueError("send_timeout must be positive")
        self._max_queue = int(max_queue)
        self._send_timeout = float(send_timeout)
        self._connections: dict[str, _ConnectionState] = {}
        self._enqueued = 0
        self._sent = 0
        self._dropped = 0
        self._evicted = 0
        self._overflow_critical = 0
        self._resync_required = 0

    # -- public surface ---------------------------------------------------

    @property
    def active_connections(self) -> int:
        return len(self._connections)

    @property
    def max_queue(self) -> int:
        return self._max_queue

    def queue_depth(self, conn_id: str) -> int:
        state = self._connections.get(conn_id)
        return len(state.entries) if state is not None else 0

    def enqueue(self, conn_id: str, ws: Any, data: dict[str, Any]) -> bool:
        """Queue one frame for ``conn_id`` and return immediately.

        Returns ``False`` when the frame was dropped (preview traffic under
        pressure) or the connection is closing. Never awaits the socket and
        never blocks the caller on a slow client.
        """
        if not isinstance(data, dict):
            return False
        state = self._connections.get(conn_id)
        if state is None:
            state = _ConnectionState(conn_id=conn_id, ws=ws)
            self._connections[conn_id] = state
        elif state.ws is not ws:
            # A reconnect reuses the protocol connection id; the newest socket wins.
            state.ws = ws
        if state.closed:
            return False
        entry = _Entry.from_envelope(data)
        accepted = self._make_room(state, entry)
        if not accepted:
            return False
        self._enqueued += 1
        self._start_consumer(state)
        state.wakeup.put_nowait(None)
        return True

    def detach(self, conn_id: str) -> None:
        """Forget a connection and cancel its consumer task (never closes the ws)."""
        state = self._connections.pop(conn_id, None)
        if state is None:
            return
        state.closed = True
        state.entries.clear()
        with suppress(RuntimeError):
            state.wakeup.put_nowait(None)
        task = state.task
        if task is not None and not task.done():
            task.cancel()

    async def aclose(self) -> None:
        """Detach every connection and wait for consumer tasks to finish."""
        tasks: list[asyncio.Task[None]] = []
        for conn_id in list(self._connections):
            state = self._connections.get(conn_id)
            if state is not None and state.task is not None:
                tasks.append(state.task)
            self.detach(conn_id)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def stats(self) -> dict[str, int]:
        return {
            "connections": len(self._connections),
            "enqueued": self._enqueued,
            "sent": self._sent,
            "dropped": self._dropped,
            "evicted": self._evicted,
            "overflow_critical": self._overflow_critical,
            "resync_required": self._resync_required,
        }

    # -- queue policy ------------------------------------------------------

    def _make_room(self, state: _ConnectionState, entry: _Entry) -> bool:
        if len(state.entries) < self._max_queue:
            state.entries.append(entry)
            return True
        if entry.mergeable:
            for existing in reversed(state.entries):
                if existing.identity == entry.identity and self._merge(existing, entry):
                    return True
        if entry.droppable:
            # A missed preview can leave a client projection incomplete. Queue
            # an explicit control frame so it can request a fresh snapshot.
            self._dropped += 1
            self._signal_resync(state)
            return False
        # Critical frame: make room by discarding the oldest preview frame.
        for index, existing in enumerate(state.entries):
            if existing.droppable:
                del state.entries[index]
                state.entries.append(entry)
                self._evicted += 1
                self._signal_resync(state)
                return True
        # Nothing droppable is queued. Lifecycle frames are low-volume, so keep
        # the frame past the soft bound rather than lose an approval or terminal.
        state.entries.append(entry)
        self._overflow_critical += 1
        return True

    def _signal_resync(self, state: _ConnectionState) -> None:
        """Queue one out-of-band resync control frame after any frame loss."""
        if state.resync_signalled:
            return
        state.resync_signalled = True
        self._resync_required += 1
        if len(state.entries) >= self._max_queue:
            for index, existing in enumerate(state.entries):
                if existing.droppable:
                    del state.entries[index]
                    self._evicted += 1
                    break
        state.entries.append(_Entry.from_envelope({
            "type": "control",
            "control": "resync_required",
            "reason": "backpressure_overflow",
        }))

    @staticmethod
    def _merge(existing: _Entry, incoming: _Entry) -> bool:
        current = existing.data.get("data")
        fresh = incoming.data.get("data")
        if not isinstance(current, Mapping) or not isinstance(fresh, Mapping):
            return False
        field = _delta_field(fresh)
        if field is None:
            return False
        base = current.get(field)
        if not isinstance(base, str):
            return False
        merged = {**current, field: base + str(fresh[field])}
        # Replace the payload dict; never mutate the shared envelope.
        existing.data["data"] = merged
        return True

    # -- consumer ----------------------------------------------------------

    def _start_consumer(self, state: _ConnectionState) -> None:
        if state.task is not None and not state.task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop yet; a later enqueue from async context starts the consumer.
            return
        state.task = loop.create_task(self._consume(state), name=f"ws-send-{state.conn_id}")
        state.task.add_done_callback(lambda task: self._consumer_done(state, task))

    def _consumer_done(self, state: _ConnectionState, task: asyncio.Task[None]) -> None:
        if state.task is task:
            state.task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.warning("ws.send.consumer.crashed", conn_id=state.conn_id,
                        error=type(exc).__name__)

    async def _consume(self, state: _ConnectionState) -> None:
        try:
            while True:
                while state.entries:
                    if state.closed:
                        return
                    entry = state.entries.popleft()
                    try:
                        await asyncio.wait_for(
                            state.ws.send_json(entry.data), timeout=self._send_timeout,
                        )
                    except TimeoutError:
                        log.warning("ws.send.timeout", conn_id=state.conn_id,
                                    timeout_s=self._send_timeout)
                        await self._disconnect(state)
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - a broken socket is per-connection
                        log.info("ws.send.failed", conn_id=state.conn_id,
                                 error=type(exc).__name__)
                        await self._disconnect(state)
                        return
                    self._sent += 1
                if state.closed:
                    return
                await state.wakeup.get()
        except asyncio.CancelledError:
            raise
        finally:
            if state.task is asyncio.current_task():
                state.task = None

    async def _disconnect(self, state: _ConnectionState) -> None:
        state.closed = True
        if self._connections.get(state.conn_id) is state:
            self._connections.pop(state.conn_id, None)
        close = getattr(state.ws, "close", None)
        if callable(close):
            with suppress(Exception):
                result = close()
                if inspect.isawaitable(result):
                    await result


# ---------------------------------------------------------------------------
# Global hub
# ---------------------------------------------------------------------------

_HUB: WSBackpressureHub | None = None


def get_ws_backpressure() -> WSBackpressureHub:
    """Process-wide fan-out hub used by ``RuntimeManager.send``."""
    global _HUB
    if _HUB is None:
        _HUB = WSBackpressureHub()
    return _HUB


def reset_ws_backpressure() -> None:
    """Drop the process-wide hub (tests and lifespan resets only)."""
    global _HUB
    if _HUB is not None:
        for conn_id in list(_HUB._connections):
            _HUB.detach(conn_id)
    _HUB = None


# ---------------------------------------------------------------------------
# Concurrent run admission
# ---------------------------------------------------------------------------

TOO_MANY_RUNS_DETAIL = "Too many concurrent runs"
_MAX_CONCURRENT_ENV = "ATLAS_MAX_CONCURRENT_RUNS"
DEFAULT_MAX_CONCURRENT_RUNS = 10


def _resolve_max_concurrent_runs() -> int:
    """Positive integer from ``ATLAS_MAX_CONCURRENT_RUNS``; else the default."""
    raw = os.environ.get(_MAX_CONCURRENT_ENV)
    if raw is None:
        return DEFAULT_MAX_CONCURRENT_RUNS
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT_RUNS
    return value if value > 0 else DEFAULT_MAX_CONCURRENT_RUNS


class ConcurrentRunLimiter:
    """Bounds simultaneously admitted runs by id, with idempotent membership."""

    def __init__(self, max_concurrent: int | None = None) -> None:
        if max_concurrent is None:
            max_concurrent = _resolve_max_concurrent_runs()
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self._max = int(max_concurrent)
        self._active: set[str] = set()

    @property
    def max_concurrent(self) -> int:
        return self._max

    @property
    def active_count(self) -> int:
        return len(self._active)

    def active_run_ids(self) -> frozenset[str]:
        return frozenset(self._active)

    def try_acquire(self, run_id: str) -> bool:
        """Admit ``run_id``; acquiring the same id again is a no-op success."""
        if not run_id:
            return False
        if run_id in self._active:
            return True
        if len(self._active) >= self._max:
            return False
        self._active.add(run_id)
        return True

    def acquire_or_none(self, run_id: str) -> str | None:
        """Return ``run_id`` when admitted, ``None`` when the limiter is full."""
        return run_id if self.try_acquire(run_id) else None

    def release(self, run_id: str) -> None:
        self._active.discard(run_id)

    def too_many_runs_detail(self) -> str:
        return TOO_MANY_RUNS_DETAIL


_LIMITER: ConcurrentRunLimiter | None = None


def get_run_limiter() -> ConcurrentRunLimiter:
    """Process-wide limiter used by the run-start admission path."""
    global _LIMITER
    if _LIMITER is None:
        _LIMITER = ConcurrentRunLimiter()
    return _LIMITER


def reset_run_limiter() -> None:
    """Drop the process-wide limiter (tests and lifespan resets only)."""
    global _LIMITER
    _LIMITER = None
