"""Per-provider model-request admission tickets and queue accounting.

ZCode's adapter acquires an admission ticket before *every* provider attempt
(including retries), reports ``model_request_queued`` / ``model_request_admitted``
status, and releases only when that attempt ends. Atlas bounded concurrency with
a process-wide ``BoundedSemaphore`` inside the router: the limit worked, but a
caller could neither report a queue wait nor tie a retry to the ticket that paid
for it.

This module is the queue above the transport:

* :class:`RequestAdmission` keeps one bounded FIFO per ``provider:host`` key.
* :meth:`RequestAdmission.acquire` returns a :class:`AdmissionTicket` only after
  the slot is granted; the ticket records the observed queue position and wait.
* :meth:`RequestAdmission.release` is idempotent.
* Retry cooldown is a per-key monotonic deadline, so a retry that follows a
  rate-limit/overload wait can report the remaining cooldown instead of sleeping
  a second time.

The limiter state is per event loop. A cached ``asyncio.Semaphore`` cannot be
shared across loops (tests and the CLI create fresh loops), so the loop is part
of the key and an abandoned loop's queue cannot block a new one.
"""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit

__all__ = [
    "AdmissionStats",
    "AdmissionTicket",
    "RequestAdmission",
    "admission_key",
    "get_request_admission",
]

_DEFAULT_LIMIT = 8


def admission_key(provider: Any, base_url: Any = "") -> str:
    """Stable queue identity: provider name plus endpoint host."""
    host = (urlsplit(str(base_url or "")).hostname or "").lower()
    name = str(provider or "default").strip().lower() or "default"
    return f"{name}:{host}"


@dataclass(frozen=True, slots=True)
class AdmissionTicket:
    """One granted provider slot."""

    key: str
    ticket_id: str
    position: int
    waited_ms: int
    acquired_at: float
    limit: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "ticketId": self.ticket_id,
            "position": self.position,
            "waitedMs": self.waited_ms,
            "limit": self.limit,
        }


@dataclass(frozen=True, slots=True)
class AdmissionStats:
    key: str
    limit: int
    active: int
    queued: int
    admitted: int
    released: int
    high_water_waits: int
    max_queue: int
    max_wait_ms: int
    retry_cooldown_remaining_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "limit": self.limit,
            "active": self.active,
            "queued": self.queued,
            "admitted": self.admitted,
            "released": self.released,
            "highWaterWaits": self.high_water_waits,
            "maxQueue": self.max_queue,
            "maxWaitMs": self.max_wait_ms,
            "retryCooldownRemainingMs": self.retry_cooldown_remaining_ms,
        }


@dataclass
class _Waiter:
    future: asyncio.Future
    position: int
    enqueued_at: float


@dataclass
class _Gate:
    limit: int
    active: int = 0
    waiters: deque[_Waiter] = field(default_factory=deque)
    released_tickets: set[str] = field(default_factory=set)
    admitted: int = 0
    released: int = 0
    high_water_waits: int = 0
    max_queue: int = 0
    max_wait_ms: int = 0


