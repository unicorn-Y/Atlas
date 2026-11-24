"""Session-scoped file observation policy (DSH ``fs-observation-policy``).

Every authoritative read or mutation records a *version token* for the file:
high-resolution ``mtime`` (nanoseconds), size, inode and a content hash.  A later
write, append, edit or patch compares the live token with the recorded one and
refuses a **stale** overwrite, so an external editor, a second agent or a build
step cannot be silently clobbered.  The refusal message tells the model to
re-read the file first.

Design notes:

* Tokens are compared as complete values.  ``mtime_ns`` alone is not enough:
  two writes inside the same filesystem timestamp tick keep the mtime while the
  bytes change, which is exactly the race the hash is here to catch.
* The in-memory store is per :class:`ObservationPolicy` instance (one execution
  runtime); a session id routes to the durable SessionDB store already used by
  ``atlas.engine.session_sync``, so an observation survives a process restart.
* Absence is itself an observation: a confirmed-absent token distinguishes "I
  read this path and it did not exist" from "I never looked", which is what lets
  a guarded create proceed while a guarded overwrite still demands a read.
"""

from __future__ import annotations

import hashlib
import os
import stat as stat_module
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "FS_NOT_OBSERVED",
    "FS_STALE_VERSION",
    "FileVersion",
    "MemoryObservationStore",
    "NotObservedError",
    "ObservationError",
    "ObservationPolicy",
    "SessionObservationStore",
    "StaleObservationError",
    "file_version",
]

FS_NOT_OBSERVED = "FS_NOT_OBSERVED"
FS_STALE_VERSION = "FS_STALE_VERSION"

_HASH_CHUNK_BYTES = 1024 * 1024


class ObservationError(RuntimeError):
    """Base class for observation-policy refusals."""

    code = FS_NOT_OBSERVED


class NotObservedError(ObservationError):
    """A mutation was attempted without a prior authoritative read."""

    code = FS_NOT_OBSERVED


class StaleObservationError(ObservationError):
    """The file changed after the recorded observation (stale read)."""

    code = FS_STALE_VERSION


@dataclass(frozen=True)
class FileVersion:
    """One authoritative observation of a path.

    ``version`` is the compact freshness token (DSH ``FsVersion`` analogue);
    ``as_dict`` is the persisted form kept byte-compatible with the previous
    ``LocalExecutionRuntime._file_version`` payload.
    """

    exists: bool
    is_file: bool = False
    mtime_ns: int = 0
    size: int = 0
    inode: int = 0
    sha256: str = ""

    @property
    def version(self) -> str:
        if not self.exists:
            return "absent"
        kind = "file" if self.is_file else "other"
        return f"{kind}:{self.mtime_ns}:{self.size}:{self.inode}:{self.sha256}"

    def as_dict(self) -> dict[str, Any]:
        """The JSON-serializable token persisted by the session store."""
        if not self.exists:
            return {"exists": False}
        payload: dict[str, Any] = {
            "exists": True,
            "is_file": self.is_file,
            "mtime_ns": self.mtime_ns,
            "size": self.size,
            "inode": self.inode,
        }
        if self.is_file:
            payload["sha256"] = self.sha256
        return payload

    @classmethod
    def from_value(cls, value: FileVersion | Mapping[str, Any]) -> FileVersion:
        """Normalize a version token or its persisted mapping form."""
        if isinstance(value, cls):
            return value
        return cls(
            exists=bool(value.get("exists")),
            is_file=bool(value.get("is_file")),
            mtime_ns=int(value.get("mtime_ns") or 0),
            size=int(value.get("size") or 0),
            inode=int(value.get("inode") or 0),
            sha256=str(value.get("sha256") or ""),
        )


ABSENT = FileVersion(False)


def file_version(path: str | os.PathLike[str]) -> FileVersion:
    """Read the live version token of *path*, including a stable content hash.

    A file that mutates while it is being hashed is retried once; a second
    change raises :class:`StaleObservationError` instead of returning a token
    that describes neither the before nor the after state.
    """
    target = Path(path)
    for attempt in range(2):
        try:
            before = target.stat()
        except FileNotFoundError:
            return ABSENT
        except (NotADirectoryError,):
            return ABSENT
        if not stat_module.S_ISREG(before.st_mode):
            return FileVersion(
                exists=True,
                is_file=False,
                mtime_ns=int(before.st_mtime_ns),
                size=int(before.st_size),
                inode=int(getattr(before, "st_ino", 0) or 0),
            )
        digest = hashlib.sha256()
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            for chunk in iter(lambda: stream.read(_HASH_CHUNK_BYTES), b""):
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        signature = (after.st_mtime_ns, after.st_size)
        if (opened.st_mtime_ns, opened.st_size) == signature:
            return FileVersion(
                exists=True,
                is_file=True,
                mtime_ns=int(after.st_mtime_ns),
                size=int(after.st_size),
                inode=int(getattr(after, "st_ino", 0) or 0),
                sha256=digest.hexdigest(),
            )
        if attempt == 1:
            raise StaleObservationError(f"File changed while being observed: {target}")
    raise StaleObservationError(f"File changed while being observed: {target}")  # pragma: no cover


