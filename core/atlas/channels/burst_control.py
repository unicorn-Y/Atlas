"""Burst-aware channel ingress control (HPACK-23 / E-21).

A human typing a thought across two or three quick messages used to start two or
three agent turns.  :class:`BurstController` holds same-route text bursts for a
short debounce window and merges them into one entry; a hard cap measured from
the **first** event bounds the wait so a steady stream cannot defer a reply
forever.  Commands never merge: :meth:`BurstController.command_barrier` flushes
everything buffered before the command and hands the caller an awaitable that
resolves only after those earlier events were emitted.

:class:`StopCommandGate` makes a chat ``/stop`` safe in shared sessions: only the
sender that started the run (or an explicit controller id) may cancel it, and
only that run's cancel callback is invoked — a refused sender can never abort
another user's turn.

Everything here is pure in-process state (no I/O, no config import), so the
gateway can wire it at ``_event_sink`` in a few lines:
:class:`BurstableIngress` is that composition facade.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from atlas.channels.contract import Attachment, MessageEvent, MessageType

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE_SECONDS = 1.5
DEFAULT_HARD_CAP_SECONDS = 6.0
DEFAULT_MAX_KEYS = 2_048
DEFAULT_MAX_EVENTS_PER_KEY = 200
DEFAULT_STOP_TTL_SECONDS = 1_800.0
DEFAULT_MAX_RUN_OWNERS = 4_096

MERGEABLE_KINDS = frozenset({MessageType.TEXT})
_CONTROL_COMMANDS = frozenset({"/stop"})


def is_command(text: str) -> bool:
    """True for a slash command (leading ``/``), the barrier's merge exemption."""
    return str(text or "").lstrip().startswith("/")


def command_name(text: str) -> str:
    """``/stop@AtlasBot arg`` → ``/stop`` (lower-case, mention stripped)."""
    parts = str(text or "").strip().split()
    if not parts or not parts[0].startswith("/"):
        return ""
    return parts[0].split("@", 1)[0].lower()


def burst_key(event: MessageEvent) -> tuple[str, ...]:
    """Merge scope: one sender's same-kind stream inside one chat."""
    return (
        str(event.channel),
        str(event.account),
        str(event.chat_id),
        str(event.sender_id),
        str(event.kind.value),
    )


def chat_scope(event_or_key: Any) -> tuple[str, str, str]:
    """``(channel, account, chat_id)`` for a barrier/flush scope."""
    if isinstance(event_or_key, MessageEvent):
        return (str(event_or_key.channel), str(event_or_key.account),
                str(event_or_key.chat_id))
    key = tuple(event_or_key or ())
    if len(key) >= 3:
        return (str(key[0]), str(key[1]), str(key[2]))
    raise ValueError("chat scope needs (channel, account, chat_id)")


@dataclass(slots=True)
class MergedEvent:
    """One buffered burst after merging: the first event carries all text."""

    event: MessageEvent
    key: tuple[str, ...]
    event_ids: list[str]
    merged_event_ids: list[str]
    superseded_event_ids: list[str]
    first_at: float
    last_at: float
    count: int
    sequence: int = 0

    @property
    def text(self) -> str:
        return self.event.text


@dataclass(slots=True)
class _Buffer:
    key: tuple[str, ...]
    chat: tuple[str, str, str]
    first_at: float
    last_at: float
    events: list[MessageEvent] = field(default_factory=list)


@dataclass(slots=True)
class CommandBarrier:
    """Awaited by a command before it runs; resolves after earlier events emit."""

    controller: "BurstController"
    chat: tuple[str, str, str]
    sequence: int

    @property
    def cleared(self) -> bool:
        return self.controller.emitted_sequence >= self.sequence

    async def wait(self, *, timeout: float | None = 30.0, interval: float = 0.01) -> bool:
        """Wait until the controller emitted every event up to ``sequence``."""
        if self.cleared:
            return True
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + float(timeout)
        while not self.cleared:
            if deadline is not None and loop.time() >= deadline:
                return False
            await asyncio.sleep(interval)
        return True


