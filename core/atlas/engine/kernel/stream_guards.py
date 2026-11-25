"""Small streaming safety primitives: repetition, empty completion, think scrubbing and writer fence."""

from __future__ import annotations
import asyncio
import re
import threading
from contextlib import contextmanager
from atlas.engine.kernel.awake_clock import awake_seconds, wait_first_awake


class RepetitionGuard:
    def __init__(self, max_repeats: int = 8):
        self.max_repeats = max(2, max_repeats)
        self._last = ""
        self._count = 0
        self._recent = ""

    def observe(self, text: str) -> bool:
        key = text.strip()
        if not key:
            return False
        self._count = self._count + 1 if key == self._last else 1
        self._last = key
        if self._count >= (min(self.max_repeats, 2) if len(key) >= 32 else self.max_repeats):
            return True
        self._recent = (self._recent + text)[-2048:]
        # Detect a repeating phrase across provider chunk boundaries.
        for size in (32, 64, 128, 256):
            if len(self._recent) >= size * 4 and self._recent.endswith(self._recent[-size:] * 4):
                return True
        return False


class StreamLifetime:
    def __init__(self, seconds: float):
        self.seconds = max(0.0, float(seconds))
        self.started = awake_seconds()

    def remaining(self) -> float:
        if not self.seconds:
            return float("inf")
        return max(0.0, self.seconds - (awake_seconds() - self.started))

    def exceeded(self) -> bool:
        return self.remaining() <= 0

    async def wait(self, awaitable):
        if not self.seconds:
            return await awaitable
        task = asyncio.ensure_future(awaitable)
        try:
            done, _ = await wait_first_awake(awaitables=[task], timeout=self.remaining())
            if task in done:
                return task.result()
            raise TimeoutError(f"stream exceeded {self.seconds:g}s awake lifetime")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def empty_output_attempts_gate(text: str | None, attempts: int, max_attempts: int = 2) -> bool:
    return not (text or "").strip() and attempts < max_attempts


def empty_response_needs_recovery(text: str | None) -> bool:
    return not (text or "").strip()


class ThinkScrubber:
    """Discard reasoning tags and enclosed content across arbitrary chunk boundaries."""

    _tags = ("think", "thinking", "reasoning", "thought", "mm:think")
    _tag = re.compile(r"</?(?:think(?:ing)?|reasoning|thought|mm:think)\s*>", re.IGNORECASE)
    _prefixes = tuple(f"{prefix}{name}" for name in _tags for prefix in ("<", "</"))

    def __init__(self):
        self._pending = ""
        self._depth = 0

    def feed(self, chunk: str) -> str:
        data = self._pending + chunk
        self._pending = ""
        visible: list[str] = []
        cursor = 0
        for tag in self._tag.finditer(data):
            if not self._depth:
                visible.append(data[cursor : tag.start()])
            if tag.group().startswith("</"):
                self._depth = max(0, self._depth - 1)
            else:
                self._depth += 1
            cursor = tag.end()
        tail = data[cursor:]
        tag_at = tail.rfind("<")
        if tag_at >= 0:
            candidate = tail[tag_at:].lower().rstrip()
            if (
                any(prefix.startswith(candidate) for prefix in self._prefixes)
                and len(tail) - tag_at <= 64
            ):
                self._pending = tail[tag_at:]
                tail = tail[:tag_at]
        if not self._depth:
            visible.append(tail)
        return "".join(visible)

    def flush(self) -> str:
        tail = "" if self._depth else self._pending
        self._depth = 0
        self._pending = ""
        return tail


class SingleWriter:
    def __init__(self):
        self._lock = threading.Lock()
        self._owner = None

    def acquire(self, owner: object) -> bool:
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = owner
            return True

    def release(self, owner: object) -> bool:
        with self._lock:
            if self._owner is not owner:
                return False
            self._owner = None
            return True

    @contextmanager
    def claim(self, owner: object):
        if not self.acquire(owner):
            raise RuntimeError("The model stream already has a writer")
        try:
            yield
        finally:
            self.release(owner)


async def wait_task_or_cancel(
    task: asyncio.Task, cancel_event: asyncio.Event | None, timeout: float | None = None
) -> bool:
    """Return True when task completed; cancel task on user/event cancellation or timeout."""
    if task.done():
        return True
    waiters = {task}
    cancel_task = None
    if cancel_event is not None:
        if cancel_event.is_set():
            task.cancel()
            return False
        cancel_task = asyncio.create_task(cancel_event.wait())
        waiters.add(cancel_task)
    try:
        done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return True
        task.cancel()
        return False
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)
