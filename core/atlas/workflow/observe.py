"""Durable ordered observation stream for workflow runs.

Every transition is journaled first and only then fanned out, so observers can
replay the exact order a run produced even after a pause or a process restart.
This replaces the previous fire-and-forget ``events.py`` helper: the journal is
the single source of ordering, and the fan-out is a bounded in-process tap over
that stream rather than a second, independent event path.
"""

from __future__ import annotations

import inspect
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from .journal import WorkflowJournal
from .types import WorkflowGraph

logger = logging.getLogger(__name__)

__all__ = [
    "EventFanout",
    "ObservationStreamError",
    "WorkflowObservationStream",
    "WorkflowObserver",
]


class ObservationStreamError(RuntimeError):
    """The durable stream is not strictly ordered (journal corruption or a wrong cursor)."""


class WorkflowObservationStream:
    """Cursor over one run's journal events in strictly increasing sequence order."""

    def __init__(self, journal: WorkflowJournal, workflow_id: str, *, after_sequence: int = 0) -> None:
        if after_sequence < 0:
            raise ValueError("after_sequence must be nonnegative")
        self._journal = journal
        self.workflow_id = workflow_id
        self._cursor = int(after_sequence)

    @property
    def last_sequence(self) -> int:
        """Sequence of the last event this cursor returned."""
        return self._cursor

    def read(self) -> list[dict[str, Any]]:
        """Return new events (each with ``sequence``) and advance the cursor."""
        events = self._journal.events(self.workflow_id, after_sequence=self._cursor)
        previous = self._cursor
        for event in events:
            sequence = int(event.get("sequence", 0))
            if sequence <= previous:
                raise ObservationStreamError(
                    f"workflow {self.workflow_id!r} event sequence did not advance: {sequence} after {previous}"
                )
            previous = sequence
        if events:
            self._cursor = previous
        return events

    def replay(self) -> list[dict[str, Any]]:
        """Return every event from the beginning without moving this cursor."""
        return self._journal.events(self.workflow_id)

    def drain(self, sink: Callable[[dict[str, Any]], Any]) -> int:
        """Feed new events to a synchronous or awaitable sink; return how many arrived."""
        import asyncio

        events = self.read()
        for event in events:
            result = sink(event)
            if inspect.isawaitable(result):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:  # pragma: no cover - sink returned an awaitable outside a loop
                    raise ObservationStreamError("awaitable event sink requires a running event loop") from None
                raise ObservationStreamError("awaitable event sink is not supported by the synchronous drain")
        return len(events)


class EventFanout:
    """Ordered, exception-contained in-process fan-out of journaled events."""

    def __init__(self) -> None:
        self._subscribers: list[Callable[[dict[str, Any]], Any]] = []

    def subscribe(self, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        """Register a listener and return an idempotent disposer."""
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    async def publish(self, event: dict[str, Any]) -> None:
        """Deliver one event to every listener in registration order.

        A listener failure is logged and contained: observation must never turn
        a settled node into a failed workflow.
        """
        for callback in tuple(self._subscribers):
            try:
                result = callback(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - observer containment is the contract
                logger.warning("workflow observation listener failed on %s", event.get("type"), exc_info=True)


class WorkflowObserver:
    """Journal-first emitter plus replayable stream for one workflow run."""

    def __init__(
        self,
        journal: WorkflowJournal,
        workflow_id: str,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.journal = journal
        self.workflow_id = workflow_id
        self._on_event = on_event
        self.fanout = EventFanout()
        self.stream = WorkflowObservationStream(journal, workflow_id)

    def subscribe(self, callback: Callable[[dict[str, Any]], Any]) -> Callable[[], None]:
        return self.fanout.subscribe(callback)

    def replay(self, *, after_sequence: int = 0) -> list[dict[str, Any]]:
        return WorkflowObservationStream(
            self.journal, self.workflow_id, after_sequence=after_sequence
        ).read()

    async def emit(
        self,
        graph: WorkflowGraph,
        event_type: str,
        *,
        node_id: str | None = None,
        message: str | None = None,
        payload: dict[str, Any] | None = None,
        status: str | None = None,
        node_commit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append the event (and optional node commit) before any listener sees it."""
        event: dict[str, Any] = {
            "workflow_id": graph.workflow_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "type": event_type,
        }
        if node_id is not None:
            event["node_id"] = node_id
        if message is not None:
            event["message"] = message
        if payload is not None:
            event["payload"] = payload
        sequence = self.journal.record_event(
            graph, event, status=status, node_commit=node_commit
        )
        # The durable sequence is part of the observed contract, so a live
        # listener and a later replay agree on both order and identity.
        event["sequence"] = sequence
        await self.fanout.publish(event)
        if self._on_event is not None:
            callback_result = self._on_event(event)
            if inspect.isawaitable(callback_result):
                await callback_result
        return event


def replay_events(journal: WorkflowJournal, workflow_id: str, *, after_sequence: int = 0) -> Iterable[dict[str, Any]]:
    """Return the durable ordered events of a run (a convenience over the journal)."""
    return journal.observe(workflow_id, after_sequence=after_sequence)
