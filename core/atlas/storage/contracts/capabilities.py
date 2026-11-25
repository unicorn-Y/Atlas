"""Backend capability declaration for the Atlas persistence contract.

A backend advertises facts about itself; application code branches on these declared facts,
never on a backend's name. Each flag carries a behavioral floor defined by the owning
capability contract, not a promise of identical internals.

No defaults: every backend states its capabilities explicitly, so adding a flag cannot
silently grant it to a backend that never implemented the behavior.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["PersistenceCapabilities"]


@dataclass(frozen=True, slots=True)
class PersistenceCapabilities:
    """Declared facts about one persistence backend."""

    full_text_search: bool
    """The backend answers full-text queries through a real index, not only a substring scan."""

    substring_search: bool
    """The backend can find a literal substring inside stored text."""

    transactional_claims: bool
    """Claiming queued work is one atomic transition under a write lock; two claimers cannot both win."""

    cross_process: bool
    """Several processes may open the same store at once; writes from one are visible to the others."""

    remote: bool
    """The store is served over a network boundary rather than from the local filesystem."""

    reopen_durability: bool
    """Committed writes survive closing and reopening the backend over the same store."""

    authority_fences: bool
    """The backend enforces authority epoch and execution generation fences, refusing stale fences."""

    durable_admissions: bool
    """The backend persists the fail-closed admission lifecycle (admit, claim, settle, cancel,
    recover, resolve-unknown) with digest dedup, per-session FIFO and unknown-outcome barriers."""

    receipted_writes: bool
    """Composite mutations commit their retry receipt in the same atomic transition as the domain
    write; an exact duplicate replays its stored result instead of re-executing."""

    physical_admin: bool
    """The backend offers a physical admin capability (doctor, journal mode, backup/restore,
    index optimize, VACUUM). The first Atlas delivery stage declares it False: the admin module
    is a later capability pack, and the store handle's admin door answers
    ``CapabilityUnsupported`` until it exists."""

    def as_dict(self) -> dict[str, bool]:
        """The flags as a plain mapping (diagnostics and readiness payloads)."""
        return {name: bool(getattr(self, name)) for name in self.__dataclass_fields__}