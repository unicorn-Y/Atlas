"""Local host registration, heartbeat and continuous desktop subscriptions.

ZCode spawns one utility-process *host* per desktop window, gives it a random
``hostId`` and re-attaches the same host after a renderer reload; a host that
reconnects keeps its identity and bumps a generation. Atlas is one backend for
all windows, so this module models the missing host layer explicitly without
changing that architecture:

* a host record (host id, window id, label, pid, workspace, capabilities) with
  an online/offline lifecycle and a monotonically increasing generation;
* a heartbeat that revives an offline host as a reconnect (generation + 1);
* one continuous subscription per host over a bounded, sequence-numbered event
  tail, so a reloaded host resumes from its cursor (``desktop-continuous``)
  and a gap that outlived the tail becomes a snapshot instead of a silent hole.

Transport stays the existing HTTP/WS backend; the registry is process-local on
purpose (a host process does not outlive the server).
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

HOST_ROLE = "local-host"
HOST_TRANSPORT = "desktop-utility-process"
HOST_HEARTBEAT_INTERVAL = 10.0
HOST_HEARTBEAT_TIMEOUT = 45.0
HOST_EVENT_BUFFER = 512
HOST_SNAPSHOT_TAIL = 60
HOST_OFFLINE_TTL = 24 * 60 * 60.0
MAX_HOSTS = 64
MAX_TOPICS = 64

_WINDOW_ID_RE_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")


class LocalHostError(ValueError):
    """The host record or subscription is invalid."""


def _clean_window_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 128 or any(char not in _WINDOW_ID_RE_OK for char in text):
        raise LocalHostError("window_id 格式无效")
    return text


def _clean_host_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 128:
        raise LocalHostError("host_id 格式无效")
    return text


def _clean_topics(value: Any) -> tuple[str, ...]:
    if value is None:
        return ("*",)
    if isinstance(value, (str, bytes)):
        items: Iterable[Any] = (value,)
    elif isinstance(value, Iterable):
        items = value
    else:
        raise LocalHostError("topics 必须是字符串数组")
    topics: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text or len(text) > 200:
            raise LocalHostError("topic 格式无效")
        if text not in topics:
            topics.append(text)
    if not topics:
        return ("*",)
    if len(topics) > MAX_TOPICS:
        raise LocalHostError(f"topics 最多 {MAX_TOPICS} 个")
    return tuple(topics)


def _topic_matches(subscriptions: tuple[str, ...], topics: tuple[str, ...]) -> bool:
    if "*" in subscriptions or not subscriptions:
        return True
    if not topics:
        return False
    return any(topic in subscriptions for topic in topics)


@dataclass(slots=True)
class HostSubscription:
    topics: tuple[str, ...]
    after_sequence: int
    created_at: float
    last_seen: float

    def public(self) -> dict[str, Any]:
        return {
            "topics": list(self.topics),
            "afterSequence": self.after_sequence,
            "createdAt": self.created_at,
            "lastSeen": self.last_seen,
        }


@dataclass(slots=True)
class LocalHost:
    host_id: str
    window_id: str
    label: str
    pid: int
    role: str
    transport: str
    client_mode: str
    workspace: str
    capabilities: tuple[str, ...]
    generation: int
    created_at: float
    last_seen: float
    status: str = "online"
    disconnected_at: float | None = None
    disconnect_reason: str | None = None
    subscription: HostSubscription | None = None

    @property
    def online(self) -> bool:
        return self.status == "online"

    def public(self, now: float | None = None) -> dict[str, Any]:
        moment = self.last_seen if now is None else now
        return {
            "hostId": self.host_id,
            "windowId": self.window_id,
            "label": self.label,
            "pid": self.pid,
            "role": self.role,
            "transport": self.transport,
            "clientMode": self.client_mode,
            "workspace": self.workspace,
            "capabilities": list(self.capabilities),
            "generation": self.generation,
            "status": self.status,
            "online": self.online,
            "createdAt": self.created_at,
            "lastSeen": self.last_seen,
            "heartbeatAgeSeconds": max(0.0, round(moment - self.last_seen, 2)),
            "disconnectedAt": self.disconnected_at,
            "disconnectReason": self.disconnect_reason,
            "subscription": self.subscription.public() if self.subscription else None,
        }


@dataclass(slots=True)
class _HostEvent:
    sequence: int
    event_id: str
    event: str
    data: dict[str, Any]
    topics: tuple[str, ...]
    timestamp: float


class LocalHostRegistry:
    """Thread-safe host records plus one continuous subscription per host."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        heartbeat_timeout: float = HOST_HEARTBEAT_TIMEOUT,
        buffer_size: int = HOST_EVENT_BUFFER,
        snapshot_tail: int = HOST_SNAPSHOT_TAIL,
        offline_ttl: float = HOST_OFFLINE_TTL,
    ) -> None:
        self.clock = clock
        self.heartbeat_timeout = max(0.0, float(heartbeat_timeout))
        self.buffer_size = max(1, int(buffer_size))
        self.snapshot_tail = max(1, int(snapshot_tail))
        self.offline_ttl = max(0.0, float(offline_ttl))
        self._lock = threading.RLock()
        self._hosts: dict[str, LocalHost] = {}
        self._windows: dict[str, str] = {}
        self._events: deque[_HostEvent] = deque()
        self._next_sequence = 1
        self._event_ids: dict[str, int] = {}

    # -- registration ----------------------------------------------------
    def register(
        self,
        window_id: str,
        *,
        label: str = "",
        pid: Any = 0,
        workspace: str = "",
        capabilities: Any = None,
        client_mode: str = "desktop-continuous",
        host_id: str | None = None,
    ) -> dict[str, Any]:
        window = _clean_window_id(window_id)
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            existing = None
            if host_id:
                existing = self._hosts.get(_clean_host_id(host_id))
            if existing is None and window in self._windows:
                existing = self._hosts.get(self._windows[window])
            if existing is not None and existing.window_id != window and host_id:
                raise LocalHostError("host_id 属于另一个窗口")
            if existing is not None:
                reconnect = not existing.online
                if reconnect:
                    # A renderer reload re-attaches the live host; a host that
                    # actually dropped reconnects as the next generation.
                    existing.generation += 1
                existing.status = "online"
                existing.disconnected_at = None
                existing.disconnect_reason = None
                existing.last_seen = now
                if label:
                    existing.label = str(label)[:120]
                if pid not in (None, ""):
                    try:
                        existing.pid = max(0, int(pid))
                    except (TypeError, ValueError):
                        pass
                if workspace:
                    existing.workspace = str(workspace)[:1000]
                if capabilities is not None:
                    existing.capabilities = self._clean_capabilities(capabilities)
                existing.client_mode = str(client_mode or existing.client_mode)[:64]
                self._windows[window] = existing.host_id
                return {
                    "host": existing.public(now),
                    "created": False,
                    "reconnected": reconnect,
                    "heartbeatInterval": HOST_HEARTBEAT_INTERVAL,
                    "resume": self._resume_locked(existing, None, self.snapshot_tail),
                }
            if len(self._hosts) >= MAX_HOSTS:
                stale = min(
                    (item for item in self._hosts.values() if not item.online),
                    key=lambda item: (item.disconnected_at or item.last_seen, item.host_id),
                    default=None,
                )
                if stale is not None:
                    self._hosts.pop(stale.host_id, None)
                    self._windows.pop(stale.window_id, None)
            record = LocalHost(
                host_id=host_id or f"host_{secrets.token_hex(12)}",
                window_id=window,
                label=str(label or window)[:120],
                pid=max(0, int(pid or 0)),
                role=HOST_ROLE,
                transport=HOST_TRANSPORT,
                client_mode=str(client_mode or "desktop-continuous")[:64],
                workspace=str(workspace or "")[:1000],
                capabilities=self._clean_capabilities(capabilities),
                generation=1,
                created_at=now,
                last_seen=now,
            )
            self._hosts[record.host_id] = record
            self._windows[window] = record.host_id
            return {
                "host": record.public(now),
                "created": True,
                "reconnected": False,
                "heartbeatInterval": HOST_HEARTBEAT_INTERVAL,
                "resume": {"type": "snapshot", "events": [], "latestSequence": 0, "gap": False},
            }

    @staticmethod
    def _clean_capabilities(value: Any) -> tuple[str, ...]:
        if value is None:
            return ("conversations", "runs", "tasks", "task-view", "attachments", "workspace")
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            raise LocalHostError("capabilities 必须是字符串数组")
        cleaned: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text and text not in cleaned:
                cleaned.append(text[:64])
        return tuple(cleaned[:64])

    def get(self, host_id: str) -> LocalHost | None:
        with self._lock:
            self._prune_locked(self.clock())
            return self._hosts.get(str(host_id))

    def list(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            rows = [
                host for host in self._hosts.values()
                if include_offline or host.online
            ]
        rows.sort(key=lambda item: (item.created_at, item.host_id))
        return [host.public(now) for host in rows]

    def heartbeat(
        self,
        host_id: str,
        *,
        subscriptions: Any = None,
        activity: str | None = None,
    ) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            host = self._hosts.get(_clean_host_id(host_id))
            if host is None:
                raise LocalHostError("host 不存在")
            reconnected = False
            if not host.online:
                host.generation += 1
                host.status = "online"
                host.disconnected_at = None
                host.disconnect_reason = None
                reconnected = True
            host.last_seen = now
            if subscriptions is not None:
                topics = _clean_topics(subscriptions)
                if host.subscription is None:
                    host.subscription = HostSubscription(topics, 0, now, now)
                else:
                    host.subscription.topics = topics
                    host.subscription.last_seen = now
            elif host.subscription is not None:
                host.subscription.last_seen = now
            resume = self._resume_locked(host, None, self.snapshot_tail)
            return {
                "ok": True,
                "host": host.public(now),
                "reconnected": reconnected,
                "activity": str(activity or "")[:200] or None,
                "heartbeatInterval": HOST_HEARTBEAT_INTERVAL,
                "resume": resume,
            }

    def disconnect(self, host_id: str, *, reason: str = "") -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            host = self._hosts.get(_clean_host_id(host_id))
            if host is None:
                raise LocalHostError("host 不存在")
            host.status = "offline"
            host.disconnected_at = now
            host.disconnect_reason = str(reason or "")[:200] or None
            return host.public(now)

    def remove(self, host_id: str) -> bool:
        with self._lock:
            host = self._hosts.pop(str(host_id), None)
            if host is None:
                return False
            if self._windows.get(host.window_id) == host.host_id:
                self._windows.pop(host.window_id, None)
            return True

    # -- continuous subscription ----------------------------------------
    def subscribe(
        self,
        host_id: str,
        *,
        topics: Any = None,
        after_sequence: Any = 0,
    ) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            host = self._hosts.get(_clean_host_id(host_id))
            if host is None:
                raise LocalHostError("host 不存在")
            cursor = self._sequence(after_sequence)
            host.subscription = HostSubscription(
                topics=_clean_topics(topics), after_sequence=cursor,
                created_at=now, last_seen=now,
            )
            return {
                "host": host.public(now),
                "resume": self._resume_locked(host, cursor, self.snapshot_tail),
                "heartbeatInterval": HOST_HEARTBEAT_INTERVAL,
            }

    def resume(
        self,
        host_id: str,
        *,
        after_sequence: Any = None,
        topics: Any = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(self.clock())
            host = self._hosts.get(_clean_host_id(host_id))
            if host is None:
                raise LocalHostError("host 不存在")
            cursor = None if after_sequence is None else self._sequence(after_sequence)
            if topics is not None:
                wanted = _clean_topics(topics)
                if host.subscription is None:
                    host.subscription = HostSubscription(wanted, 0, self.clock(), self.clock())
                else:
                    host.subscription.topics = wanted
            return self._resume_locked(
                host, cursor, max(1, min(int(limit or self.snapshot_tail), self.buffer_size)),
            )

    def ack(self, host_id: str, sequence: Any) -> dict[str, Any]:
        with self._lock:
            host = self._hosts.get(_clean_host_id(host_id))
            if host is None:
                raise LocalHostError("host 不存在")
            value = self._sequence(sequence)
            if host.subscription is None:
                host.subscription = HostSubscription(("*",), value, self.clock(), self.clock())
            else:
                host.subscription.after_sequence = max(host.subscription.after_sequence, value)
                host.subscription.last_seen = self.clock()
            return {"ok": True, "hostId": host.host_id, "afterSequence": host.subscription.after_sequence}

    # -- event bus -------------------------------------------------------
    def publish(
        self,
        event: str,
        data: Mapping[str, Any] | None = None,
        *,
        topics: Iterable[str] | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        name = str(event or "").strip()
        if not name:
            raise LocalHostError("event 不能为空")
        topic_list = tuple(str(item) for item in (topics or ()) if str(item).strip())
        identifier = str(event_id or f"hostevt_{secrets.token_hex(12)}").strip()
        now = self.clock()
        with self._lock:
            existing = self._event_ids.get(identifier)
            if existing is not None:
                return {
                    "sequence": existing,
                    "duplicate": True,
                    "delivered": 0,
                    "eventId": identifier,
                }
            sequence = self._next_sequence
            self._next_sequence += 1
            record = _HostEvent(
                sequence=sequence,
                event_id=identifier,
                event=name,
                data=dict(data or {}),
                topics=topic_list,
                timestamp=now,
            )
            self._events.append(record)
            self._event_ids[identifier] = sequence
            while len(self._events) > self.buffer_size:
                evicted = self._events.popleft()
                self._event_ids.pop(evicted.event_id, None)
            delivered = 0
            for host in self._hosts.values():
                if not host.online or host.subscription is None:
                    continue
                if _topic_matches(host.subscription.topics, topic_list):
                    delivered += 1
                    host.subscription.after_sequence = sequence
                    host.subscription.last_seen = now
        return {
            "sequence": sequence,
            "duplicate": False,
            "delivered": delivered,
            "eventId": identifier,
        }

    def _resume_locked(
        self, host: LocalHost, after_sequence: int | None, limit: int,
    ) -> dict[str, Any]:
        subscription = host.subscription
        cursor = subscription.after_sequence if after_sequence is None and subscription else 0
        if after_sequence is not None:
            cursor = after_sequence
        latest = self._next_sequence - 1
        if not self._events:
            return {
                "type": "snapshot",
                "hostId": host.host_id,
                "events": [],
                "latestSequence": 0,
                "oldestSequence": 0,
                "fromSequence": cursor,
                "gap": False,
                "reason": "no-buffer",
                "tailWindowRows": limit,
            }
        frames = list(self._events)
        if subscription is not None and subscription.topics and "*" not in subscription.topics:
            frames = [
                item for item in frames
                if _topic_matches(subscription.topics, item.topics)
            ]
            if not frames:
                return {
                    "type": "replay",
                    "hostId": host.host_id,
                    "events": [],
                    "latestSequence": latest,
                    "oldestSequence": latest + 1,
                    "fromSequence": cursor,
                    "nextSequence": cursor,
                    "gap": False,
                    "hasMore": False,
                    "tailWindowRows": limit,
                }
        oldest = frames[0].sequence
        if cursor and cursor > latest:
            return {
                "type": "snapshot",
                "hostId": host.host_id,
                "events": [self._public_event(item) for item in frames[-limit:]],
                "latestSequence": latest,
                "oldestSequence": oldest,
                "fromSequence": cursor,
                "gap": True,
                "reset": True,
                "reason": "client-ahead",
                "tailWindowRows": limit,
            }
        if cursor < oldest - 1:
            return {
                "type": "snapshot",
                "hostId": host.host_id,
                "events": [self._public_event(item) for item in frames[-limit:]],
                "latestSequence": latest,
                "oldestSequence": oldest,
                "fromSequence": cursor,
                "gap": True,
                "reason": "buffer-gap",
                "tailWindowRows": limit,
            }
        selected = [
            self._public_event(item)
            for item in frames
            if item.sequence > cursor
        ][:limit]
        if subscription is not None and after_sequence is None and selected:
            subscription.after_sequence = selected[-1]["sequence"]
        return {
            "type": "replay",
            "hostId": host.host_id,
            "events": selected,
            "latestSequence": latest,
            "oldestSequence": oldest,
            "fromSequence": cursor,
            "nextSequence": selected[-1]["sequence"] if selected else cursor,
            "gap": False,
            "hasMore": len([item for item in frames if item.sequence > cursor]) > limit,
            "tailWindowRows": limit,
        }

    @staticmethod
    def _public_event(item: _HostEvent) -> dict[str, Any]:
        return {
            "type": "event",
            "eventId": item.event_id,
            "sequence": item.sequence,
            "event": item.event,
            "data": dict(item.data),
            "topics": list(item.topics),
            "timestamp": item.timestamp,
        }

    @staticmethod
    def _sequence(value: Any) -> int:
        if value in (None, ""):
            return 0
        if isinstance(value, bool):
            raise LocalHostError("sequence 必须是非负整数")
        try:
            return max(0, int(value))
        except (TypeError, ValueError) as exc:
            raise LocalHostError("sequence 必须是非负整数") from exc

    def _prune_locked(self, now: float) -> None:
        if self.heartbeat_timeout > 0:
            for host in self._hosts.values():
                if host.online and now - host.last_seen > self.heartbeat_timeout:
                    # No heartbeat for a whole timeout: the window/host process
                    # is gone even if nobody called disconnect. A later
                    # registration/heartbeat revives it as the next generation.
                    host.status = "offline"
                    host.disconnected_at = host.last_seen + self.heartbeat_timeout
                    host.disconnect_reason = "heartbeat-timeout"
        if self.offline_ttl <= 0:
            return
        stale = [
            host_id for host_id, host in self._hosts.items()
            if not host.online
            and host.disconnected_at is not None
            and now - host.disconnected_at > self.offline_ttl
        ]
        for host_id in stale:
            host = self._hosts.pop(host_id, None)
            if host is not None and self._windows.get(host.window_id) == host_id:
                self._windows.pop(host.window_id, None)

    def state(self, host_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if host_id is not None:
                host = self._hosts.get(str(host_id))
                return {} if host is None else {
                    **host.public(self.clock()),
                    "subscription": host.subscription.public() if host.subscription else None,
                }
            return {
                "hosts": len(self._hosts),
                "online": sum(1 for host in self._hosts.values() if host.online),
                "events": len(self._events),
                "latestSequence": self._next_sequence - 1,
            }

    def clear(self) -> None:
        with self._lock:
            self._hosts.clear()
            self._windows.clear()
            self._events.clear()
            self._event_ids.clear()
            self._next_sequence = 1


registry = LocalHostRegistry()


def reset_for_tests(**kwargs: Any) -> LocalHostRegistry:
    global registry
    registry = LocalHostRegistry(**kwargs)
    return registry


def register_host(window_id: str, **kwargs: Any) -> dict[str, Any]:
    return registry.register(window_id, **kwargs)


def publish_host_event(
    event: str,
    data: Mapping[str, Any] | None = None,
    *,
    topics: Iterable[str] | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    return registry.publish(event, data, topics=topics, event_id=event_id)


__all__ = [
    "HOST_EVENT_BUFFER",
    "HOST_HEARTBEAT_INTERVAL",
    "HOST_HEARTBEAT_TIMEOUT",
    "HOST_OFFLINE_TTL",
    "HOST_ROLE",
    "HOST_SNAPSHOT_TAIL",
    "HOST_TRANSPORT",
    "HostSubscription",
    "LocalHost",
    "LocalHostError",
    "LocalHostRegistry",
    "MAX_HOSTS",
    "MAX_TOPICS",
    "publish_host_event",
    "register_host",
    "registry",
    "reset_for_tests",
]