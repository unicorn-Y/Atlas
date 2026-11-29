"""Small, transport-neutral primitives for collaborative chat topics.

History cursors are committed only by :meth:`ack_history` after the consumer
confirms it accepted the complete attachment. Resource reads are indexed to a
topic and bound to both a request and task so cancellation cannot affect a
different turn.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable

MAX_TOPIC_HISTORY = 200


def topic_key(channel: str, account: str, chat_id: str, thread_id: str = "") -> str:
    return ":".join(str(value or "").strip() for value in
                    (channel, account, chat_id, thread_id))


def resolve_mention_candidates(name: str, directory: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Resolve a display-name mention only when it has one unambiguous match."""
    needle = str(name or "").strip().lstrip("@").casefold()
    matches = []
    for entry in directory:
        names = [entry.get("name"), *(entry.get("aliases") or [])]
        if any(str(value or "").strip().lstrip("@").casefold() == needle for value in names):
            matches.append({"id": str(entry.get("id") or ""),
                            "name": str(entry.get("name") or "")})
    if len(matches) == 1:
        return {"status": "resolved", "candidate": matches[0]}
    if len(matches) > 1:
        return {"status": "ambiguous", "candidates": matches}
    return {"status": "not_found", "candidates": []}


@dataclass(slots=True)
class _History:
    cursor: float = 0.0
    messages: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[str, tuple[float, float]] = field(default_factory=dict)


