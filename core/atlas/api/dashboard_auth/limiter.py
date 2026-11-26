"""Bounded per-client failed-login limiter with an injectable clock.

A sliding window of failure timestamps per key (usually the client IP). Five
failures inside five minutes make the next attempt fail with a ``Retry-After``
hint; a successful login clears the key. Memory is bounded two ways: every deque
holds at most ``max_attempts`` timestamps, and the key map evicts its least
recently used entries once ``max_tracked`` clients are tracked.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Callable
from threading import Lock

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_WINDOW_SECONDS = 300.0
DEFAULT_MAX_TRACKED = 1_024


class LoginRateLimiter:
    """Sliding-window failure counter keyed by client identity."""

    def __init__(
        self,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        max_tracked: int = DEFAULT_MAX_TRACKED,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if max_tracked < 1:
            raise ValueError("max_tracked must be at least 1")
        self._max_attempts = int(max_attempts)
        self._window = float(window_seconds)
        self._max_tracked = int(max_tracked)
        self._clock = clock
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()

    def retry_after(self, key: str) -> float:
        """Seconds a blocked key must wait; ``0.0`` when the key may try now."""
        with self._lock:
            failures = self._prune_locked(key)
            if failures is None or len(failures) < self._max_attempts:
                return 0.0
            oldest = failures[0]
            return max(0.0, self._window - (self._clock() - oldest))

    def record_failure(self, key: str) -> None:
        """Record one failed attempt for *key*."""
        with self._lock:
            now = self._clock()
            failures = self._attempts.get(key)
            if failures is None:
                failures = deque(maxlen=self._max_attempts)
                self._attempts[key] = failures
            else:
                self._attempts.move_to_end(key)
            while failures and failures[0] <= now - self._window:
                failures.popleft()
            failures.append(now)
            self._evict_locked()

    def reset(self, key: str) -> None:
        """Forget every failure for *key* (a successful login)."""
        with self._lock:
            self._attempts.pop(key, None)

    def clear(self) -> None:
        """Drop all state (tests and process shutdown)."""
        with self._lock:
            self._attempts.clear()

    def tracked_keys(self) -> int:
        with self._lock:
            return len(self._attempts)

    def _prune_locked(self, key: str) -> deque[float] | None:
        failures = self._attempts.get(key)
        if failures is None:
            return None
        cutoff = self._clock() - self._window
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            self._attempts.pop(key, None)
            return None
        self._attempts.move_to_end(key)
        return failures

    def _evict_locked(self) -> None:
        while len(self._attempts) > self._max_tracked:
            self._attempts.popitem(last=False)


__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_WINDOW_SECONDS",
    "LoginRateLimiter",
]