class RequestAdmission:
    """Bounded asynchronous admission queue keyed by provider endpoint."""

    def __init__(
        self,
        limits: Mapping[str, int] | None = None,
        *,
        default_limit: int = _DEFAULT_LIMIT,
    ) -> None:
        if type(default_limit) is not int or default_limit < 1:
            raise ValueError("default_limit must be a positive integer")
        self._limits = {
            str(key).lower(): max(1, int(value))
            for key, value in (limits or {}).items()
        }
        self._default_limit = default_limit
        #: loop -> key -> gate. Weak loops let a closed loop's gates be collected.
        self._gates: "weakref.WeakKeyDictionary[Any, dict[str, _Gate]]" = (
            weakref.WeakKeyDictionary()
        )
        self._lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}
        self._ticket_counter = itertools.count(1)

    def limit_for(self, key: str, configured: Any = None) -> int:
        try:
            limit = int(configured) if configured is not None else self._limits.get(
                str(key).lower(), self._default_limit
            )
        except (TypeError, ValueError):
            limit = self._default_limit
        return max(1, min(256, limit))

    def _gate(self, loop: asyncio.AbstractEventLoop, key: str, limit: int) -> _Gate:
        with self._lock:
            gates = self._gates.get(loop)
            if gates is None:
                gates = {}
                self._gates[loop] = gates
            gate = gates.get(key)
            if gate is None or gate.limit != limit:
                # A changed configured limit starts a fresh gate; any waiter on
                # the old one was already resolved/cancelled by its caller.
                gate = _Gate(limit=limit)
                gates[key] = gate
            return gate

    async def acquire(
        self,
        key: str,
        *,
        limit: int | None = None,
        on_queued: Callable[[dict[str, Any]], Any] | None = None,
        on_admitted: Callable[[dict[str, Any]], Any] | None = None,
        timeout: float | None = None,
    ) -> AdmissionTicket:
        """Acquire one slot, waiting in FIFO order when the gate is full."""
        normalized = str(key or "default").lower()
        effective_limit = self.limit_for(normalized, limit)
        loop = asyncio.get_running_loop()
        gate = self._gate(loop, normalized, effective_limit)
        position = len(gate.waiters) + (1 if gate.active >= gate.limit else 0)
        if gate.active < gate.limit and not gate.waiters:
            gate.active += 1
            gate.admitted += 1
            ticket = AdmissionTicket(
                key=normalized,
                ticket_id=f"{normalized}:{next(self._ticket_counter)}",
                position=0,
                waited_ms=0,
                acquired_at=time.monotonic(),
                limit=effective_limit,
            )
            await _call(on_admitted, ticket.as_dict())
            return ticket

        waiter = _Waiter(
            future=loop.create_future(),
            position=len(gate.waiters) + 1,
            enqueued_at=time.monotonic(),
        )
        gate.waiters.append(waiter)
        gate.high_water_waits += 1
        gate.max_queue = max(gate.max_queue, len(gate.waiters))
        await _call(on_queued, {
            "key": normalized, "position": waiter.position, "limit": effective_limit,
        })
        try:
            if timeout is not None and timeout >= 0:
                await asyncio.wait_for(asyncio.shield(waiter.future), timeout)
            else:
                await waiter.future
        except asyncio.TimeoutError:
            with self._lock:
                try:
                    gate.waiters.remove(waiter)
                except ValueError:
                    pass
            raise
        except asyncio.CancelledError:
            with self._lock:
                if waiter.future.done() and not waiter.future.cancelled():
                    # The slot was handed over but the caller is gone: pass it
                    # to the next waiter instead of leaking an active slot.
                    gate.active = max(0, gate.active - 1)
                    self._wake_next(gate)
                else:
                    try:
                        gate.waiters.remove(waiter)
                    except ValueError:
                        pass
            raise
        waited_ms = int((time.monotonic() - waiter.enqueued_at) * 1000)
        gate.max_wait_ms = max(gate.max_wait_ms, waited_ms)
        gate.admitted += 1
        ticket = AdmissionTicket(
            key=normalized,
            ticket_id=f"{normalized}:{next(self._ticket_counter)}",
            position=position,
            waited_ms=waited_ms,
            acquired_at=time.monotonic(),
            limit=effective_limit,
        )
        await _call(on_admitted, {**ticket.as_dict(), "waitedMs": waited_ms})
        return ticket

    def release(self, ticket: AdmissionTicket | None) -> bool:
        """Return one slot by ticket; repeated releases are harmless.

        Tickets carry only the queue key; the gate lives on the event loop that
        admitted the request. A release from another loop is rejected instead of
        corrupting a different loop's counts.
        """
        if ticket is None:
            return False
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return False
        with self._lock:
            gates = self._gates.get(running)
            gate = gates.get(ticket.key) if gates else None
            if gate is None or gate.active <= 0:
                return False
            if ticket.ticket_id in gate.released_tickets:
                return False
            gate.released_tickets.add(ticket.ticket_id)
            gate.active -= 1
            gate.released += 1
            self._wake_next(gate)
            return True

    def _wake_next(self, gate: _Gate) -> None:
        if gate.active >= gate.limit or not gate.waiters:
            return
        waiter = gate.waiters.popleft()
        gate.active += 1
        if not waiter.future.done():
            waiter.future.set_result(True)

    def note_retry(self, key: str, delay_s: float) -> None:
        """Record a retry cooldown for this provider endpoint."""
        normalized = str(key or "default").lower()
        try:
            delay = max(0.0, float(delay_s))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._cooldowns[normalized] = max(
                self._cooldowns.get(normalized, 0.0), time.monotonic() + delay,
            )

    def cooldown_remaining(self, key: str) -> float:
        normalized = str(key or "default").lower()
        with self._lock:
            deadline = self._cooldowns.get(normalized, 0.0)
        return max(0.0, deadline - time.monotonic())

    def stats(self, key: str) -> AdmissionStats:
        normalized = str(key or "default").lower()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        gate = None
        if running is not None:
            with self._lock:
                gates = self._gates.get(running)
                gate = gates.get(normalized) if gates else None
        return AdmissionStats(
            key=normalized,
            limit=gate.limit if gate else self.limit_for(normalized),
            active=gate.active if gate else 0,
            queued=len(gate.waiters) if gate else 0,
            admitted=gate.admitted if gate else 0,
            released=gate.released if gate else 0,
            high_water_waits=gate.high_water_waits if gate else 0,
            max_queue=gate.max_queue if gate else 0,
            max_wait_ms=gate.max_wait_ms if gate else 0,
            retry_cooldown_remaining_ms=int(self.cooldown_remaining(normalized) * 1000),
        )


async def _call(callback: Callable[[dict[str, Any]], Any] | None, payload: dict[str, Any]) -> None:
    if callback is None:
        return
    result = callback(payload)
    if isinstance(result, Awaitable) or hasattr(result, "__await__"):
        await result


_GLOBAL: RequestAdmission | None = None
_GLOBAL_LOCK = threading.Lock()


def get_request_admission() -> RequestAdmission:
    """Process-wide admission queue shared by every model call."""
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is None:
            _GLOBAL = RequestAdmission()
        return _GLOBAL