class TopicCollaborationEngine:
    """Topic coordination state; persists history when a store is configured."""

    def __init__(
        self, *, clock: Callable[[], float] = time.time,
        store: Any = None, consumer_id: str = "default",
    ) -> None:
        self._clock = clock
        self._store = store
        self._consumer_id = str(consumer_id or "default")
        self._history: dict[str, _History] = {}
        self._resources: dict[tuple[str, str], dict[str, Any]] = {}
        self._reads: dict[tuple[str, str], asyncio.Task[Any]] = {}
        self._batches: dict[str, list[dict[str, Any]]] = {}
        self._seen: dict[str, set[str]] = {}
        self._debouncers: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}

    def record_message(self, key: str, message: dict[str, Any]) -> bool:
        """Store a normalized message once, ordered by timestamp then event id."""
        event_id = str(message.get("event_id") or "").strip()
        if not event_id:
            return False
        item = dict(message)
        item["ts"] = float(item.get("ts") or self._clock())
        if self._store is not None:
            stored = self._store.record_message(key, item)
            if not stored:
                return False
        history = self._history.setdefault(key, _History())
        if any(str(item.get("event_id")) == event_id for item in history.messages):
            return False
        history.messages.append(item)
        history.messages.sort(key=lambda value: (float(value.get("ts") or 0),
                                                  str(value.get("event_id") or "")))
        return True

    def prepare_history(self, key: str, *, limit: int = MAX_TOPIC_HISTORY) -> dict[str, Any]:
        """Build structured text attachment and a one-use ACK token without moving cursor."""
        if self._store is not None:
            return self._store.prepare_history(
                key, consumer_id=self._consumer_id, limit=limit,
            )
        history = self._history.setdefault(key, _History())
        cap = max(1, min(MAX_TOPIC_HISTORY, int(limit)))
        messages = [item for item in history.messages if float(item.get("ts") or 0) > history.cursor][:cap]
        request_id = uuid.uuid4().hex
        high_watermark = max((float(item.get("ts") or 0) for item in messages), default=history.cursor)
        history.pending[request_id] = (high_watermark, self._clock())
        lines = [{"event_id": item.get("event_id", ""), "timestamp": item.get("ts", 0),
                  "sender_id": item.get("sender_id", ""), "sender_name": item.get("sender_name", ""),
                  "text": item.get("text", ""), "reply_to": item.get("reply_to_event_id", ""),
                  "attachments": item.get("attachments", [])} for item in messages]
        return {"request_id": request_id, "consumer_id": self._consumer_id,
                "cursor": history.cursor,
                "high_watermark": high_watermark, "count": len(lines),
                "attachment": {"kind": "topic_history", "mime_type": "application/json",
                               "text": json.dumps(lines, ensure_ascii=False)}}

    def ack_history(self, key: str, request_id: str, *, consumed: bool) -> float:
        """Advance only after successful consumption; failed ACKs discard no messages."""
        if self._store is not None:
            return self._store.ack_history(
                key, request_id, consumed=consumed, consumer_id=self._consumer_id,
            )
        history = self._history.setdefault(key, _History())
        pending = history.pending.pop(str(request_id), None)
        if pending is None:
            raise KeyError("unknown or already acknowledged history request")
        watermark, _ = pending
        if consumed:
            history.cursor = max(history.cursor, watermark)
        return history.cursor

    def index_resource(self, key: str, resource_id: str, metadata: dict[str, Any]) -> None:
        """Index a resource already authorized by the channel ingress layer."""
        if not resource_id:
            raise ValueError("resource_id is required")
        if self._store is not None:
            self._store.index_resource(key, str(resource_id), metadata)
        self._resources[(key, str(resource_id))] = dict(metadata)

    async def read_resource(
        self, *, topic: str, resource_id: str, request_id: str, task_id: str,
        reader: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> Any:
        """Read an indexed topic resource and bind its task for precise cancellation."""
        if not request_id or not task_id:
            raise ValueError("request_id and task_id are required")
        metadata = self._resources.get((topic, str(resource_id)))
        if metadata is None and self._store is not None:
            metadata = self._store.resource(topic, str(resource_id))
        if metadata is None:
            raise KeyError("resource is not indexed for this topic")
        key = (str(request_id), str(task_id))
        if key in self._reads and not self._reads[key].done():
            raise ValueError("resource read is already running")
        task = asyncio.create_task(reader(dict(metadata)))
        self._reads[key] = task
        try:
            return await task
        finally:
            self._reads.pop(key, None)

    def cancel_resource_read(self, request_id: str, task_id: str) -> bool:
        task = self._reads.get((str(request_id), str(task_id)))
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def push_batch(self, key: str, message: dict[str, Any]) -> bool:
        """Dedupe queued messages for debounce-based same-topic batching."""
        event_id = str(message.get("event_id") or "")
        if not event_id:
            return False
        seen = self._seen.setdefault(key, set())
        if event_id in seen:
            return False
        seen.add(event_id)
        self._batches.setdefault(key, []).append(dict(message))
        return True

    def drain_batch(self, key: str) -> list[dict[str, Any]]:
        batch = self._batches.pop(key, [])
        self._seen.pop(key, None)
        return batch

    def schedule_batch(
        self, key: str, message: dict[str, Any], *, debounce_seconds: float = 0.35,
    ) -> asyncio.Task[list[dict[str, Any]]]:
        """Queue an event and reset a per-topic debounce timer (latest task owns flush)."""
        self.push_batch(key, message)
        prior = self._debouncers.get(key)
        if prior is not None and not prior.done():
            prior.cancel()

        async def flush() -> list[dict[str, Any]]:
            try:
                await asyncio.sleep(max(0.0, float(debounce_seconds)))
                return self.drain_batch(key)
            finally:
                if self._debouncers.get(key) is asyncio.current_task():
                    self._debouncers.pop(key, None)

        task = asyncio.create_task(flush())
        self._debouncers[key] = task
        return task

    def stop_and_continue(self, key: str, new_messages: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """Replace pending topic inputs with a new-context continuation marker."""
        pending = self._debouncers.pop(key, None)
        if pending is not None and not pending.done():
            pending.cancel()
        previous = self.drain_batch(key)
        accepted = []
        for message in new_messages:
            if self.push_batch(key, message):
                accepted.append(dict(message))
        return {"stopped_count": len(previous), "continued_count": len(accepted),
                "messages": accepted, "continue": bool(accepted)}


_default_engine = TopicCollaborationEngine()


def configure_topic_history(path: Any, *, consumer_id: str = "default") -> TopicCollaborationEngine:
    """Enable durable topic history for the process-wide engine."""
    global _default_engine
    from atlas.channels.topic_history import TopicHistoryStore

    _default_engine = TopicCollaborationEngine(
        store=TopicHistoryStore(path), consumer_id=consumer_id,
    )
    return _default_engine


def get_topic_collaboration_engine() -> TopicCollaborationEngine:
    return _default_engine


__all__ = ["MAX_TOPIC_HISTORY", "TopicCollaborationEngine", "configure_topic_history",
           "get_topic_collaboration_engine", "resolve_mention_candidates", "topic_key"]