class BurstController:
    """Debounce + hard-cap latest-wins buffer and command barrier."""

    def __init__(
        self,
        *,
        debounce: float = DEFAULT_DEBOUNCE_SECONDS,
        hard_cap: float = DEFAULT_HARD_CAP_SECONDS,
        max_keys: int = DEFAULT_MAX_KEYS,
        max_events_per_key: int = DEFAULT_MAX_EVENTS_PER_KEY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.debounce = max(0.0, float(debounce))
        self.hard_cap = max(self.debounce, float(hard_cap))
        self.max_keys = max(1, int(max_keys))
        self.max_events_per_key = max(1, int(max_events_per_key))
        self._clock = clock
        self._buffers: dict[tuple[str, ...], _Buffer] = {}
        self._released: list[MergedEvent] = []
        self._assigned_sequence = 0
        self.emitted_sequence = 0
        self._emitted: set[int] = set()

    # -- ingestion -------------------------------------------------------------

    def submit(self, event: MessageEvent, now: float | None = None) -> str:
        """Buffer one event; ``"hold"`` (buffered) or ``"passthrough"`` (send now)."""
        current = self._clock() if now is None else float(now)
        if is_command(event.text) or event.kind not in MERGEABLE_KINDS:
            return "passthrough"
        key = burst_key(event)
        buffer = self._buffers.get(key)
        if buffer is None:
            if len(self._buffers) >= self.max_keys:
                oldest = min(self._buffers.values(), key=lambda item: item.first_at)
                self._release_key(oldest.key)
            buffer = _Buffer(key=key, chat=chat_scope(key), first_at=current,
                             last_at=current, events=[])
            self._buffers[key] = buffer
        buffer.events.append(event)
        buffer.last_at = current
        if len(buffer.events) >= self.max_events_per_key:
            self._release_key(key)
        return "hold"

    def pending_keys(self) -> list[tuple[str, ...]]:
        return list(self._buffers)

    def pending_count(self) -> int:
        return sum(len(buffer.events) for buffer in self._buffers.values())

    # -- draining --------------------------------------------------------------

    def drain_due(self, now: float | None = None) -> list[MergedEvent]:
        """Emit released (barrier-forced) batches plus every buffer whose
        ``last_at + debounce`` or ``first_at + hard_cap`` deadline has passed."""
        current = self._clock() if now is None else float(now)
        emitted: list[MergedEvent] = list(self._released)
        self._released = []
        for key in list(self._buffers):
            buffer = self._buffers.get(key)
            if buffer is None:
                continue
            deadline = min(buffer.last_at + self.debounce,
                           buffer.first_at + self.hard_cap)
            if current >= deadline:
                merged = self._merge(self._buffers.pop(key))
                if merged is not None:
                    emitted.append(merged)
        emitted.sort(key=lambda item: item.sequence)
        self._note_emitted(emitted)
        return emitted

    def flush(self, chat: Any | None = None) -> list[MergedEvent]:
        """Force-emit buffers now (all, or one chat scope). Returns merged events."""
        emitted: list[MergedEvent] = list(self._released)
        self._released = []
        scope = chat_scope(chat) if chat is not None else None
        for key in list(self._buffers):
            if scope is not None and self._buffers[key].chat != scope:
                continue
            merged = self._merge(self._buffers.pop(key))
            if merged is not None:
                emitted.append(merged)
        emitted.sort(key=lambda item: item.sequence)
        self._note_emitted(emitted)
        return emitted

    # -- command barrier -------------------------------------------------------

    def command_barrier(self, event_or_scope: Any, now: float | None = None) -> CommandBarrier:
        """Flush every earlier buffered event of this chat, then return the barrier.

        The returned :class:`CommandBarrier` resolves once those events were
        emitted (a caller that drains immediately clears it at once).
        """
        del now  # the flush is order-based, not clock-based
        scope = chat_scope(event_or_scope)
        for key in list(self._buffers):
            if self._buffers[key].chat == scope:
                self._release_key(key)
        return CommandBarrier(self, scope, self._assigned_sequence)

    async def submit_command(
        self,
        event: MessageEvent,
        execute: Callable[[MessageEvent], Awaitable[Any] | Any] | None = None,
        *,
        now: float | None = None,
        timeout: float | None = 30.0,
    ) -> Any:
        """Run a command after the chat's earlier buffered input was emitted."""
        barrier = self.command_barrier(event, now)
        await barrier.wait(timeout=timeout)
        if execute is None:
            return event
        result = execute(event)
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            return await result
        return result

    # -- scheduling ------------------------------------------------------------

    def next_due_at(self, now: float | None = None) -> float | None:
        if not self._buffers:
            return None
        return min(
            min(buffer.last_at + self.debounce, buffer.first_at + self.hard_cap)
            for buffer in self._buffers.values()
        )

    def next_delay(self, now: float | None = None, *, idle: float = 1.0) -> float:
        current = self._clock() if now is None else float(now)
        due = self.next_due_at(current)
        return idle if due is None else max(0.0, due - current)

    # -- internals -------------------------------------------------------------

    def _note_emitted(self, emitted: list[MergedEvent]) -> None:
        """Advance the contiguous emitted high-water mark (out-of-order safe)."""
        self._emitted.update(item.sequence for item in emitted)
        while self.emitted_sequence + 1 in self._emitted:
            self.emitted_sequence += 1
        if len(self._emitted) > 8_192:
            self._emitted = {value for value in self._emitted
                             if value > self.emitted_sequence}

    def _release_key(self, key: tuple[str, ...]) -> None:
        buffer = self._buffers.pop(key, None)
        if buffer is None:
            return
        merged = self._merge(buffer)
        if merged is not None:
            self._released.append(merged)

    def _merge(self, buffer: _Buffer) -> MergedEvent | None:
        if not buffer.events:
            return None
        first, rest = buffer.events[0], buffer.events[1:]
        texts = [str(first.text or "")] + [str(event.text or "") for event in rest]
        merged_text = "\n".join(text for text in texts if text != "")
        attachments: list[Attachment] = list(first.attachments or [])
        for event in rest:
            attachments.extend(event.attachments or [])
        event_ids = [str(first.event_id)] + [str(event.event_id) for event in rest]
        self._assigned_sequence += 1
        raw = dict(first.raw or {})
        raw["_atlas_burst"] = {
            "merged_event_ids": list(event_ids),
            "superseded_event_ids": [str(event.event_id) for event in rest],
            "count": len(buffer.events),
        }
        merged_event = replace(
            first,
            text=merged_text,
            attachments=attachments,
            raw=raw,
        )
        return MergedEvent(
            event=merged_event,
            key=buffer.key,
            event_ids=event_ids,
            merged_event_ids=list(event_ids),
            superseded_event_ids=[str(event.event_id) for event in rest],
            first_at=buffer.first_at,
            last_at=buffer.last_at,
            count=len(buffer.events),
            sequence=self._assigned_sequence,
        )


# ---------------------------------------------------------------------------
# Authorized /stop
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StopDecision:
    """Authorization outcome for one ``/stop`` message."""

    allowed: bool
    reason: str = ""
    run_id: str = ""
    cancelled: bool = False

    def refusal_text(self) -> str:
        """Channel-facing refusal (empty when the stop was allowed)."""
        if self.allowed:
            return ""
        return {
            "not_authorized": "只有发起该任务的用户可以停止它。",
            "no_active_run": "当前没有可停止的任务。",
            "not_stop_command": "",
        }.get(self.reason, "无法停止该任务。")


@dataclass(slots=True)
class _RunOwner:
    sender_id: str
    run_id: str
    expires_at: float


class StopCommandGate:
    """Only the run's owner (or an explicit controller id) may cancel it."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_STOP_TTL_SECONDS,
        max_owners: int = DEFAULT_MAX_RUN_OWNERS,
        controller_ids: tuple[str, ...] | list[str] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.max_owners = max(1, int(max_owners))
        self.controller_ids = frozenset(str(item) for item in controller_ids)
        self._clock = clock
        # route -> sender_id -> owner (one active run per sender per route)
        self._owners: dict[tuple[str, str, str], dict[str, _RunOwner]] = {}

    @staticmethod
    def _route(channel: str, chat_id: str, thread_id: str) -> tuple[str, str, str]:
        return (str(channel), str(chat_id), str(thread_id or ""))

    def register_run_owner(
        self,
        channel: str,
        chat_id: str,
        thread_id: str,
        sender_id: str,
        run_id: str,
        *,
        now: float | None = None,
    ) -> None:
        current = self._clock() if now is None else float(now)
        self._prune(current)
        route = self._route(channel, chat_id, thread_id)
        owners = self._owners.setdefault(route, {})
        owners[str(sender_id)] = _RunOwner(
            sender_id=str(sender_id),
            run_id=str(run_id),
            expires_at=current + self.ttl_seconds,
        )
        while len(self._owners) > self.max_owners:
            self._owners.pop(next(iter(self._owners)))

    def unregister_run(self, run_id: str) -> None:
        target = str(run_id)
        for route in list(self._owners):
            owners = self._owners[route]
            for sender_id in [key for key, owner in owners.items() if owner.run_id == target]:
                owners.pop(sender_id, None)
            if not owners:
                self._owners.pop(route, None)

    def _prune(self, now: float) -> None:
        for route in list(self._owners):
            owners = self._owners[route]
            for sender_id in [key for key, owner in owners.items() if owner.expires_at <= now]:
                owners.pop(sender_id, None)
            if not owners:
                self._owners.pop(route, None)

    def authorize_stop(self, event: MessageEvent, now: float | None = None) -> StopDecision:
        if command_name(event.text) not in _CONTROL_COMMANDS:
            return StopDecision(False, "not_stop_command")
        current = self._clock() if now is None else float(now)
        self._prune(current)
        route = self._route(event.channel, event.chat_id, event.thread_id)
        sender = str(event.sender_id)
        owners = self._owners.get(route) or {}
        if sender in owners:
            return StopDecision(True, "authorized", run_id=owners[sender].run_id)
        # The same sender's own run started in another thread of this chat.
        own_runs = [
            owner
            for other_route, other_owners in self._owners.items()
            if other_route[0] == route[0] and other_route[1] == route[1]
            for owner_sender, owner in other_owners.items()
            if owner_sender == sender
        ]
        if len(own_runs) == 1:
            return StopDecision(True, "authorized", run_id=own_runs[0].run_id)
        if owners:
            # A run is active here but belongs to somebody else: refuse without
            # revealing (or touching) that run.
            if sender in self.controller_ids and len(owners) == 1:
                owner = next(iter(owners.values()))
                return StopDecision(True, "authorized", run_id=owner.run_id)
            return StopDecision(False, "not_authorized")
        if sender in self.controller_ids:
            chat_owners = [
                owner
                for other_route, other_owners in self._owners.items()
                if other_route[0] == route[0] and other_route[1] == route[1]
                for owner in other_owners.values()
            ]
            if len(chat_owners) == 1:
                return StopDecision(True, "authorized", run_id=chat_owners[0].run_id)
        return StopDecision(False, "no_active_run")

    async def request_stop(
        self,
        event: MessageEvent,
        cancel_cb: Callable[[str], Awaitable[Any] | Any] | None = None,
        *,
        now: float | None = None,
    ) -> StopDecision:
        """Cancel only the authorized run; a refused sender changes nothing."""
        decision = self.authorize_stop(event, now)
        if not decision.allowed or cancel_cb is None:
            return decision
        result = cancel_cb(decision.run_id)
        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
            await result
        return replace(decision, cancelled=True)


# ---------------------------------------------------------------------------
# Composition facade for the gateway's ``_event_sink``
# ---------------------------------------------------------------------------


class BurstableIngress:
    """Wrap a downstream event sink with burst buffering + a drain loop.

    Wiring (approximate, see the merge patch in the delivery report)::

        ingress = BurstableIngress(existing_sink)
        async def sink(event):
            if await ingress.handle(event) == "passthrough":
                return
        task = asyncio.create_task(ingress.run_forever())
    """

    def __init__(
        self,
        deliver: Callable[[MessageEvent], Awaitable[None]],
        *,
        debounce: float = DEFAULT_DEBOUNCE_SECONDS,
        hard_cap: float = DEFAULT_HARD_CAP_SECONDS,
        controller: BurstController | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.deliver = deliver
        self.controller = controller or BurstController(
            debounce=debounce, hard_cap=hard_cap, clock=clock)
        self._clock = clock

    async def handle(self, event: MessageEvent) -> str:
        disposition = self.controller.submit(event)
        if disposition == "passthrough":
            await self.deliver(event)
        return disposition

    async def drain(self) -> int:
        merged = self.controller.drain_due()
        for item in merged:
            await self.deliver(item.event)
        return len(merged)

    async def flush_all(self) -> int:
        merged = self.controller.flush()
        for item in merged:
            await self.deliver(item.event)
        return len(merged)

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        while stop is None or not stop.is_set():
            try:
                await self.drain()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("burst drain failed")
            delay = self.controller.next_delay()
            if stop is not None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(delay)

    def next_delay(self) -> float:
        return self.controller.next_delay()


def install_burst_control(
    deliver: Callable[[MessageEvent], Awaitable[None]], **kwargs: Any
) -> BurstableIngress:
    """One-line install for the gateway composition root."""
    return BurstableIngress(deliver, **kwargs)


__all__ = [
    "BurstController",
    "BurstableIngress",
    "CommandBarrier",
    "DEFAULT_DEBOUNCE_SECONDS",
    "DEFAULT_HARD_CAP_SECONDS",
    "MergedEvent",
    "StopCommandGate",
    "StopDecision",
    "burst_key",
    "chat_scope",
    "command_name",
    "install_burst_control",
    "is_command",
]