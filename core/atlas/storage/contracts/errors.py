"""Typed error family for the Atlas persistence contract boundary.

These exceptions are the only failures a store handle is allowed to raise through the
contract: backend-specific exceptions (``sqlite3.Error``, driver timeouts) are translated
into this family by the adapter, chaining the original as ``__cause__``. Expected negative
results (a lookup returning ``None``, an empty page) stay typed returns; raising here is
for exceptional conditions only.

``PersistenceError`` is the catchable root of the family and is never raised directly.
Every backend refusal a caller can act on is one of its subclasses, so a caller may catch
``PersistenceError`` to contain the whole family, or one subclass for a specific decision.
"""

from __future__ import annotations

from enum import Enum

__all__ = [
    "AdmissionConflict",
    "BackendUnavailable",
    "CapabilityUnsupported",
    "FenceStale",
    "InvalidParams",
    "LedgerNotFound",
    "PersistenceError",
    "ProofRejected",
    "StaleFenceKind",
    "StoreReplaced",
    "UnknownOutcomeBarrier",
]


class PersistenceError(Exception):
    """Catchable root of every error the persistence boundary may raise; never raised directly."""


class CapabilityUnsupported(PersistenceError):
    """The operation requires a capability this backend does not declare or this handle does not serve."""

    def __init__(self, capability: str) -> None:
        self.capability = capability
        super().__init__(f"store does not support capability {capability!r}")


class BackendUnavailable(PersistenceError):
    """The backing store cannot be reached, opened, or is otherwise unusable right now."""


class StoreReplaced(BackendUnavailable):
    """The physical store was replaced underneath a live handle; the handle is fenced and must be re-acquired."""


class LedgerNotFound(PersistenceError, LookupError):
    """An operation that requires an existing row addressed one that does not exist."""

    def __init__(self, entity: str, entity_id: str) -> None:
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(f"{entity} {entity_id!r} not found in store")


class InvalidParams(PersistenceError, ValueError):
    """A verb was called with an argument outside its contract (a non-integer fence, a bad sequence, ...)."""


class AdmissionConflict(PersistenceError):
    """A ledger write collided with concurrent durable state the verb's contract does not express as a typed loser."""

    def __init__(self, entity: str, entity_id: str, *, detail: str | None = None) -> None:
        self.entity = entity
        self.entity_id = entity_id
        self.detail = detail
        message = f"conflicting durable state on {entity} {entity_id!r}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


class ProofRejected(AdmissionConflict):
    """A possession proof (an adoption secret digest) did not match the stored evidence; nothing was written."""


class StaleFenceKind(Enum):
    """Which fence refused an authority operation; its value names the refusal."""

    STALE_EPOCH = "stale_epoch"
    STALE_GENERATION = "stale_generation"


class FenceStale(PersistenceError):
    """An authority operation carried an epoch or generation the ledger has moved past; no work was performed.

    ``kind`` discriminates the refused fence, and ``entity``/``entity_id`` name what the fence
    guards (a session, an admission, a worker execution).
    """

    def __init__(self, kind: StaleFenceKind, entity: str, entity_id: str) -> None:
        self.kind = kind
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(f"{kind.value} on {entity} {entity_id!r}")


class UnknownOutcomeBarrier(PersistenceError):
    """Started work whose outcome is unknown blocks this operation (fail-closed).

    The barrier clears only through an explicit resolution; it never clears by replaying the
    work, and no later admission or receipt may advance past it.
    """

    def __init__(self, entity: str, entity_id: str) -> None:
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(
            f"unknown outcome barrier on {entity} {entity_id!r}; resolve it explicitly before continuing"
        )