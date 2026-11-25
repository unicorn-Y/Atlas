"""Bounded, offset-addressable output logs for background processes.

stdout and stderr each own a file plus an *absolute* byte cursor.  When a log
grows past its cap the oldest bytes are dropped from the file, but the cursor
stays monotonic: readers ask for ``offset`` in the same coordinate system (the
record's ``total_bytes``), and :class:`OutputLog` reports how much of the prefix
was dropped so a caller can tell "nothing new" from "that page is gone".

Offsets are durable: a checkpoint stores ``dropped_prefix`` and ``total_bytes``,
so a record restored in another process keeps reading from the same position.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

__all__ = ["DEFAULT_MAX_LOG_BYTES", "OutputChunk", "OutputLog"]

DEFAULT_MAX_LOG_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class OutputChunk:
    """One offset read of a stream log."""

    stream: str
    offset: int
    next_offset: int
    data: bytes
    total_bytes: int
    dropped_prefix: int
    eof: bool

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


class OutputLog:
    """One stream's append-only file with a bounded size and absolute offsets."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        stream: str = "stdout",
        max_bytes: int | None = DEFAULT_MAX_LOG_BYTES,
        dropped_prefix: int = 0,
        total_bytes: int | None = None,
    ) -> None:
        self.path = Path(path)
        self.stream = stream
        self.max_bytes = None if max_bytes is None or max_bytes <= 0 else int(max_bytes)
        self._lock = threading.Lock()
        self._dropped = max(0, int(dropped_prefix))
        try:
            size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            size = 0
        self._size = size
        self._total = max(int(total_bytes) if total_bytes is not None else 0, self._dropped + size)
        self._dropped = self._total - size

    @property
    def total_bytes(self) -> int:
        """Absolute number of bytes ever appended to this stream."""
        with self._lock:
            return self._total

    @property
    def dropped_prefix(self) -> int:
        """Absolute offset of the oldest byte still on disk."""
        with self._lock:
            return self._dropped

    @property
    def size(self) -> int:
        with self._lock:
            return self._size

    def append(self, data: bytes) -> int:
        """Append raw bytes and return the new absolute end offset."""
        if not data:
            with self._lock:
                return self._total
        chunk = bytes(data)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.max_bytes is not None and self._size + len(chunk) > self.max_bytes:
                excess = self._size + len(chunk) - self.max_bytes
                drop_existing = min(excess, self._size)
                existing = self._read_local(0, self._size)
                keep_existing = existing[drop_existing:]
                keep_chunk = chunk[excess - drop_existing:]
                with open(self.path, "wb") as stream:
                    stream.write(keep_existing + keep_chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._dropped += excess
                self._size = len(keep_existing) + len(keep_chunk)
                self._total += len(chunk)
                return self._total
            with open(self.path, "ab") as stream:
                stream.write(chunk)
                stream.flush()
            self._size += len(chunk)
            self._total += len(chunk)
            return self._total

    def _read_local(self, start: int, limit: int | None) -> bytes:
        try:
            with open(self.path, "rb") as stream:
                stream.seek(max(0, start))
                return stream.read() if limit is None else stream.read(limit)
        except FileNotFoundError:
            return b""

    def read(self, offset: int = 0, limit: int = 4096) -> OutputChunk:
        """Read ``limit`` bytes at absolute ``offset``; a dropped page clamps forward."""
        try:
            requested = max(0, int(offset))
        except (TypeError, ValueError):
            raise ValueError("offset must be an integer byte position") from None
        if limit is None or int(limit) <= 0:
            raise ValueError("limit must be a positive byte count")
        with self._lock:
            total, dropped, size = self._total, self._dropped, self._size
        start = max(requested, dropped)
        data = self._read_local(start - dropped, int(limit))
        next_offset = start + len(data)
        return OutputChunk(
            stream=self.stream,
            offset=requested,
            next_offset=next_offset,
            data=data,
            total_bytes=total,
            dropped_prefix=dropped,
            eof=next_offset >= total and next_offset >= dropped + size,
        )

    def tail(self, limit: int = 4096) -> bytes:
        """The last ``limit`` bytes still on disk."""
        if limit is None or int(limit) <= 0:
            return b""
        with self._lock:
            size = self._size
        start = max(0, size - int(limit))
        return self._read_local(start, int(limit))

    def tail_text(self, limit: int = 4096) -> str:
        return self.tail(limit).decode("utf-8", errors="replace")
