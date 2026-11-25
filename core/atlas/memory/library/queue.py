"""Durable pending-turn queue for background memory writes.

Retries use exponential backoff instead of a hard attempt cap: a memory turn is
never dropped because a provider was rate limited or unauthorised for a while.
A row becomes eligible again when ``next_attempt_at`` has passed; the delay
grows from :data:`BASE_DELAY_SECONDS` and is capped at :data:`MAX_DELAY_SECONDS`.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: First retry waits this long.
BASE_DELAY_SECONDS = 30.0
#: Backoff ceiling (6 hours) so a long outage settles into a slow probe.
MAX_DELAY_SECONDS = 6 * 60 * 60.0
#: Default in-flight lease. A drained turn is one model extraction (bounded by
#: ``writer_timeout_seconds``, 90s by default); the lease is refreshed before
#: every row so a second process cannot consume the same pending turn.
DEFAULT_LEASE_SECONDS = 600.0


def backoff_delay_seconds(attempts: int) -> float:
    """Delay before the next try after ``attempts`` failures (30s, 1m, 2m, … 6h)."""
    try:
        retries = max(0, int(attempts))
    except (TypeError, ValueError):
        retries = 0
    return min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * float(2 ** min(retries, 16)))


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class TurnQueue:
    def __init__(self, root: Path) -> None:
        self.path = Path(root) / ".queue.sqlite"

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        # Two Atlas processes share this queue (desktop + CLI, and a restarted
        # service whose predecessor has not exited). WAL + a busy timeout let a
        # claim() wait out the other writer instead of failing with "database is
        # locked" and dropping the turn.
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA busy_timeout = 5000")
        # A forgotten turn is blanked in place; overwrite the old cells so the
        # phrase is not recoverable from the queue database's free pages.
        db.execute("PRAGMA secure_delete = ON")
        db.execute("""CREATE TABLE IF NOT EXISTS pending(
            id INTEGER PRIMARY KEY, created TEXT, session TEXT, mode TEXT,
            user_text TEXT, assistant_text TEXT,
            workspace TEXT, steps TEXT NOT NULL DEFAULT '[]', verified INTEGER NOT NULL DEFAULT 0,
            turn_started TEXT,
            stage TEXT NOT NULL DEFAULT 'new', attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT)""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(pending)")}
        if "workspace" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN workspace TEXT")
        if "steps" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN steps TEXT NOT NULL DEFAULT '[]'")
        if "verified" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
        if "turn_started" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN turn_started TEXT")
        # Backoff state; NULL means "due now", which is also how pre-existing
        # rows behave, so an old database needs no data migration.
        if "next_attempt_at" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN next_attempt_at TEXT")
        if "last_error_at" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN last_error_at TEXT")
        # Cross-process lease: two Atlas processes (desktop + CLI, or a
        # restarted service whose predecessor has not exited) both saw the same
        # pending row and both ran the memory model on it. A row claimed by one
        # owner is invisible to the other until the lease expires.
        if "in_flight_owner" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN in_flight_owner TEXT")
        if "in_flight_until" not in columns:
            db.execute("ALTER TABLE pending ADD COLUMN in_flight_until TEXT")
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS pending_due ON pending(next_attempt_at)")
        db.execute("CREATE INDEX IF NOT EXISTS pending_lease ON pending(in_flight_until)")
        db.commit()
        return db

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = self._connect()
        try:
            yield db
            db.commit()
        finally:
            db.close()

    def insert(self, *, created: str, session: str, mode: str,
               user_text: str, assistant_text: str, workspace: str = "",
               steps: str = "[]", verified: bool = False, turn_started: str = "") -> int:
        with self._connection() as db:
            cursor = db.execute(
                "INSERT INTO pending(created,session,mode,user_text,assistant_text,"
                "workspace,steps,verified,turn_started,next_attempt_at,last_error_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL)",
                (created, session, mode, user_text, assistant_text, workspace, steps, int(verified),
                 turn_started),
            )
            return int(cursor.lastrowid)

    def _lease_until(self, lease_seconds: float) -> str:
        return (datetime.now(UTC) + timedelta(seconds=max(1.0, lease_seconds))).isoformat(
            timespec="seconds")

    def pending(self) -> list[dict[str, Any]]:
        """Rows that are due now and not leased by another process, oldest first."""
        now = _now_iso()
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM pending "
                "WHERE (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                "AND (in_flight_owner IS NULL OR in_flight_until IS NULL OR in_flight_until <= ?) "
                "ORDER BY id",
                (now, now),
            ).fetchall()
            return [dict(row) for row in rows]

    def claim(self, owner: str, *, lease_seconds: float = DEFAULT_LEASE_SECONDS) -> list[dict[str, Any]]:
        """Atomically lease every due, unleased row to *owner*.

        ``BEGIN IMMEDIATE`` serialises competing processes; only one of them sees
        a row as claimable and writes the lease. Call :meth:`refresh` before a
        long operation and :meth:`remove` / :meth:`fail` to release it.
        """
        owner = str(owner or "").strip()
        if not owner:
            raise ValueError("queue lease owner is required")
        now = _now_iso()
        until = self._lease_until(lease_seconds)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM pending "
                "WHERE (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                "AND (in_flight_owner IS NULL OR in_flight_until IS NULL "
                "     OR in_flight_until <= ? OR in_flight_owner = ?) "
                "ORDER BY id",
                (now, now, owner),
            ).fetchall()
            db.executemany(
                "UPDATE pending SET in_flight_owner=?, in_flight_until=? WHERE id=?",
                [(owner, until, int(row["id"])) for row in rows],
            )
            return [dict(row) for row in rows]

    def refresh(self, row_id: int, owner: str, *,
                lease_seconds: float = DEFAULT_LEASE_SECONDS) -> bool:
        """Extend a live lease. False means another owner took the row over."""
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE pending SET in_flight_until=? WHERE id=? AND in_flight_owner=?",
                (self._lease_until(lease_seconds), int(row_id), str(owner)),
            )
            return bool(cursor.rowcount)

    def due_count(self) -> int:
        now = _now_iso()
        with self._connection() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM pending "
                "WHERE next_attempt_at IS NULL OR next_attempt_at <= ?",
                (now,),
            ).fetchone()[0])

    def exhausted_count(self) -> int:
        """Rows waiting out a backoff delay (retrying, but not due yet)."""
        now = _now_iso()
        with self._connection() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM pending "
                "WHERE next_attempt_at IS NOT NULL AND next_attempt_at > ?",
                (now,),
            ).fetchone()[0])

    def stage_diary_done(self, row_id: int) -> None:
        with self._connection() as db:
            db.execute("UPDATE pending SET stage='diary_done' WHERE id=?", (row_id,))

    def remove(self, row_id: int) -> None:
        with self._connection() as db:
            db.execute("DELETE FROM pending WHERE id=?", (row_id,))
            db.execute("INSERT INTO meta(key,value) VALUES('last_success_at',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (_now_iso(),))

    def failed_count(self) -> int:
        """Rows that have failed at least once (kept for the existing dashboard field)."""
        with self._connection() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM pending WHERE attempts > 0",
            ).fetchone()[0])

    def fail(self, row_id: int, error: str) -> int:
        """Record a failure and schedule the next try; returns the new attempt count."""
        with self._connection() as db:
            row = db.execute("SELECT attempts FROM pending WHERE id=?", (row_id,)).fetchone()
            attempts = int(row["attempts"] or 0) if row is not None else 0
            delay = backoff_delay_seconds(attempts)
            next_at = (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(
                timespec="seconds")
            db.execute(
                "UPDATE pending SET attempts=attempts+1,last_error=?,last_error_at=?,"
                "next_attempt_at=?,in_flight_owner=NULL,in_flight_until=NULL WHERE id=?",
                (str(error)[:1000], _now_iso(), next_at, row_id),
            )
            return attempts + 1

    def defer(self, row_id: int, *, reason: str = "") -> None:
        """Release a claimed row without counting an attempt.

        Used when the turn is as far as it can go right now (no writer model yet)
        but has not failed: the row keeps its stage, stays due immediately, and is
        returned to the pool so a later drain — in this process or another one —
        can finish it once the model is ready.
        """
        with self._connection() as db:
            db.execute(
                "UPDATE pending SET last_error=?,in_flight_owner=NULL,in_flight_until=NULL "
                "WHERE id=?",
                (str(reason)[:1000] or None, row_id),
            )

    def reset_attempts(self) -> int:
        """Make every failed row due again, keeping its content and stage."""
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE pending SET attempts=0,last_error=NULL,last_error_at=NULL,"
                "next_attempt_at=NULL,in_flight_owner=NULL,in_flight_until=NULL "
                "WHERE attempts > 0 OR last_error IS NOT NULL OR next_attempt_at IS NOT NULL "
                "OR in_flight_owner IS NOT NULL"
            )
            return int(cursor.rowcount or 0)

    def redact_texts(self, needles: list[str]) -> int:
        """Blank forgotten text in *pending* turns and report how many rows changed.

        The queue is a durable staging copy of the same user text the Markdown
        pages quote, so a forget that only cleans the pages leaves the phrase
        here until the queue is drained (and would then re-extract it). Matching
        is exact-substring, row by row: unrelated pending turns are untouched,
        and rows that only share a hash are not deleted.
        """
        clean = sorted({n.strip() for n in needles if n and len(n.strip()) >= 2},
                       key=len, reverse=True)
        if not clean:
            return 0
        changed = 0
        with self._connection() as db:
            rows = db.execute("SELECT id, user_text, assistant_text FROM pending").fetchall()
            for row in rows:
                user = str(row["user_text"] or "")
                assistant = str(row["assistant_text"] or "")
                if not any(needle in user or needle in assistant for needle in clean):
                    continue
                new_user, new_assistant = user, assistant
                for needle in clean:
                    new_user = new_user.replace(needle, "（已按你的要求忘掉）")
                    new_assistant = new_assistant.replace(needle, "（已按你的要求忘掉）")
                if (new_user, new_assistant) == (user, assistant):
                    continue
                db.execute("UPDATE pending SET user_text=?, assistant_text=? WHERE id=?",
                           (new_user, new_assistant, int(row["id"])))
                changed += 1
        return changed

    def count(self) -> int:
        with self._connection() as db:
            return int(db.execute("SELECT COUNT(*) FROM pending").fetchone()[0])

    def last_success_at(self) -> str | None:
        with self._connection() as db:
            row = db.execute("SELECT value FROM meta WHERE key='last_success_at'").fetchone()
            return str(row["value"]) if row is not None else None


__all__ = ["TurnQueue", "backoff_delay_seconds", "BASE_DELAY_SECONDS", "MAX_DELAY_SECONDS"]
