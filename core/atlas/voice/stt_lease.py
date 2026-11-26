"""Streaming speech-to-text leases: one live session per client session id.

``WS /api/voice/stream`` never relies on garbage collection to stop a stream.
Each connection owns an :class:`SttStreamLease` that records who is streaming,
the cancellation token shared with the provider, and the background task that
pumps events onto the socket. Three teardown paths — client ``stop``, socket
disconnect, and server-side task cancellation — all funnel through
:meth:`SttLeaseManager.cancel`, which sets the cooperative token *and* cancels
the task so the provider stops at its next checkpoint instead of finishing
work nobody will read.

The manager is deliberately small and dependency-free (stdlib only): an
``RLock``-guarded dict keyed by session id, an idle TTL sweep for connections
that leaked due to a process-level transport failure, and a snapshot API used
by diagnostics/tests. Repeated ``acquire`` for a session with a live lease is a
diagnosable ``lease_conflict`` (HTTP 409 / WebSocket error frame), never a
silent second stream.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from atlas.voice.errors import VoiceError
from atlas.voice.protocol import Cancellation

DEFAULT_LEASE_TTL_SECONDS = 120.0

Clock = Callable[[], float]


class SttLeaseErrorCode(StrEnum):
    """Lease-specific wire code (module-local; batch codes stay unchanged)."""

    LEASE_CONFLICT = "lease_conflict"


@dataclass
class SttStreamLease:
    """One live streaming allowance for a client session.

    ``cancelled`` is a terminal flag: once set, no further audio may be
    accepted for the lease and the background pump task is cancelled. The lease
    stays observable until :meth:`SttLeaseManager.release` forgets it.
    """

    lease_id: str
    session_id: str
    generation: int
    created_at: float
    last_activity: float
    provider_id: str = ""
    cancellation: Cancellation | None = None
    task: asyncio.Task[Any] | None = None
    cancelled: bool = False
    reason: str = ""
    _clock: Clock = field(default=time.monotonic, repr=False, compare=False)

    def touch(self, now: float | None = None) -> float:
        """Refresh the idle deadline; returns the new activity timestamp."""
        self.last_activity = self._clock() if now is None else float(now)
        return self.last_activity

    def idle_seconds(self, now: float | None = None) -> float:
        current = self._clock() if now is None else float(now)
        return max(0.0, current - self.last_activity)

    def cancel(self, reason: str = "") -> None:
        """Terminal cancel: set the shared token and cancel the pump task."""
        if not self.cancelled:
            self.cancelled = True
            self.reason = reason
        if self.cancellation is not None:
            self.cancellation.cancel(reason or "语音流已取消。")
        task = self.task
        if task is not None and not task.done():
            task.cancel()

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "provider_id": self.provider_id,
            "generation": self.generation,
            "created_at": round(self.created_at, 3),
            "last_activity": round(self.last_activity, 3),
            "idle_seconds": round(self.idle_seconds(now), 3),
            "cancelled": self.cancelled,
            "has_task": self.task is not None and not self.task.done(),
        }
        if self.reason:
            body["reason"] = self.reason
        return body


class SttLeaseManager:
    """Thread-safe roster of active streaming leases (one per session id)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
        clock: Clock = time.monotonic,
        lease_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must not be negative")
        self._ttl = float(ttl_seconds)
        self._clock: Clock = clock
        self._lease_id_factory = lease_id_factory or (lambda: uuid.uuid4().hex)
        self._lock = threading.RLock()
        self._leases: dict[str, SttStreamLease] = {}
        self._sessions: dict[str, str] = {}
        self._generations: dict[str, int] = {}

    @property
    def ttl_seconds(self) -> float:
        return self._ttl

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for lease in self._leases.values() if not lease.cancelled)

    def acquire(
        self,
        session_id: str,
        *,
        provider_id: str = "",
        cancellation: Cancellation | None = None,
        task: asyncio.Task[Any] | None = None,
    ) -> SttStreamLease:
        """Create the session's one live lease.

        A session that still has an *uncancelled* lease is a conflict: two
        WebSocket connections must not share one provider stream. A cancelled
        lease that was never released is replaced (its generation advances).
        """
        cleaned_session = (session_id or "").strip()
        if not cleaned_session:
            raise ValueError("session_id must be a non-empty string")
        with self._lock:
            existing_id = self._sessions.get(cleaned_session)
            existing = self._leases.get(existing_id) if existing_id is not None else None
            if existing is not None and not existing.cancelled:
                raise VoiceError(
                    SttLeaseErrorCode.LEASE_CONFLICT,  # type: ignore[arg-type]
                    f"会话 {cleaned_session} 已有活跃的语音流。",
                    status_code=409,
                    hint="请先停止现有语音流，或使用新的 session_id。",
                )
            if existing is not None:
                # A cancelled-but-unreleased lease cannot own a task anymore;
                # forget it so the new lease is the only roster entry.
                self._forget_locked(existing)
            generation = self._generations.get(cleaned_session, 0) + 1
            self._generations[cleaned_session] = generation
            now = self._clock()
            lease = SttStreamLease(
                lease_id=self._lease_id_factory(),
                session_id=cleaned_session,
                generation=generation,
                created_at=now,
                last_activity=now,
                provider_id=provider_id,
                cancellation=cancellation,
                task=task,
                _clock=self._clock,
            )
            self._leases[lease.lease_id] = lease
            self._sessions[cleaned_session] = lease.lease_id
            return lease

    def get(self, lease_or_session_id: str) -> SttStreamLease | None:
        """Resolve by lease id or session id (session id wins no ambiguity)."""
        with self._lock:
            lease_id = self._sessions.get(lease_or_session_id)
            if lease_id is not None:
                return self._leases.get(lease_id)
            return self._leases.get(lease_or_session_id)

    def touch(self, lease_or_session_id: str, now: float | None = None) -> bool:
        """Refresh activity for one lease; ``False`` when it is unknown."""
        with self._lock:
            lease = self._get_locked(lease_or_session_id)
            if lease is None:
                return False
            lease.touch(now)
            return True

    def cancel(self, lease_or_session_id: str, reason: str = "") -> bool:
        """Cancel one lease now (token + task); idempotent, unknown ids are False."""
        with self._lock:
            lease = self._get_locked(lease_or_session_id)
            if lease is None:
                return False
            lease.cancel(reason)
            return True

    def release(self, lease_or_session_id: str) -> bool:
        """Cancel any remaining work and forget the lease; idempotent."""
        with self._lock:
            lease = self._get_locked(lease_or_session_id)
            if lease is None:
                return False
            lease.cancel("语音流租赁已释放。")
            self._forget_locked(lease)
            return True

    def expire_idle(
        self, now: float | None = None, ttl: float | None = None
    ) -> list[SttStreamLease]:
        """Cancel and forget every lease idle longer than ``ttl`` seconds."""
        current = self._clock() if now is None else float(now)
        limit = self._ttl if ttl is None else float(ttl)
        expired: list[SttStreamLease] = []
        with self._lock:
            for lease in list(self._leases.values()):
                if lease.idle_seconds(current) > limit:
                    lease.cancel("语音流空闲超时，已取消。")
                    self._forget_locked(lease)
                    expired.append(lease)
        return expired

    def status(self, now: float | None = None) -> dict[str, Any]:
        """Observable snapshot: counts plus every lease (cancelled included)."""
        current = self._clock() if now is None else float(now)
        with self._lock:
            leases = [lease.to_dict(now=current) for lease in self._leases.values()]
        return {
            "active": sum(1 for lease in leases if not lease["cancelled"]),
            "total": len(leases),
            "ttl_seconds": self._ttl,
            "leases": leases,
        }

    def _get_locked(self, lease_or_session_id: str) -> SttStreamLease | None:
        lease_id = self._sessions.get(lease_or_session_id)
        if lease_id is not None:
            return self._leases.get(lease_id)
        return self._leases.get(lease_or_session_id)

    def _forget_locked(self, lease: SttStreamLease) -> None:
        self._leases.pop(lease.lease_id, None)
        if self._sessions.get(lease.session_id) == lease.lease_id:
            self._sessions.pop(lease.session_id, None)


__all__ = [
    "DEFAULT_LEASE_TTL_SECONDS",
    "SttLeaseErrorCode",
    "SttLeaseManager",
    "SttStreamLease",
]
