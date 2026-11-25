"""The store scope: which Atlas store a handle is bound to, resolved once.

A backend opens one handle per scope (``AtlasSessionBackend.open(scope)``), and every
repository verb on that handle acts on the scope's store; no verb takes a scope. All paths
are resolved when the scope is built, so repointing a symlink on the given path afterwards
does not move a scope already built. The scope deliberately does not import Atlas config
machinery: callers that know a profile's home build the scope themselves, which keeps the
contract package free of configuration cycles.

Equality and hashing use the resolved database path only. ``name`` is a label: it never
selects storage and is not part of equality, so two scopes on one store with different
labels are the same scope.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["StoreScope", "canonical_store_key", "resolve_store_path"]

#: The database file name Atlas uses inside a home directory.
DEFAULT_DB_FILENAME = "state.db"


def resolve_store_path(path: Path | str) -> Path:
    """Resolve *path* to an absolute path, expanding ``~``; a path not on disk yet still resolves."""
    expanded = Path(path).expanduser()
    try:
        return expanded.resolve(strict=False)
    except OSError:  # pragma: no cover - resolve(strict=False) rarely fails; be lenient anyway
        return Path(os.path.abspath(os.fspath(expanded)))


def canonical_store_key(path: Path | str) -> str:
    """The canonical identity of a store path: resolved and normalized for the platform's case rules."""
    return os.path.normcase(str(resolve_store_path(path)))


@dataclass(frozen=True, slots=True, eq=False)
class StoreScope:
    """The Atlas store a handle is bound to: its resolved home, database path, and a label.

    ``db_path`` defaults to ``<home_dir>/state.db``. The profile label ``name`` is required
    (an empty label would make diagnostics unusable) but is not part of equality.
    """

    home_dir: Path
    name: str = field(compare=False)
    db_path: Path | None = None
    _key: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not str(self.home_dir):
            raise ValueError("StoreScope.home_dir must be non-empty")
        if not self.name:
            raise ValueError("StoreScope.name must be non-empty")
        home = resolve_store_path(self.home_dir)
        db_path = resolve_store_path(self.db_path if self.db_path is not None else home / DEFAULT_DB_FILENAME)
        object.__setattr__(self, "home_dir", home)
        object.__setattr__(self, "db_path", db_path)
        object.__setattr__(self, "_key", os.path.normcase(str(db_path)))

    @property
    def store_key(self) -> str:
        """The canonical database-path key this scope is identified by."""
        return self._key

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, StoreScope):
            return NotImplemented
        return self._key == other._key

    def __hash__(self) -> int:
        return hash(self._key)