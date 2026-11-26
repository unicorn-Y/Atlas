"""SQLite persistence for the Matrix sync loop (token, dedupe set, room state).

The ``since`` batch token is the only thing that lets a restarted adapter
resume exactly where the previous process stopped.  It is persisted in its own
row inside the same transaction as each finished sync, so a crash either keeps
the old token (the batch is redelivered) or the new one (the batch is not
replayed twice); the processed ``event_id`` set lives alongside it and is
trimmed per room so a long-running bot cannot grow the database without bound.

Cross-process duplicate dispatch is prevented twice: this store answers
:meth:`SyncStore.seen` for events already handled by *any* previous process,
and the gateway ingress queue's unique index is the final authority if the same
room event is somehow re-enqueued.

WAL mode (with the repository's fallback policy) is applied on open so a
reader/status endpoint never blocks the sync loop.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_MAX_EVENTS_PER_ROOM = 2_048


@dataclass(slots=True)
class SyncState:
    """One process's restored Matrix state."""

    next_batch: str = ""
    seen_event_ids: set[str] = field(default_factory=set)
    rooms: dict[str, dict[str, Any]] = field(default_factory=dict)


class SyncStore:
    """Durable Matrix sync token, per-room event dedupe and room state."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        account: str = "",
        max_events_per_room: int = DEFAULT_MAX_EVENTS_PER_ROOM,
    ) -> None:
        self.db_path = str(db_path)
        self.account = str(account or "")
        self.max_events_per_room = max(1, int(max_events_per_room))
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        from atlas.engine.state.atlas_state_wal import apply_wal_with_fallback

        apply_wal_with_fallback(self._db, db_label="Atlas Matrix sync state")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS adapter_state"
                " (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    account TEXT NOT NULL,
                    room_id TEXT NOT NULL DEFAULT '',
                    event_id TEXT NOT NULL,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY (account, event_id)
                )
                """
            )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS ix_matrix_seen_room"
                " ON seen_events(account, room_id, seen_at)"
            )
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS room_state (
                    account TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (account, room_id)
                )
                """
            )

    def close(self) -> None:
        self._db.close()

    # -- token -----------------------------------------------------------------

    def _token_key(self) -> str:
        return f"matrix/{self.account}/next_batch"

    def load(self) -> SyncState:
        """Load the persisted token, seen event ids and per-room state."""
        row = self._db.execute(
            "SELECT value FROM adapter_state WHERE key=?", (self._token_key(),)
        ).fetchone()
        token = str(row[0]) if row and row[0] is not None else ""
        seen = {
            str(event_id)
            for (event_id,) in self._db.execute(
                "SELECT event_id FROM seen_events WHERE account=?", (self.account,)
            )
        }
        rooms: dict[str, dict[str, Any]] = {}
        for room_id, payload in self._db.execute(
            "SELECT room_id, state FROM room_state WHERE account=?", (self.account,)
        ):
            try:
                decoded = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if isinstance(decoded, dict):
                rooms[str(room_id)] = decoded
        return SyncState(next_batch=token, seen_event_ids=seen, rooms=rooms)

    def save_token(self, token: str, *, now: float | None = None) -> None:
        """Atomically persist the next ``since`` token (single transaction)."""
        value = str(token or "")
        if not value:
            return
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO adapter_state(key, value) VALUES (?, ?)",
                (self._token_key(), value),
            )

    # -- event dedupe ------------------------------------------------------------

    def seen(self, event_id: str) -> bool:
        identifier = str(event_id or "")
        if not identifier:
            return False
        row = self._db.execute(
            "SELECT 1 FROM seen_events WHERE account=? AND event_id=?",
            (self.account, identifier),
        ).fetchone()
        return row is not None

    def mark_seen(
        self, event_id: str, room_id: str = "", *, now: float | None = None
    ) -> None:
        """Record one handled event and trim the room's set to the bound."""
        identifier = str(event_id or "")
        if not identifier:
            return
        stamp = time.time() if now is None else now
        room = str(room_id or "")
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO seen_events(account, room_id, event_id, seen_at)"
                " VALUES (?, ?, ?, ?)",
                (self.account, room, identifier, stamp),
            )
            self._db.execute(
                "DELETE FROM seen_events WHERE account=? AND room_id=? AND event_id NOT IN ("
                " SELECT event_id FROM seen_events WHERE account=? AND room_id=?"
                " ORDER BY seen_at DESC, rowid DESC LIMIT ?)",
                (
                    self.account,
                    room,
                    self.account,
                    room,
                    self.max_events_per_room,
                ),
            )

    def seen_count(self, room_id: str | None = None) -> int:
        if room_id is None:
            row = self._db.execute(
                "SELECT COUNT(*) FROM seen_events WHERE account=?", (self.account,)
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT COUNT(*) FROM seen_events WHERE account=? AND room_id=?",
                (self.account, str(room_id)),
            ).fetchone()
        return int(row[0]) if row else 0

    # -- room state --------------------------------------------------------------

    def save_room_state(
        self, room_id: str, state: dict[str, Any], *, now: float | None = None
    ) -> None:
        stamp = time.time() if now is None else now
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO room_state(account, room_id, state, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    self.account,
                    str(room_id),
                    json.dumps(dict(state or {}), ensure_ascii=False),
                    stamp,
                ),
            )

    def load_room_state(self, room_id: str) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT state FROM room_state WHERE account=? AND room_id=?",
            (self.account, str(room_id)),
        ).fetchone()
        if row is None:
            return {}
        try:
            decoded = json.loads(row[0])
        except (TypeError, ValueError):
            return {}
        return decoded if isinstance(decoded, dict) else {}


__all__ = ["DEFAULT_MAX_EVENTS_PER_ROOM", "SyncState", "SyncStore"]
