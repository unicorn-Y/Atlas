"""Durable outbound delivery queue with a three-state outcome ledger.

Table ``outbound_messages`` keyed by a unique ``idempotency_key`` (sha256 of the
logical message unless supplied). The lifecycle is:

    pending ──claim──► sending ──ACK──► delivered
        ▲                  │
        │                  ├── definitive send error / budget exhausted ──► dead
        │                  │       (``outcome`` = dead_letter | dead_target)
        │                  └── process crashed / lease expired ───────────► unknown_outcome
        └── retry (``fail(retryable=True)`` + backoff ``[30s, 1m, 5m, 15m, 1h]``)

The distinction that matters: a *normal* send failure is **retryable** and keeps
the backoff ladder, whereas a send whose outcome was never observed (the
process died between the platform call and the settle) is **unknown** and is
**never resent automatically** — duplicating a message the user may already
have received is worse than losing it. ``recover_after_crash(fence_all=True)``
is the startup fence: a fresh process has no in-flight sends, so it flips every
remaining ``sending`` row to the terminal ``unknown_outcome`` state even when
the 120s lease has not expired yet (a fast restart is exactly the dangerous
blind-resend window). The per-poll sweep (``fence_all=False``) fences only rows
whose lease has already expired. Unknown rows are excluded from
:meth:`claim_due` — fence mode claims only ``status='pending'`` rows, never a
``sending`` one — and from the attempt ladder; an operator resolves them
explicitly with :meth:`resolve_unknown` (``delivered`` / ``retry`` / ``dead``)
or confirms them with :meth:`mark_delivered`.

Backwards compatibility: ``status`` keeps its historical vocabulary
(``pending`` / ``sending`` / ``delivered`` / ``dead``) so the existing gateway
pump and regression tests keep working; the new ``outcome`` column carries the
precise disposition (``failed_retryable`` / ``unknown_outcome`` /
``dead_letter`` / ``dead_target`` / ``delivered``). ``unknown_outcome`` is the
one new terminal *status* value.

Migration is additive (``ALTER TABLE ADD COLUMN``); an existing database is
never rebuilt or rewritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RETRY_DELAYS_SECONDS = (30.0, 60.0, 300.0, 900.0, 3600.0)
CLAIM_LEASE_SECONDS = 120.0

STATUS_PENDING = "pending"
STATUS_SENDING = "sending"
STATUS_DELIVERED = "delivered"
STATUS_DEAD = "dead"
STATUS_UNKNOWN_OUTCOME = "unknown_outcome"

OUTCOME_DELIVERED = "delivered"
OUTCOME_FAILED_RETRYABLE = "failed_retryable"
OUTCOME_UNKNOWN = "unknown_outcome"
OUTCOME_DEAD_LETTER = "dead_letter"
OUTCOME_DEAD_TARGET = "dead_target"

TERMINAL_STATUSES = frozenset({STATUS_DELIVERED, STATUS_DEAD, STATUS_UNKNOWN_OUTCOME})

#: Error text stamped on a row whose send was in flight when the process died.
CRASH_UNKNOWN_ERROR = (
    "Gateway stopped mid-send (sending lease expired); outcome is unknown and the "
    "message was not resent."
)

_COLUMNS = (
    "id, idempotency_key, channel, account, chat_id, content, reply_to,"
    " attachments, metadata, attempts, status, next_retry_at, last_error,"
    " outcome, COALESCE(send_started_at, 0), COALESCE(resolved_at, 0)"
)


def idempotency_key(
    channel: str,
    chat_id: str,
    content: str,
    *,
    account: str = "",
    reply_to: str = "",
    extra: str = "",
) -> str:
    """Stable sha256 key for one logical outbound message."""
    material = "\x1f".join([channel, account, chat_id, reply_to, content, extra])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class OutboundRecord:
    id: int
    idempotency_key: str
    channel: str
    account: str
    chat_id: str
    content: str
    reply_to: str
    attachments: list[dict[str, Any]]
    metadata: dict[str, Any]
    attempts: int
    status: str
    next_retry_at: float
    last_error: str
    outcome: str = ""
    send_started_at: float = 0.0
    resolved_at: float = 0.0

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def state(self) -> str:
        """The ledger disposition: ``delivered`` / ``failed_retryable`` /
        ``unknown_outcome`` / ``dead_letter`` / ``dead_target`` (or the bare
        status while the row is pending/sending without a recorded outcome)."""
        if self.status == STATUS_DELIVERED:
            return OUTCOME_DELIVERED
        if self.status == STATUS_UNKNOWN_OUTCOME:
            return OUTCOME_UNKNOWN
        return self.outcome or self.status


class DeliveryQueue:
    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        fence_stale_sending: bool = False,
    ) -> None:
        """Open the delivery ledger.

        ``fence_stale_sending`` opts into the crash-safe semantics:
        :meth:`claim_due` never re-claims a ``sending`` row (only
        ``status='pending'``), and the per-poll sweep fences expired leases as
        ``unknown_outcome``. The owner must additionally call
        ``recover_after_crash(fence_all=True)`` once at startup so a fast
        restart **inside** the lease also fences the previous process's
        unobserved sends instead of replaying them. Leave the flag ``False``
        only for legacy callers that still expect the old blind-reclaim
        behaviour.
        """
        self.db_path = str(db_path)
        self._fence_stale_sending = bool(fence_stale_sending)
        # Rows this process is actively sending: the recovery sweep must never
        # fence our own in-flight work (only a *dead* owner leaves them behind).
        self._active_claimed: set[int] = set()
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        from atlas.engine.state.atlas_state_wal import apply_wal_with_fallback

        apply_wal_with_fallback(self._db, db_label="Atlas channel delivery")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._db:
            self._db.execute(
                """
                CREATE TABLE IF NOT EXISTS outbound_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    channel TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    chat_id TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    reply_to TEXT NOT NULL DEFAULT '',
                    attachments TEXT NOT NULL DEFAULT '[]',
                    metadata TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    claimed_at REAL,
                    claimed_by TEXT DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            # Additive migration: old databases gain the tri-state audit columns
            # in place. Never rename/recreate the table.
            self._add_column_if_missing("outcome", "TEXT NOT NULL DEFAULT ''")
            self._add_column_if_missing("send_started_at", "REAL")
            self._add_column_if_missing("resolved_at", "REAL")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS ix_outbound_status"
                " ON outbound_messages(status, outcome)"
            )

    def _add_column_if_missing(self, name: str, ddl: str) -> None:
        existing = {
            str(row[1]) for row in self._db.execute("PRAGMA table_info(outbound_messages)")
        }
        if name not in existing:
            self._db.execute(f"ALTER TABLE outbound_messages ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        self._db.close()

    # -- enqueue --------------------------------------------------------------

    def enqueue(
        self,
        channel: str,
        chat_id: str,
        content: str,
        *,
        account: str = "",
        reply_to: str = "",
        attachments: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
        key: str | None = None,
        now: float | None = None,
    ) -> str:
        """Queue one message; returns the idempotency key (existing one wins)."""
        now = time.time() if now is None else now
        key = key or idempotency_key(
            channel, chat_id, content, account=account, reply_to=reply_to
        )
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO outbound_messages"
                "(idempotency_key, channel, account, chat_id, content, reply_to,"
                " attachments, metadata, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    key, channel, account, chat_id, content, reply_to,
                    json.dumps(attachments or [], ensure_ascii=False),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now, now,
                ),
            )
        return key

    def get(self, key: str) -> OutboundRecord | None:
        row = self._db.execute(
            f"SELECT {_COLUMNS} FROM outbound_messages WHERE idempotency_key=?",
            (key,),
        ).fetchone()
        return self._record(row) if row else None

    def get_by_id(self, record_id: int) -> OutboundRecord | None:
        row = self._db.execute(
            f"SELECT {_COLUMNS} FROM outbound_messages WHERE id=?", (int(record_id),)
        ).fetchone()
        return self._record(row) if row else None

    # -- claim / settle --------------------------------------------------------

    def claim_due(
        self,
        limit: int = 8,
        *,
        worker_id: str = "gateway",
        lease_seconds: float = CLAIM_LEASE_SECONDS,
        channel: str | None = None,
        now: float | None = None,
    ) -> list[OutboundRecord]:
        """Claim due rows.

        Fence mode (``fence_stale_sending=True``) claims **only**
        ``status='pending'`` rows. A ``sending`` row may belong to a send whose
        outcome was never observed (the process died after the platform call),
        so it is never re-claimed by any process: orphaned rows are
        terminalized as ``unknown_outcome`` by :meth:`recover_after_crash`
        (startup call with ``fence_all=True``; per-poll sweep once the lease
        expires). Legacy mode keeps the historical expired-lease reclaim.
        """
        now = time.time() if now is None else now
        where = "AND channel=?" if channel is not None else ""
        if self._fence_stale_sending:
            # Per-poll sweep: aged rows from a dead owner become unknown. Rows
            # this process is still awaiting stay untouched.
            self.recover_after_crash(now=now, lease_seconds=lease_seconds)
            select_sql = (
                "SELECT id FROM outbound_messages WHERE status='pending'"
                f" AND next_retry_at <= ? {where} ORDER BY id LIMIT ?"
            )
            params: list[Any] = [now]
            if channel is not None:
                params.append(channel)
            params.append(limit)
            update_guard = "status='pending'"
            update_extra: tuple[Any, ...] = ()
        else:
            cutoff = now - lease_seconds
            select_sql = (
                "SELECT id FROM outbound_messages WHERE status IN ('pending','sending')"
                " AND next_retry_at <= ? AND (status='pending' OR claimed_at <= ?)"
                f" {where} ORDER BY id LIMIT ?"
            )
            params = [now, cutoff]
            if channel is not None:
                params.append(channel)
            params.append(limit)
            update_guard = "(status='pending' OR claimed_at <= ?)"
            update_extra = (cutoff,)
        rows = self._db.execute(select_sql, params).fetchall()
        claimed: list[OutboundRecord] = []
        for (row_id,) in rows:
            with self._db:
                cursor = self._db.execute(
                    "UPDATE outbound_messages SET status='sending', claimed_at=?,"
                    " claimed_by=?, attempts=attempts+1, outcome='', send_started_at=?,"
                    " updated_at=? WHERE id=? AND " + update_guard,
                    (now, worker_id, now, now, row_id, *update_extra),
                )
                if cursor.rowcount != 1:
                    continue
                row = self._db.execute(
                    f"SELECT {_COLUMNS} FROM outbound_messages WHERE id=?", (row_id,)
                ).fetchone()
            if row is not None:
                self._active_claimed.add(int(row[0]))
                claimed.append(self._record(row))  # type: ignore[arg-type]
        return claimed

    def _forget_active(self, record_id: int | None) -> None:
        if record_id is not None:
            self._active_claimed.discard(int(record_id))

    def recover_after_crash(
        self,
        now: float | None = None,
        *,
        lease_seconds: float = CLAIM_LEASE_SECONDS,
        fence_all: bool = False,
    ) -> int:
        """Fence ``sending`` rows as ``unknown_outcome``; returns the count.

        ``fence_all=False`` (the per-poll sweep) only fences rows whose sending
        lease has expired. ``fence_all=True`` is the **startup** semantic: a
        fresh process has an empty active set, so every remaining ``sending``
        row belongs to a dead owner — a fast restart **inside** the 120s lease
        must fence it now, otherwise the first :meth:`claim_due` would blindly
        resend a message whose outcome was never observed.

        Rows this process is still actively sending are never fenced. The
        fenced row is terminal: it is excluded from claims and from the retry
        ladder until an operator calls :meth:`resolve_unknown` or
        :meth:`mark_delivered`.
        """
        now = time.time() if now is None else now
        cutoff = now - lease_seconds
        with self._db:
            if fence_all:
                rows = self._db.execute(
                    "SELECT id FROM outbound_messages WHERE status='sending'"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT id FROM outbound_messages WHERE status='sending'"
                    " AND claimed_at IS NOT NULL AND claimed_at <= ?",
                    (cutoff,),
                ).fetchall()
            fenced = 0
            for (row_id,) in rows:
                if int(row_id) in self._active_claimed:
                    continue
                update = (
                    "UPDATE outbound_messages SET status=?, outcome=?, last_error=?,"
                    " resolved_at=NULL, updated_at=?"
                    " WHERE id=? AND status='sending'"
                )
                update_params: tuple[Any, ...] = (
                    STATUS_UNKNOWN_OUTCOME,
                    OUTCOME_UNKNOWN,
                    CRASH_UNKNOWN_ERROR,
                    now,
                    row_id,
                )
                if not fence_all:
                    update += " AND claimed_at <= ?"
                    update_params += (cutoff,)
                fenced += self._db.execute(update, update_params).rowcount
        return int(fenced)

    def mark_delivered(
        self,
        record_id: int | str | None = None,
        message_id: str = "",
        *,
        key: str | None = None,
        note: str = "",
        now: float | None = None,
    ) -> bool:
        """Settle a row ``delivered`` (also confirms an ``unknown_outcome`` row).

        Idempotent: repeating the call keeps the same state and returns ``True``.
        ``record_id`` may be the integer id or the idempotency key; ``key=`` is
        the explicit form.
        """
        now = time.time() if now is None else now
        record_id, key = self._resolve_ref(record_id, key)
        if record_id is not None:
            where, params = "id=?", (record_id,)
        else:
            where, params = "idempotency_key=?", (key,)
        with self._db:
            cursor = self._db.execute(
                "UPDATE outbound_messages SET status=?, outcome=?, claimed_at=NULL,"
                " last_error=?, resolved_at=?,"
                " metadata=json_set(COALESCE(metadata,'{}'), '$.message_id', ?,"
                " '$.resolution_note', ?), updated_at=? WHERE " + where,
                (
                    STATUS_DELIVERED,
                    OUTCOME_DELIVERED,
                    note or "",
                    now,
                    message_id or "",
                    note or "",
                    now,
                    *params,
                ),
            )
            changed = cursor.rowcount == 1
        self._forget_active(record_id)
        return changed

    def fail(
        self,
        record_id: int,
        error: str,
        *,
        retryable: bool = True,
        dead_target: bool = False,
        now: float | None = None,
    ) -> str:
        """Record a definitive send failure.

        Returns ``"retry"`` (requeued with backoff, ``outcome=failed_retryable``),
        ``"dead"`` (terminal ``dead``/``dead_letter`` or ``dead_target``) or
        ``"gone"`` (missing/terminal row). Never touches an ``unknown_outcome``
        row: an unobserved send is only settled by :meth:`resolve_unknown`.
        """
        now = time.time() if now is None else now
        with self._db:
            row = self._db.execute(
                "SELECT attempts, status FROM outbound_messages WHERE id=?",
                (record_id,),
            ).fetchone()
            if row is None:
                self._forget_active(record_id)
                return "gone"
            attempts, status = int(row[0]), str(row[1])
            if status in TERMINAL_STATUSES:
                self._forget_active(record_id)
                return "gone"
            dead_outcome = OUTCOME_DEAD_TARGET if dead_target else OUTCOME_DEAD_LETTER
            if not retryable:
                self._db.execute(
                    "UPDATE outbound_messages SET status='dead', outcome=?, last_error=?,"
                    " claimed_at=NULL, resolved_at=?, updated_at=? WHERE id=?",
                    (dead_outcome, error, now, now, record_id),
                )
                self._forget_active(record_id)
                return "dead"
            index = min(attempts - 1, len(RETRY_DELAYS_SECONDS) - 1)
            if attempts > len(RETRY_DELAYS_SECONDS):
                self._db.execute(
                    "UPDATE outbound_messages SET status='dead', outcome=?, last_error=?,"
                    " claimed_at=NULL, resolved_at=?, updated_at=? WHERE id=?",
                    (dead_outcome, error, now, now, record_id),
                )
                self._forget_active(record_id)
                return "dead"
            self._db.execute(
                "UPDATE outbound_messages SET status='pending', outcome=?, last_error=?,"
                " next_retry_at=?, claimed_at=NULL, claimed_by='', updated_at=? WHERE id=?",
                (
                    OUTCOME_FAILED_RETRYABLE,
                    error,
                    now + RETRY_DELAYS_SECONDS[index],
                    now,
                    record_id,
                ),
            )
            self._forget_active(record_id)
            return "retry"

    def mark_dead(
        self,
        record_id: int,
        error: str = "",
        *,
        dead_target: bool = False,
        now: float | None = None,
    ) -> bool:
        """Terminalize a pending/sending row as ``dead`` (never resends)."""
        now = time.time() if now is None else now
        with self._db:
            cursor = self._db.execute(
                "UPDATE outbound_messages SET status='dead', outcome=?, last_error=?,"
                " claimed_at=NULL, resolved_at=?, updated_at=? WHERE id=?"
                " AND status IN ('pending','sending')",
                (
                    OUTCOME_DEAD_TARGET if dead_target else OUTCOME_DEAD_LETTER,
                    error,
                    now,
                    now,
                    record_id,
                ),
            )
            changed = cursor.rowcount == 1
        self._forget_active(record_id)
        return changed

    def resolve_unknown(
        self,
        key: str | int,
        outcome: str,
        note: str = "",
        *,
        now: float | None = None,
    ) -> bool:
        """Manually settle an ``unknown_outcome`` row.

        ``outcome`` is ``"delivered"`` (confirm the user got it), ``"retry"``
        (make it claimable again — the operator accepts the duplicate risk) or
        ``"dead"`` (give up). Returns ``True`` only when an unknown row was
        actually transitioned; already-settled rows are left untouched.
        """
        now = time.time() if now is None else now
        normalized = str(outcome or "").strip().lower()
        if normalized not in {"delivered", "retry", "dead"}:
            raise ValueError("outcome must be one of: delivered, retry, dead")
        if isinstance(key, int):
            where, params = "id=?", (key,)
        else:
            where, params = "idempotency_key=?", (str(key),)
        row = self._db.execute(
            f"SELECT id, last_error FROM outbound_messages WHERE {where}", params
        ).fetchone()
        if row is None:
            return False
        record_id, previous_error = int(row[0]), str(row[1] or "")
        resolution = json.dumps(
            {
                "outcome": normalized,
                "note": note or "",
                "at": now,
                "previous_error": previous_error,
            },
            ensure_ascii=False,
        )
        if normalized == "delivered":
            target_status, target_outcome = STATUS_DELIVERED, OUTCOME_DELIVERED
        elif normalized == "retry":
            target_status, target_outcome = STATUS_PENDING, OUTCOME_FAILED_RETRYABLE
        else:
            target_status, target_outcome = STATUS_DEAD, OUTCOME_DEAD_LETTER
        with self._db:
            # Fenced on the unknown state: a concurrent resolver/claim cannot be
            # overwritten by a late manual decision.
            cursor = self._db.execute(
                "UPDATE outbound_messages SET status=?, outcome=?, last_error=?,"
                " next_retry_at=?, claimed_at=NULL, claimed_by='', resolved_at=?,"
                " metadata=json_set(COALESCE(metadata,'{}'), '$.resolution', json(?)),"
                " updated_at=? WHERE id=? AND status=?",
                (
                    target_status,
                    target_outcome,
                    f"manual resolve ({normalized}): {note or 'no note'}",
                    now if normalized == "retry" else 0.0,
                    now,
                    resolution,
                    now,
                    record_id,
                    STATUS_UNKNOWN_OUTCOME,
                ),
            )
            changed = cursor.rowcount == 1
        self._forget_active(record_id)
        return changed

    # -- introspection -----------------------------------------------------------

    def list_pending(self, channel: str | None = None) -> list[OutboundRecord]:
        where, params = "", []
        if channel is not None:
            where, params = "AND channel=?", [channel]
        rows = self._db.execute(
            f"SELECT {_COLUMNS} FROM outbound_messages"
            f" WHERE status IN ('pending','sending') {where} ORDER BY id",
            params,
        ).fetchall()
        return [self._record(row) for row in rows]  # type: ignore[misc]

    def list_by_status(
        self,
        status: str,
        *,
        channel: str | None = None,
        limit: int | None = None,
    ) -> list[OutboundRecord]:
        """Rows matching a legacy status or a ledger outcome name.

        ``list_by_status("failed_retryable")``, ``("unknown_outcome")``,
        ``("dead_target")`` and the legacy ``pending``/``sending``/``dead`` all
        work; the match is ``status=? OR outcome=?``.
        """
        clauses, params = ["(status=? OR outcome=?)"], [str(status), str(status)]
        if channel is not None:
            clauses.append("channel=?")
            params.append(channel)
        sql = f"SELECT {_COLUMNS} FROM outbound_messages WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._db.execute(sql, params).fetchall()
        return [self._record(row) for row in rows]  # type: ignore[misc]

    def counts(self, channel: str | None = None) -> dict[str, int]:
        where, params = "", []
        if channel is not None:
            where, params = "WHERE channel=?", [channel]
        rows = self._db.execute(
            f"SELECT status, COUNT(*) FROM outbound_messages {where} GROUP BY status", params
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    def outcome_counts(self, channel: str | None = None) -> dict[str, int]:
        where, params = "", []
        if channel is not None:
            where, params = "WHERE channel=?", [channel]
        rows = self._db.execute(
            f"SELECT outcome, COUNT(*) FROM outbound_messages {where}"
            " GROUP BY outcome",
            params,
        ).fetchall()
        return {str(outcome): int(count) for outcome, count in rows if outcome}

    @staticmethod
    def _resolve_ref(
        record_id: int | str | None, key: str | None
    ) -> tuple[int | None, str]:
        """Normalize the ``(record_id | key)`` overload used by settle helpers."""
        if key is not None:
            return None, str(key)
        if isinstance(record_id, str):
            return None, record_id
        return record_id, ""

    @staticmethod
    def _record(row: tuple) -> OutboundRecord:
        return OutboundRecord(
            id=int(row[0]),
            idempotency_key=str(row[1]),
            channel=str(row[2]),
            account=str(row[3]),
            chat_id=str(row[4]),
            content=str(row[5]),
            reply_to=str(row[6]),
            attachments=json.loads(row[7] or "[]"),
            metadata=json.loads(row[8] or "{}"),
            attempts=int(row[9]),
            status=str(row[10]),
            next_retry_at=float(row[11]),
            last_error=str(row[12] or ""),
            outcome=str(row[13] or ""),
            send_started_at=float(row[14] or 0.0),
            resolved_at=float(row[15] or 0.0),
        )


__all__ = [
    "RETRY_DELAYS_SECONDS",
    "CLAIM_LEASE_SECONDS",
    "STATUS_PENDING",
    "STATUS_SENDING",
    "STATUS_DELIVERED",
    "STATUS_DEAD",
    "STATUS_UNKNOWN_OUTCOME",
    "OUTCOME_DELIVERED",
    "OUTCOME_FAILED_RETRYABLE",
    "OUTCOME_UNKNOWN",
    "OUTCOME_DEAD_LETTER",
    "OUTCOME_DEAD_TARGET",
    "TERMINAL_STATUSES",
    "CRASH_UNKNOWN_ERROR",
    "DeliveryQueue",
    "OutboundRecord",
    "idempotency_key",
]
