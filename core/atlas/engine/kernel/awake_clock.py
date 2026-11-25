"""Sleep-aware timing using QueryUnbiasedInterruptTime on Windows."""

from __future__ import annotations

import asyncio
import ctypes
import math
import os
import time
from collections.abc import Callable, Iterable
from typing import Any


def _load_windows_clock() -> Callable[[], float] | None:
    try:
        query = ctypes.WinDLL("kernel32", use_last_error=True).QueryUnbiasedInterruptTime
    except (AttributeError, OSError):
        return None
    query.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
    query.restype = ctypes.c_int

    def seconds() -> float:
        value = ctypes.c_ulonglong()
        if not query(ctypes.byref(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        return value.value / 10_000_000.0

    return seconds


_windows_clock = _load_windows_clock() if os.name == "nt" else None


def awake_seconds() -> float:
    if _windows_clock is not None:
        try:
            return _windows_clock()
        except OSError:
            pass
    return time.monotonic()


class SleepWatch:
    """Measure elapsed suspend time since the last sample using two clocks."""

    def __init__(
        self,
        *,
        awake: Callable[[], float] = awake_seconds,
        elapsed: Callable[[], float] = time.time,
    ):
        self._awake = awake
        self._elapsed = elapsed
        self._sample = (awake(), elapsed())

    def slept(self) -> float:
        previous_awake, previous_elapsed = self._sample
        self._sample = (self._awake(), self._elapsed())
        now_awake, now_elapsed = self._sample
        return max(0.0, (now_elapsed - previous_elapsed) - (now_awake - previous_awake))


async def wait_first_awake(*, awaitables: Iterable[asyncio.Future], timeout: float | None = None):
    """Return (done, pending) without cancelling borrowed tasks."""
    tasks = set(awaitables)
    if not tasks:
        return set(), set()
    deadline = None if timeout is None else awake_seconds() + max(0, timeout)
    while True:
        remaining = None if deadline is None else max(0.0, deadline - awake_seconds())
        done, pending = await asyncio.wait(
            tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
        if done or (deadline is not None and awake_seconds() >= deadline):
            return done, pending


_FAMILIES = {
    600: (
        "gpt-5.6",
        "gpt-6",
        "nemotron-3-ultra",
        "nemotron-3-super",
        "nemotron-3.5-super-vl",
        "deepseek",
        "o1",
        "o3",
        "claude-fable",
        "claude-mythos",
        "gemini-4",
    ),
    300: (
        "nemotron-3-nano",
        "nemotron-3.5-lightning",
        "qwen",
        "qwq",
        "o3-mini",
        "o4-mini",
        "grok-4-fast-reasoning",
        "grok-4.20-reasoning",
        "grok-4.5",
        "grok-4.6",
        "minimax",
        "inkling",
    ),
    240: ("claude-opus-4", "claude-opus-5"),
    180: (
        "qwen3",
        "claude-sonnet-4.5",
        "claude-sonnet-4.6",
        "claude-sonnet-5",
        "grok-4-fast-non-reasoning",
    ),
}
_FLOORS = sorted(
    ((family, float(floor)) for floor, families in _FAMILIES.items() for family in families),
    key=lambda item: len(item[0]),
    reverse=True,
)


def reasoning_stale_timeout_floor(model: str | None) -> float | None:
    slug = (model or "").strip().lower().rsplit("/", 1)[-1]
    return next(
        (
            floor
            for family, floor in _FLOORS
            if slug == family or (slug.startswith(family) and slug[len(family)] in "-._:")
        ),
        None,
    )


def effective_stale_timeout(
    model: str | None, configured: float | None, *, explicit: bool = False
) -> float | None:
    floor = reasoning_stale_timeout_floor(model)
    if configured is None:
        return floor
    if explicit or floor is None:
        return configured
    return max(configured, floor)


def _positive_seconds(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def stream_timeouts(route: Any, defaults: tuple[float, float]):
    """Resolve awake deadlines and keep the default transport read backstop above them."""
    import httpx

    from atlas.config import get_config
    from atlas.models.router import _provider_timeout

    rows = get_config().get("models.provider_timeouts", {})
    provider = str(getattr(route, "provider", None) or "default").lower()
    provider_settings = rows.get(provider, {}) if isinstance(rows, dict) else {}
    explicit_read = (
        _positive_seconds(provider_settings.get("read"))
        if isinstance(provider_settings, dict)
        else None
    )
    slug = route.wire_model or route.model
    first_explicit = _positive_seconds(os.environ.get("ATLAS_MODEL_FIRST_CHUNK_TIMEOUT"))
    idle_explicit = _positive_seconds(os.environ.get("ATLAS_MODEL_STREAM_IDLE_TIMEOUT"))
    first = first_explicit or effective_stale_timeout(slug, defaults[0])
    idle = idle_explicit or effective_stale_timeout(slug, defaults[1])
    wire = _provider_timeout(route, streaming=True)
    read = wire.read if explicit_read else max(wire.read or 0.0, first, idle)
    return (
        first,
        idle,
        httpx.Timeout(connect=wire.connect, read=read, write=wire.write, pool=wire.pool),
    )
