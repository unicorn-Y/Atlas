"""Exact, zero-gap watermark accounting for in-place compaction archives.

A compaction archives the history it summarized. The durable commit takes a
``boundary_watermark`` and soft-archives active rows at or below it, cloning
anything above it. Using the *current maximum row id* as that boundary is the
classic gap: a row appended after the compressor took its snapshot (another
surface, a queued turn) is at or below the watermark yet was never held, so it
is archived unseen and disappears from the model's history.

This module derives the boundary from the rows the compressor actually held —
the newest positive ``_row_id`` in its snapshot, including rows folded into a
merged dict (``_absorbed_row_ids``) — and can prove the resulting coverage has
no gap: every active row at or below the boundary is covered, and no covered
row sits above it. It builds on the live exact-coverage helpers in
:mod:`atlas.engine.agent.conversation_compression_archive` rather than
re-implementing the repair/merge bookkeeping.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from atlas.engine.agent.conversation_compression_archive import (
    ABSORBED_ROW_IDS,
    held_archive_coverage,
)


@dataclass(frozen=True, slots=True)
class ArchiveWatermark:
    """Boundary derived from the held snapshot, plus its exact-coverage proof set."""

    boundary_watermark: int
    lease_watermark: int
    covered_ids: tuple[int, ...]
    unresolved_count: int
    exact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "boundary_watermark": self.boundary_watermark,
            "lease_watermark": self.lease_watermark,
            "covered_ids": list(self.covered_ids),
            "unresolved_count": self.unresolved_count,
            "exact": self.exact,
        }


@dataclass(frozen=True, slots=True)
class GapReport:
    """Proof (or counter-example) that an archive covers a contiguous held prefix."""

    watermark: int
    missing: tuple[int, ...]
    beyond: tuple[int, ...]

    @property
    def zero_gap(self) -> bool:
        return not self.missing and not self.beyond

    def to_dict(self) -> dict[str, Any]:
        return {
            "watermark": self.watermark,
            "missing": list(self.missing),
            "beyond": list(self.beyond),
            "zero_gap": self.zero_gap,
        }


def _positive_id(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def held_row_ids(messages: Sequence[Any] | None) -> list[int]:
    """Every durable row id the snapshot names, including absorbed/merged rows."""
    covered: list[int] = []
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        row_id = _positive_id(message.get("_row_id"))
        if row_id is not None:
            covered.append(row_id)
        for absorbed in message.get(ABSORBED_ROW_IDS) or ():
            absorbed_id = _positive_id(absorbed)
            if absorbed_id is not None:
                covered.append(absorbed_id)
    return list(dict.fromkeys(covered))


def exact_boundary_watermark(
    messages: Sequence[Any] | None,
    *,
    fallback: int = 0,
    session_db: Any = None,
    session_id: str = "",
) -> int:
    """Newest row id the compressor actually held; *fallback* when the snapshot is id-less.

    With a live ``session_db`` the newest held row must still be active: when
    another compaction already archived it, this snapshot can no longer prove a
    boundary and the caller should keep its lease watermark instead (returning
    *fallback*).
    """
    covered = held_row_ids(messages)
    if not covered:
        return max(0, int(fallback))
    boundary = max(covered)
    role_of = getattr(session_db, "get_message_role", None)
    if session_db is not None and callable(role_of) and role_of(session_id, boundary) is None:
        return max(0, int(fallback))
    return boundary


def boundary_watermark_from_held(
    messages: Sequence[Any] | None,
    *,
    lease_watermark: int = 0,
    session_db: Any = None,
    session_id: str = "",
) -> ArchiveWatermark:
    """Full boundary record: exact held boundary, fallback lease value, coverage set."""
    covered, unresolved = held_archive_coverage(messages)
    boundary = exact_boundary_watermark(
        messages, fallback=0, session_db=session_db, session_id=session_id,
    )
    exact = bool(covered) and boundary > 0
    return ArchiveWatermark(
        boundary_watermark=boundary if exact else max(0, int(lease_watermark)),
        lease_watermark=max(0, int(lease_watermark)),
        covered_ids=tuple(covered),
        unresolved_count=len(unresolved),
        exact=exact,
    )


def archive_watermark(
    messages: Sequence[Any] | None,
    *,
    lease_watermark: int = 0,
    session_db: Any = None,
    session_id: str = "",
) -> ArchiveWatermark:
    """Public alias for :func:`boundary_watermark_from_held` (stable API)."""
    return boundary_watermark_from_held(
        messages, lease_watermark=lease_watermark,
        session_db=session_db, session_id=session_id,
    )


def verify_zero_gap(
    active_ids: Sequence[int],
    covered_ids: Sequence[int],
    watermark: int,
) -> GapReport:
    """Prove an archive of *covered_ids* at *watermark* leaves no unseen active row.

    ``missing``: active rows at or below the watermark that the snapshot did not
    cover (they would be archived unseen). ``beyond``: covered rows above the
    watermark (the summary boundary would not represent them). Both empty means
    the archived set is exactly the held prefix ``(0, watermark]``.
    """
    boundary = max(0, int(watermark))
    active = {int(value) for value in active_ids if _positive_id(value) is not None}
    covered = {int(value) for value in covered_ids if _positive_id(value) is not None}
    missing = tuple(sorted(row_id for row_id in active if row_id <= boundary and row_id not in covered))
    beyond = tuple(sorted(row_id for row_id in covered if row_id > boundary))
    return GapReport(watermark=boundary, missing=missing, beyond=beyond)


def verify_session_zero_gap(
    session_db: Any,
    session_id: str,
    covered_ids: Sequence[int],
    watermark: int,
) -> GapReport:
    """Convenience: read active row ids from the session and verify the coverage."""
    reader = getattr(session_db, "get_active_message_ids", None)
    active = reader(session_id) if callable(reader) else []
    return verify_zero_gap(active, covered_ids, watermark)


__all__ = [
    "ArchiveWatermark",
    "GapReport",
    "archive_watermark",
    "boundary_watermark_from_held",
    "exact_boundary_watermark",
    "held_row_ids",
    "verify_session_zero_gap",
    "verify_zero_gap",
]
