"""Signal attachment pacing: token bucket with server-driven recalibration.

Signal's server enforces a per-account attachment budget: a bucket of 50 tokens
that refills one token every four seconds.  The daemon surfaces a violation as
a JSON-RPC error (``RateLimitException`` / ``RATE_LIMIT_FAILURE``) carrying the
authoritative ``retryAfterSeconds``.  :class:`AttachmentTokenBucket` models the
local side of that budget and, after a 429, re-derives its refill rate from the
server hint (``capacity / retry_after`` tokens per second) and pauses the whole
bucket for the advertised window.

The class is deliberately usable from both threads and coroutines: state lives
behind a plain lock and :meth:`acquire` never holds it across an ``await`` (the
wait is computed, not busy-looped).  ``clock`` and ``sleep_fn`` are injectable
so tests can assert the pacing sequence without real waiting.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

#: Server-side attachment bucket size (Signal-Android/Desktop source).
DEFAULT_CAPACITY = 50.0
#: Default per-token refill window in seconds.
DEFAULT_REFILL_INTERVAL = 4.0
#: signal-cli JSON-RPC error code for a rate-limited request.
RATE_LIMIT_RPC_CODE = -5

_RETRY_AFTER_RE = re.compile(r"retry after\s+(\d+(?:\.\d+)?)\s*second", re.IGNORECASE)


def extract_retry_after_seconds(error: Any) -> float | None:
    """Per-token ``retryAfterSeconds`` advertised by a signal-cli error, or ``None``.

    Primary source is ``error.data.response.results[*].retryAfterSeconds``
    (signal-cli >= 0.14.3); the libsignal ``Retry after N seconds`` text leaked
    through ``AttachmentInvalidException`` is the fallback.
    """
    message = ""
    if isinstance(error, dict):
        data = error.get("data")
        response = data.get("response") if isinstance(data, dict) else None
        results = response.get("results") if isinstance(response, dict) else None
        values: list[float] = []
        for item in results if isinstance(results, list) else ():
            if not isinstance(item, dict):
                continue
            raw = item.get("retryAfterSeconds")
            if raw in (None, ""):
                continue
            try:
                values.append(float(raw))
            except (TypeError, ValueError):
                continue
        if values:
            return max(values)
        message = str(error.get("message") or "")
    else:
        message = str(error or "")
    match = _RETRY_AFTER_RE.search(message)
    if not match:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def is_rate_limit_error(error: Any) -> bool:
    """Whether a signal-cli error result describes rate limiting."""
    if isinstance(error, dict):
        code = error.get("code")
        if code == RATE_LIMIT_RPC_CODE:
            return True
        message = str(error.get("message") or "")
    else:
        message = str(error or "")
    lowered = message.lower()
    if "[429]" in message or "ratelimit" in lowered or "retrylaterexception" in lowered:
        return True
    return "retry after" in lowered and "second" in lowered


class AttachmentTokenBucket:
    """Capacity-50 token bucket, one token per attachment send.

    ``acquire(n)`` blocks until ``n`` tokens are available (or the bucket's
    server-imposed pause window has elapsed) and then deducts them.  A 429
    response is fed back through :meth:`feedback`, which empties the bucket and
    recalibrates the refill rate.
    """

    def __init__(
        self,
        capacity: float = DEFAULT_CAPACITY,
        refill_interval: float = DEFAULT_REFILL_INTERVAL,
        *,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if refill_interval <= 0:
            raise ValueError("refill_interval must be positive")
        self.capacity = float(capacity)
        self._tokens = float(capacity)
        self._rate = 1.0 / float(refill_interval)
        self._paused_until = 0.0
        self._clock = clock or time.monotonic
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._last_refill = self._clock()
        self._lock = threading.Lock()

    # -- introspection -------------------------------------------------------

    @property
    def tokens(self) -> float:
        with self._lock:
            self._refill_locked()
            return self._tokens

    @property
    def refill_rate(self) -> float:
        """Tokens per second."""
        with self._lock:
            return self._rate

    @property
    def refill_interval(self) -> float:
        """Seconds per token at the current rate (``inf`` if the rate is 0)."""
        with self._lock:
            return 1.0 / self._rate if self._rate > 0 else float("inf")

    @property
    def paused_for(self) -> float:
        """Remaining server-imposed pause in seconds (``0.0`` when not paused)."""
        with self._lock:
            return max(0.0, self._paused_until - self._clock())

    def state(self) -> dict[str, float]:
        """JSON-safe snapshot for diagnostics."""
        with self._lock:
            self._refill_locked()
            return {
                "tokens": round(self._tokens, 3),
                "capacity": self.capacity,
                "refill_rate": round(self._rate, 6),
                "refill_interval": round(1.0 / self._rate, 3) if self._rate > 0 else 0.0,
                "paused_for": round(max(0.0, self._paused_until - self._clock()), 3),
            }

    # -- state ---------------------------------------------------------------

    def _refill_locked(self) -> None:
        now = self._clock()
        elapsed = now - self._last_refill
        if elapsed > 0:
            if self._tokens < self.capacity and self._rate > 0:
                self._tokens = min(self.capacity, self._tokens + elapsed * self._rate)
            self._last_refill = now

    async def acquire(self, n: int = 1) -> float:
        """Wait for and consume ``n`` tokens; returns the seconds spent waiting.

        Raises :class:`ValueError` when ``n`` exceeds the bucket capacity.
        """
        count = int(n)
        if count <= 0:
            return 0.0
        if count > self.capacity:
            raise ValueError(f"cannot acquire {count} tokens from a {self.capacity:g}-token bucket")
        waited = 0.0
        while True:
            with self._lock:
                self._refill_locked()
                now = self._clock()
                pause_wait = max(0.0, self._paused_until - now)
                if self._tokens >= count and pause_wait <= 0:
                    self._tokens -= count
                    return waited
                deficit = max(0.0, count - self._tokens)
                token_wait = deficit / self._rate if self._rate > 0 else float("inf")
                wait = max(token_wait, pause_wait)
            if wait <= 0 or wait == float("inf"):
                # A zero wait here means the state changed between the check and
                # the computation; loop once more.  An infinite wait means the
                # bucket never refills (rate <= 0) and pacing cannot proceed.
                if wait == float("inf"):
                    raise ValueError("token bucket refill rate is zero")
                wait = 0.001
            await self._sleep_fn(wait)
            waited += wait

    def feedback(self, retry_after: float | None, attempted: int = 1) -> None:
        """Apply server feedback after a 429.

        ``retry_after`` is the server's per-token window in seconds.  When
        present, the refill rate becomes ``capacity / retry_after`` tokens per
        second and the bucket pauses for that whole window.  The bucket is
        always emptied so the next send starts from the server's view.
        """
        del attempted  # callers pass it for logging; pacing depends only on retry_after
        with self._lock:
            now = self._clock()
            if retry_after is not None and float(retry_after) > 0:
                self._rate = self.capacity / float(retry_after)
                self._paused_until = now + float(retry_after)
            self._tokens = 0.0
            self._last_refill = now
        logger.info(
            "Signal attachment bucket recalibrated: rate=%.4f tokens/s, refill_interval=%.2fs,"
            " paused_for=%.2fs",
            self.refill_rate,
            self.refill_interval,
            self.paused_for,
        )


__all__ = [
    "AttachmentTokenBucket",
    "DEFAULT_CAPACITY",
    "DEFAULT_REFILL_INTERVAL",
    "RATE_LIMIT_RPC_CODE",
    "extract_retry_after_seconds",
    "is_rate_limit_error",
]
