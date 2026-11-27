"""Configurable asynchronous settling after native UI actions."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any


class ActionSettler:
    """Wait until an observation stops changing, bounded to 200ms–3s by default."""

    def __init__(self, *, interval: float = .2, stable_window: float = .2,
                 timeout: float = 3.0) -> None:
        self.interval = min(3.0, max(.2, float(interval)))
        self.stable_window = min(3.0, max(.2, float(stable_window)))
        self.timeout = min(3.0, max(.2, float(timeout)))

    async def wait(self, observe: Callable[[], Any | Awaitable[Any]]) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + self.timeout
        previous = None
        stable_since = started
        while True:
            value = observe()
            if asyncio.iscoroutine(value) or isinstance(value, Awaitable):
                value = await value
            serialized = json.dumps(value, sort_keys=True, default=str).encode()
            digest = hashlib.sha256(serialized).hexdigest()
            now = time.monotonic()
            if digest != previous:
                previous, stable_since = digest, now
            elif now - stable_since >= self.stable_window:
                return {"stable": True, "elapsed_ms": int((now - started) * 1000)}
            if now >= deadline:
                return {"stable": False, "elapsed_ms": int((now - started) * 1000)}
            await asyncio.sleep(min(self.interval, max(0, deadline - now)))

    def wait_sync(self, observe: Callable[[], Any]) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + self.timeout
        previous = None
        stable_since = started
        while True:
            value = observe()
            serialized = json.dumps(value, sort_keys=True, default=str).encode()
            digest = hashlib.sha256(serialized).hexdigest()
            now = time.monotonic()
            if digest != previous:
                previous, stable_since = digest, now
            elif now - stable_since >= self.stable_window:
                return {"stable": True, "elapsed_ms": int((now - started) * 1000)}
            if now >= deadline:
                return {"stable": False, "elapsed_ms": int((now - started) * 1000)}
            time.sleep(min(self.interval, max(0, deadline - now)))


__all__ = ["ActionSettler"]
