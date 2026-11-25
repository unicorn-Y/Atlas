"""Bind SSH process control and output to host-supplied identities.

Two independent guarantees live here:

* :class:`ProcessOutputAccess` decides *who* may observe or control one
  managed remote process (authority + owning run/conversation).
* :class:`BoundedOutputBuffer` decides *how much* output is retained and how
  a paged read is served.  Retention is capped per stream so a chatty remote
  process cannot grow the follower's heap without bound; reads are chunked and
  the omitted prefix is reported instead of being silently reinterpreted.
"""
from __future__ import annotations

from dataclasses import dataclass

#: Retained bytes per stream for one managed SSH process.
DEFAULT_MAX_PROCESS_STREAM_BYTES = 4 * 1024 * 1024

#: Upper bound for one ``read``/``log`` response page.
MAX_OUTPUT_READ_BYTES = 1024 * 1024


@dataclass
class ProcessOutputAccess:
    authority_id: str
    owner_run_id: str | None
    conversation_id: str | None = None

    def handoff(
        self, *, authority_id: str, run_id: str | None, conversation_id: str | None,
    ) -> None:
        """Detach from the current run while keeping access inside its conversation."""
        if self.authority_id != authority_id:
            raise PermissionError("SSH process belongs to a different authority")
        if self.owner_run_id is None or self.owner_run_id != run_id:
            raise PermissionError("Only the owning run can hand off this SSH process")
        if not conversation_id or self.conversation_id != conversation_id:
            raise PermissionError("SSH handoff requires the owning conversation")
        self.owner_run_id = None

    def allows(
        self, *, authority_id: str, run_id: str | None, conversation_id: str | None = None,
    ) -> bool:
        if self.authority_id != authority_id:
            return False
        if self.owner_run_id is not None:
            return run_id == self.owner_run_id
        return self.conversation_id is not None and conversation_id == self.conversation_id


@dataclass(frozen=True)
class OutputChunk:
    """One bounded, paged view over a retained output stream."""

    text: str
    offset: int
    next_offset: int
    total_bytes: int
    omitted_bytes: int
    complete: bool


class BoundedOutputBuffer:
    """A byte stream that keeps at most ``limit`` trailing bytes.

    ``total_bytes`` counts everything ever appended, so a reader can tell how
    much of the stream was dropped from the front.  Reads never allocate more
    than :data:`MAX_OUTPUT_READ_BYTES` of text.
    """

    __slots__ = ("_data", "_limit", "total_bytes")

    def __init__(self, limit: int = DEFAULT_MAX_PROCESS_STREAM_BYTES) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("output buffer limit must be a positive integer")
        self._data = bytearray()
        self._limit = limit
        self.total_bytes = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def data(self) -> bytearray:
        """Retained bytes (oldest first); mutating it bypasses accounting."""
        return self._data

    @property
    def omitted_bytes(self) -> int:
        return max(0, self.total_bytes - len(self._data))

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, value: object) -> bool:
        return value in self._data

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self._data.extend(chunk)
        overflow = len(self._data) - self._limit
        if overflow > 0:
            del self._data[:overflow]

    def read(self, offset: int, limit: int, *, running: bool) -> OutputChunk:
        """Return at most ``limit`` bytes from ``offset`` (clamped to retention)."""
        if isinstance(offset, bool) or isinstance(limit, bool):
            raise ValueError("offset and limit must be integers")
        try:
            start = max(0, int(offset))
            requested = max(0, int(limit))
        except (TypeError, ValueError) as exc:
            raise ValueError("offset and limit must be integers") from exc
        requested = min(requested, MAX_OUTPUT_READ_BYTES)
        retained_start = self.omitted_bytes
        effective = max(start, retained_start)
        local_start = min(len(self._data), max(0, effective - retained_start))
        end = min(len(self._data), local_start + requested)
        next_offset = retained_start + end
        return OutputChunk(
            text=bytes(self._data[local_start:end]).decode("utf-8", "replace"),
            offset=effective,
            next_offset=next_offset,
            total_bytes=self.total_bytes,
            omitted_bytes=retained_start,
            complete=not running and next_offset >= self.total_bytes,
        )
