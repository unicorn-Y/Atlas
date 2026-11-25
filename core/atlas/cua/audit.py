"""Bounded, thread-safe audit trail for Computer Use permissions and leases."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any


class AuditLog:
    """Append-only permission/action evidence with monotonic sequence numbers.

    The log is intentionally in-process and bounded: it is a forensic trail for
    the permission surface (``GET /api/computer/status`` exposes its tail), not
    durable storage.  Every state transition of the approval machine and every
    refused action lands here so a revoke can be replayed against what ran.
    """

    def __init__(
        self,
        *,
        max_events: int = 1024,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._events: deque[dict[str, Any]] = deque(maxlen=max(16, max_events))
        self._lock = threading.RLock()
        self._sequence = 0
        self._clock = clock

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._sequence += 1
            entry = {
                "seq": self._sequence,
                "event": event,
                "at": self._clock(),
                **fields,
            }
            self._events.append(entry)
            return dict(entry)

    def events(self, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            values = [dict(item) for item in self._events]
        if limit is not None and limit >= 0:
            return values[-limit:] if limit else []
        return values

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


__all__ = ["AuditLog"]