class MemoryObservationStore:
    """In-process observation rows keyed by ``(session_id, path)``."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], FileVersion] = {}

    def get(self, session_id: str, path: str) -> FileVersion | None:
        return self._rows.get((session_id, path))

    def put(self, session_id: str, path: str, version: FileVersion) -> None:
        self._rows[(session_id, path)] = version

    def clear(self, session_id: str | None = None) -> None:
        if session_id is None:
            self._rows.clear()
            return
        for key in [item for item in self._rows if item[0] == session_id]:
            self._rows.pop(key, None)


class SessionObservationStore:
    """Durable observation rows in the SessionDB used by the session sync layer."""

    def __init__(self, home: str | Path | None = None) -> None:
        self._home = home

    def _store_home(self) -> Path:
        if self._home is not None:
            return Path(self._home)
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT) / "engine"

    def get(self, session_id: str, path: str) -> FileVersion | None:
        from atlas.engine.session_sync import get_file_observation

        raw = get_file_observation(self._store_home(), session_id, path)
        return None if raw is None else FileVersion.from_value(raw)

    def put(self, session_id: str, path: str, version: FileVersion) -> None:
        from atlas.engine.session_sync import record_file_observation

        record_file_observation(self._store_home(), session_id, path, version.as_dict())


class ObservationPolicy:
    """Record, read and enforce per-session file observations.

    One instance belongs to one execution runtime.  Session-scoped calls route
    to the durable store; calls without a session stay in memory (the old
    ``_session_reads`` behaviour) and never persist.
    """

    def __init__(
        self,
        *,
        memory: MemoryObservationStore | None = None,
        session_home: str | Path | None = None,
    ) -> None:
        self._memory = memory or MemoryObservationStore()
        self._session_home = session_home

    def _session_store(self) -> SessionObservationStore:
        return SessionObservationStore(self._session_home)

    def record(
        self,
        session_id: str,
        path: str | os.PathLike[str],
        version: FileVersion | Mapping[str, Any],
    ) -> FileVersion:
        """Record *version* as the authoritative observation for this session/path."""
        token = FileVersion.from_value(version)
        key = str(path)
        if session_id:
            self._session_store().put(session_id, key, token)
        else:
            self._memory.put("", key, token)
        return token

    def get(
        self, session_id: str, path: str | os.PathLike[str],
    ) -> FileVersion | None:
        """The recorded observation, or ``None`` when this session never looked."""
        key = str(path)
        if session_id:
            return self._session_store().get(session_id, key)
        return self._memory.get("", key)

    def clear(self, session_id: str | None = None) -> None:
        """Drop in-memory rows (disposal / test isolation)."""
        self._memory.clear(session_id)

    def require_current(
        self,
        session_id: str,
        path: str | os.PathLike[str],
        *,
        allow_unobserved_create: bool = False,
        operation: str = "edit",
    ) -> FileVersion:
        """The live token if it matches the recorded observation.

        :raises NotObservedError: no prior read, unless the caller allows an
            unobserved *absent* target (a guarded create).
        :raises StaleObservationError: the live token differs from the record.
        """
        target = str(path)
        observed = self.get(session_id, target)
        current = file_version(target)
        if observed is None:
            if allow_unobserved_create and not current.exists:
                return current
            raise NotObservedError(
                f"read the file first with local_file action=read ({target})"
            )
        if observed != current:
            raise StaleObservationError(
                f"File changed since this session observed it: {target}"
            )
        return current

    def require_not_stale(
        self, session_id: str, path: str | os.PathLike[str],
    ) -> FileVersion:
        """Live token, refusing only a *recorded* observation that no longer matches.

        Used by patch operations, whose historical contract allows an unread
        file but must never overwrite a file this session observed earlier.
        """
        target = str(path)
        current = file_version(target)
        observed = self.get(session_id, target)
        if observed is not None and observed != current:
            raise StaleObservationError(
                f"File changed since this session observed it: {target}"
            )
        return current

    def write_intent(self, session_id: str, path: str | os.PathLike[str]) -> str:
        """DSH-style write intent: ``create`` for unseen/absent, else ``replace``."""
        observed = self.get(session_id, path)
        return "replace" if observed is not None and observed.exists else "create"
