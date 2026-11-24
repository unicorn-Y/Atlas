"""SQLite persistence for the per-conversation deliverable index.

The constructor is deliberately inert: no directory is created and no DDL is
run until the first operation. Every operation uses a fresh connection and a
short transaction, matching ``atlas.diagnostic_store``.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.config import get_config

_COLUMNS = (
    "deliverable_id",
    "conversation_id",
    "run_id",
    "path",
    "title",
    "summary",
    "kind",
    "mime",
    "size",
    "sha256",
    "source_tool",
    "presented",
    "exists_on_disk",
    "created_at",
    "updated_at",
)
_UPDATE_COLUMNS = tuple(
    name for name in _COLUMNS if name not in {"deliverable_id", "created_at"}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliverables (
    deliverable_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'other',
    mime TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER,
    sha256 TEXT NOT NULL DEFAULT '',
    source_tool TEXT NOT NULL DEFAULT '',
    presented INTEGER NOT NULL DEFAULT 0,
    exists_on_disk INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_INSERT_SQL = (
    f"INSERT INTO deliverables ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)}) "
    "ON CONFLICT(deliverable_id) DO UPDATE SET "
    + ", ".join(f"{name}=excluded.{name}" for name in _UPDATE_COLUMNS)
    + ", created_at=CASE WHEN deliverables.created_at <> '' "
    "THEN deliverables.created_at ELSE excluded.created_at END"
)


def _default_path() -> Path:
    """Return the configured database path with the deliverables file name."""
    return get_config().db_path.with_name("deliverables.db")


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class DeliverableStore:
    """Durable deliverable rows keyed by a deterministic ``deliverable_id``."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else _default_path()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(_SCHEMA)
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_deliverables_conversation "
            "ON deliverables(conversation_id)"
        )
        db.commit()
        return db

    def upsert(self, record: dict[str, Any]) -> dict[str, Any]:
        """Insert or replace one row, preserving its original ``created_at``."""
        deliverable_id = str(record.get("deliverable_id") or "").strip()
        conversation_id = str(record.get("conversation_id") or "").strip()
        if not deliverable_id or not conversation_id:
            raise ValueError("deliverable_id and conversation_id are required")
        now = _stamp()
        values = (
            deliverable_id,
            conversation_id,
            str(record.get("run_id") or ""),
            str(record.get("path") or ""),
            str(record.get("title") or ""),
            str(record.get("summary") or ""),
            str(record.get("kind") or "other"),
            str(record.get("mime") or "application/octet-stream"),
            _int_or_none(record.get("size")),
            str(record.get("sha256") or ""),
            str(record.get("source_tool") or ""),
            1 if record.get("presented") else 0,
            1 if record.get("exists_on_disk") else 0,
            str(record.get("created_at") or now),
            str(record.get("updated_at") or now),
        )
        with closing(self._connect()) as db, db:
            db.execute(_INSERT_SQL, values)
            row = db.execute(
                "SELECT * FROM deliverables WHERE deliverable_id=?", (deliverable_id,)
            ).fetchone()
        if row is None:  # pragma: no cover - an upsert always leaves a row
            raise sqlite3.DatabaseError("deliverable vanished after upsert")
        return dict(row)

    def get(self, deliverable_id: str) -> dict[str, Any] | None:
        key = str(deliverable_id or "").strip()
        if not key:
            return None
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM deliverables WHERE deliverable_id=?", (key,)
            ).fetchone()
        return dict(row) if row is not None else None

    def list_for_conversation(self, conversation_id: str) -> list[dict[str, Any]]:
        key = str(conversation_id or "").strip()
        if not key:
            return []
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT * FROM deliverables WHERE conversation_id=? "
                "ORDER BY updated_at DESC, deliverable_id ASC",
                (key,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete(self, deliverable_id: str) -> bool:
        key = str(deliverable_id or "").strip()
        if not key:
            return False
        with closing(self._connect()) as db, db:
            deleted = db.execute(
                "DELETE FROM deliverables WHERE deliverable_id=?", (key,)
            ).rowcount
        return deleted > 0

    def find_by_path(self, conversation_id: str, path: str) -> dict[str, Any] | None:
        """Find a row for an already-normalized absolute path.

        Windows filesystems are case-insensitive, so a case-only variant is
        treated as the same file. The stored path and id are left untouched.
        """
        conversation = str(conversation_id or "").strip()
        needle = str(path or "").strip()
        if not conversation or not needle:
            return None
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT * FROM deliverables WHERE conversation_id=? AND path=?",
                (conversation, needle),
            ).fetchone()
            if row is None and os.name == "nt":
                wanted = os.path.normcase(needle)
                rows = db.execute(
                    "SELECT * FROM deliverables WHERE conversation_id=?",
                    (conversation,),
                ).fetchall()
                for candidate in rows:
                    if os.path.normcase(str(candidate["path"])) == wanted:
                        row = candidate
                        break
        return dict(row) if row is not None else None

    def close(self) -> None:
        """Release the store.

        Connections are per-operation, so there is no long-lived handle to
        release; the method exists for lifecycle symmetry with the registry.
        """
