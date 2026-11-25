"""Store health as the contract sees it: a small, read-only report.

The report is sourced from the existing Atlas health latch
(``atlas.engine.state.atlas_state_health.storage_state`` / ``storage_corrupt_reason``) plus
which of this handle's repositories are actually wired. It creates no storage and never
writes: a health read must not open, create, migrate or repair a store.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

__all__ = ["StorageHealth", "StorageHealthReport", "StorageState"]


class StorageState(Enum):
    """The store's health state as Atlas already latches it in-process."""

    OK = "ok"
    CORRUPT = "corrupt"


@dataclass(frozen=True, slots=True)
class StorageHealthReport:
    """One readiness-style report of a store handle.

    ``detail`` is ``None`` when healthy, the latched corruption reason when corrupt, or a
    short diagnostic when the health source itself could not be read.
    """

    state: StorageState
    detail: str | None
    repositories: tuple[str, ...]
    db_path: str

    @property
    def healthy(self) -> bool:
        """Whether the store is not latched corrupt."""
        return self.state is StorageState.OK

    def as_dict(self) -> dict[str, object]:
        """The report as a plain mapping for readiness payloads."""
        return {
            "state": self.state.value,
            "detail": self.detail,
            "repositories": list(self.repositories),
            "db_path": self.db_path,
        }


@runtime_checkable
class StorageHealth(Protocol):
    """A store handle's health source: one report, no store mutation."""

    def report(self) -> StorageHealthReport:
        """The current report of the handle's store."""
        ...