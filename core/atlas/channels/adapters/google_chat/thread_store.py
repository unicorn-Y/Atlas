"""Persistent ``(space, thread)`` inbound counters for Google Chat.

Google Chat auto-creates a thread for every top-level message, so a bare
``thread.name`` cannot tell a fresh DM main-flow message from a user who
deliberately replied inside an existing thread.  The counter resolves it:

* inbound count ``0`` before this delivery → Chat created the thread for a
  top-level message: main flow, reply top-level;
* inbound count ``>= 1`` → the user engaged an existing thread: a side thread,
  isolate the session and reply in-thread.

The counter survives process restarts (that is the whole point: a restart that
wiped counts would demote an active side thread to the main flow).  SQLite gives
an atomic UPSERT, so concurrent webhook deliveries cannot lose an increment.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class ThreadStore:
    """SQLite-backed ``(space_id, thread_name)`` counter and side-thread flag."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        try:
            from atlas.engine.state.atlas_state_wal import apply_wal_with_fallback

            apply_wal_with_fallback(self._db, db_label="Atlas Google Chat threads")
        except (ImportError, sqlite3.Error):
            logger.debug("[google_chat] WAL unavailable for thread store", exc_info=True)
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._db:
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_state (
                    space_id TEXT NOT NULL,
                    thread_name TEXT NOT NULL,
                    inbound_count INTEGER NOT NULL DEFAULT 0,
                    is_side_thread INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (space_id, thread_name)
                )
                """
            )

    def record_inbound(
        self, space_id: str, thread_name: str, *, now: float | None = None
    ) -> int:
        """Atomically UPSERT +1 for the pair and return the **new** inbound count."""
        space = str(space_id or "")
        thread = str(thread_name or "")
        if not space or not thread:
            return 0
        stamp = time.time() if now is None else float(now)
        with self._lock, self._db:
            self._db.execute(
                """
                INSERT INTO thread_state
                    (space_id, thread_name, inbound_count, is_side_thread, updated_at)
                VALUES (?, ?, 1, 0, ?)
                ON CONFLICT(space_id, thread_name) DO UPDATE SET
                    is_side_thread = CASE
                        WHEN thread_state.inbound_count >= 1 THEN 1 ELSE 0 END,
                    inbound_count = thread_state.inbound_count + 1,
                    updated_at = excluded.updated_at
                """,
                (space, thread, stamp),
            )
            row = self._db.execute(
                "SELECT inbound_count FROM thread_state"
                " WHERE space_id=? AND thread_name=?",
                (space, thread),
            ).fetchone()
        return int(row[0]) if row else 0

    def is_side_thread(self, space_id: str, thread_name: str) -> bool:
        """True when the pair has seen at least one prior inbound message."""
        row = self._db.execute(
            "SELECT is_side_thread FROM thread_state"
            " WHERE space_id=? AND thread_name=?",
            (str(space_id or ""), str(thread_name or "")),
        ).fetchone()
        return bool(row and int(row[0]))

    def get_count(self, space_id: str, thread_name: str) -> int:
        row = self._db.execute(
            "SELECT inbound_count FROM thread_state"
            " WHERE space_id=? AND thread_name=?",
            (str(space_id or ""), str(thread_name or "")),
        ).fetchone()
        return int(row[0]) if row else 0

    def list_counts(self) -> dict[str, dict[str, int]]:
        rows = self._db.execute(
            "SELECT space_id, thread_name, inbound_count FROM thread_state"
        ).fetchall()
        counts: dict[str, dict[str, int]] = {}
        for space, thread, count in rows:
            counts.setdefault(str(space), {})[str(thread)] = int(count)
        return counts

    def close(self) -> None:
        """Close the connection (idempotent)."""
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                logger.debug("[google_chat] thread store close failed", exc_info=True)

    def __enter__(self) -> ThreadStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = ["ThreadStore"]
