"""Bot group-result delivery ledger (ZCode ``groupResultDelivery`` parity).

The generic outbound :class:`atlas.channels.delivery.DeliveryQueue` tracks one
message's transport lifecycle.  ZCode additionally owns a *result* ledger per
``bot + chat + task + authorization``: the result either lands in the group,
fails, or is invalidated because the task/authorization disappeared.  That
ledger is what makes explicit reconcile/resend possible and lets a topic reply
degrade to a root-message reference instead of being lost.

This module implements the durable ledger only; actual sending still goes
through the channel delivery queue.  A caller records a pending row, enqueues
the message, then marks ``sent``/``failed`` — or later reconciles against the
delivery queue key.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RESULT_STATUSES = frozenset({"unknown", "sent", "failed", "invalidated"})
MAX_ATTEMPTS = 10


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


class GroupResultLedger:
    """SQLite ledger keyed by one bot result delivery."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS group_result_delivery ("
                "id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, "
                "thread_id TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', "
                "authorization_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'unknown', "
                "attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', "
                "root_message_id TEXT NOT NULL DEFAULT '', "
                "reply_message_id TEXT NOT NULL DEFAULT '', "
                "delivery_key TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_result_bot "
                "ON group_result_delivery(bot_id, chat_id, updated_at DESC)"
            )

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    def record(
        self,
        *,
        bot_id: str,
        chat_id: str,
        task_id: str = "",
        authorization_id: str = "",
        thread_id: str = "",
        root_message_id: str = "",
        summary: str = "",
        status: str = "unknown",
        result_id: str = "",
    ) -> dict[str, Any]:
        if not _text(bot_id) or not _text(chat_id):
            raise ValueError("bot_id and chat_id are required")
        if status not in RESULT_STATUSES:
            raise ValueError("invalid group result status")
        result_id = _text(result_id) or uuid.uuid4().hex
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            db.execute(
                "INSERT INTO group_result_delivery(id,bot_id,chat_id,thread_id,task_id,"
                "authorization_id,status,attempts,last_error,root_message_id,reply_message_id,"
                "delivery_key,summary,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,0,'','','','',?,?,?)",
                (result_id, _text(bot_id), _text(chat_id), _text(thread_id), _text(task_id),
                 _text(authorization_id), status, _text(summary), now, now),
            )
            row = db.execute("SELECT * FROM group_result_delivery WHERE id=?", (result_id,)).fetchone()
            return self._row(row)

    def get(self, result_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM group_result_delivery WHERE id=?", (result_id,)).fetchone()
            return self._row(row) if row is not None else None

    def list(
        self, *, bot_id: str = "", chat_id: str = "", task_id: str = "",
        status: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        for column, value in (("bot_id", bot_id), ("chat_id", chat_id),
                              ("task_id", task_id), ("status", status)):
            if _text(value):
                clauses.append(f"{column}=?")
                params.append(_text(value))
        query = "SELECT * FROM group_result_delivery"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            return [self._row(row) for row in db.execute(query, params)]

    def _update(self, result_id: str, **fields: Any) -> dict[str, Any]:
        current = self.get(result_id)
        if current is None:
            raise KeyError(result_id)
        allowed = {"status", "last_error", "root_message_id", "reply_message_id",
                   "delivery_key", "attempts", "summary"}
        values = {key: value for key, value in fields.items() if key in allowed}
        if "status" in values and values["status"] not in RESULT_STATUSES:
            raise ValueError("invalid group result status")
        values["updated_at"] = _stamp()
        assignments = ", ".join(f"{column}=?" for column in values)
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                f"UPDATE group_result_delivery SET {assignments} WHERE id=?",
                (*values.values(), result_id),
            )
        return self.get(result_id)  # type: ignore[return-value]

    def mark_sent(
        self, result_id: str, *, reply_message_id: str = "", delivery_key: str = "",
    ) -> dict[str, Any]:
        return self._update(
            result_id, status="sent", reply_message_id=reply_message_id,
            delivery_key=delivery_key, last_error="",
        )

    def mark_failed(self, result_id: str, error: str = "") -> dict[str, Any]:
        return self._update(result_id, status="failed", last_error=_text(error)[:2000])

    def invalidate(self, result_id: str, reason: str = "") -> dict[str, Any]:
        return self._update(result_id, status="invalidated", last_error=_text(reason)[:2000])

    def attach_delivery(self, result_id: str, delivery_key: str) -> dict[str, Any]:
        return self._update(result_id, delivery_key=_text(delivery_key))

    def reconcile(
        self, result_id: str, *,
        authorization_valid: bool | None = None,
        delivery_status: str = "",
        error: str = "",
    ) -> dict[str, Any]:
        """Merge authoritative facts into one row.

        ``authorization_valid=False`` always invalidates.  A delivered delivery
        queue row wins over a local ``failed`` outcome; a ``dead`` queue row is
        a final failure.  Unknown stays unknown (never auto-resent).
        """
        current = self.get(result_id)
        if current is None:
            raise KeyError(result_id)
        if authorization_valid is False:
            return self.invalidate(result_id, error or "authorization revoked")
        normalized = _text(delivery_status).lower()
        if normalized == "delivered":
            return self._update(result_id, status="sent", last_error="")
        if normalized in {"dead", "dead_letter", "dead_target", "unknown_outcome"}:
            return self._update(result_id, status="failed", last_error=error or normalized)
        return current

    def resend(self, result_id: str) -> dict[str, Any]:
        """Mark a failed/invalidated row for one more send; returns the new row."""
        current = self.get(result_id)
        if current is None:
            raise KeyError(result_id)
        if current["status"] == "sent":
            raise ValueError("result already sent")
        attempts = int(current.get("attempts") or 0)
        if attempts >= MAX_ATTEMPTS:
            raise ValueError("resend attempts exhausted")
        return self._update(
            result_id, status="unknown", attempts=attempts + 1,
            last_error="", reply_message_id="",
        )


__all__ = ["GroupResultLedger", "MAX_ATTEMPTS", "RESULT_STATUSES"]
