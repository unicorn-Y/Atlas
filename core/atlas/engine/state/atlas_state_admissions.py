"""Durable admission ledger for ``SessionDB``: the fail-closed session input queue.

Every session input becomes one durable ``session_admissions`` row, admitted once per
``(principal, target session, request id)``, claimed from its session's FIFO head under one
authority epoch and one execution generation, and settled with terminal evidence. A started
admission whose settlement was lost on a restart becomes ``unknown``: it blocks later claims
and receipts for that session until an explicit resolution, and is never replayed blindly.

The ledger tables live in the one existing Atlas state database. They are created by
:func:`ensure_admissions_schema` / :func:`ensure_persistence_ledger_schema` (both idempotent)
and are deliberately not part of ``SCHEMA_SQL``: these functions are the single authority for
the ledger DDL. ``SessionAdmissionsMixin`` is composed into ``SessionDB`` and must never
import ``atlas_state`` (an import cycle); it uses the store's ``_execute_write`` /
``_read_ctx`` conventions.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from typing import Any, Mapping, Sequence

from atlas.storage.contracts.errors import (
    AdmissionConflict,
    FenceStale,
    InvalidParams,
    LedgerNotFound,
    StaleFenceKind,
    UnknownOutcomeBarrier,
)
from atlas.engine.state.atlas_state_worker_executions import (
    SessionWorkerExecutionsMixin,
    ensure_worker_executions_schema,
)

__all__ = [
    "ADMISSION_INTENTS",
    "ADMISSION_OUTCOMES",
    "ADMISSION_REQUEUED",
    "ADMISSION_SETTLE_OUTCOMES",
    "ADMISSION_STATUSES",
    "PERSISTENCE_LEDGER_MIXINS",
    "SessionAdmissionsMixin",
    "admission_digest",
    "ensure_admissions_schema",
    "ensure_persistence_ledger_schema",
]

#: The stored intents (``session_admissions.intent`` CHECK).
ADMISSION_INTENTS = ("queue", "steer", "redirect")

#: The stored statuses (``session_admissions.status`` CHECK).
ADMISSION_STATUSES = ("queued", "started", "unknown", "terminal")

#: Statuses that still own a FIFO position or a barrier.
ADMISSION_PENDING_STATUSES = ("queued", "started", "unknown")

#: The terminal outcomes this ledger writes.
ADMISSION_OUTCOMES = frozenset(
    {"completed", "interrupted", "rejected", "failed", "cancelled", "steered", "steering"}
)

#: The outcomes a settlement (and an explicit resolution) may write; ``cancelled`` belongs to
#: :meth:`~SessionAdmissionsMixin.cancel_admission` and ``steering`` is a transfer state.
ADMISSION_SETTLE_OUTCOMES = frozenset({"completed", "interrupted", "rejected", "failed"})

#: The explicit resolution outcome that puts an ``unknown`` admission back at its FIFO position.
ADMISSION_REQUEUED = "requeued"

_MAX_TEXT = 1024

_ADMISSIONS_DDL = (
    """
    CREATE TABLE IF NOT EXISTS session_admissions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        admission_id TEXT NOT NULL UNIQUE,
        request_id TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        target_session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
        lineage_json TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        intent TEXT NOT NULL CHECK (intent IN ('queue', 'steer', 'redirect')),
        status TEXT NOT NULL CHECK (status IN ('queued', 'started', 'unknown', 'terminal')),
        outcome TEXT,
        owner_epoch INTEGER,
        generation INTEGER,
        UNIQUE (principal_id, target_session_id, request_id),
        CHECK (status != 'started' OR (owner_epoch IS NOT NULL AND generation IS NOT NULL))
    )
    """,
    "CREATE INDEX IF NOT EXISTS session_admissions_pending "
    "ON session_admissions(target_session_id, status, seq)",
    "CREATE INDEX IF NOT EXISTS idx_session_admissions_principal_request "
    "ON session_admissions(principal_id, request_id, target_session_id)",
    "CREATE INDEX IF NOT EXISTS idx_session_admissions_status_seq "
    "ON session_admissions(status, seq)",
)


def ensure_admissions_schema(conn: sqlite3.Connection) -> None:
    """Create the admission ledger table and indexes when absent; safe to call on every open.

    Plain ``execute`` statements, never ``executescript``: the caller may already hold a
    write transaction, and ``executescript`` would commit it.
    """
    for statement in _ADMISSIONS_DDL:
        conn.execute(statement)


def ensure_persistence_ledger_schema(conn: sqlite3.Connection) -> None:
    """The one schema wiring hook: create every HPACK-11 ledger table in the existing state DB.

    The controller calls this from ``SessionDB._init_schema`` and from
    ``reconcile_state_schema`` (both idempotent), after the canonical tables exist.
    """
    ensure_admissions_schema(conn)
    ensure_worker_executions_schema(conn)


def admission_digest(*, target_session_id: str, payload: Any, intent: str) -> str:
    """The canonical payload identity of one admission: SHA-256 over target, payload and intent."""
    try:
        encoded = json.dumps(
            {"target": target_session_id, "payload": payload, "intent": intent},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8", errors="surrogatepass")
    except (TypeError, ValueError) as exc:
        raise InvalidParams(f"admission payload is not JSON-encodable: {exc}") from exc
    return hashlib.sha256(encoded).hexdigest()


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        raise InvalidParams(f"{field} must be a non-empty string of at most {_MAX_TEXT} characters")
    return value


def _require_count(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidParams(f"{field} must be a non-negative integer")
    return value


def _require_settle_outcome(outcome: Any) -> str:
    if outcome not in ADMISSION_SETTLE_OUTCOMES:
        raise InvalidParams(f"outcome must be one of {sorted(ADMISSION_SETTLE_OUTCOMES)!r}")
    return outcome


def _encode_json(value: Any, field: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidParams(f"{field} is not JSON-encodable: {exc}") from exc


def _admission_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """One admission row as a record: the stored payload decoded, the payload text and digest internal."""
    if row is None:
        return None
    record = dict(row)
    record["payload"] = json.loads(record.pop("payload_json"))
    record["lineage"] = tuple(json.loads(record.pop("lineage_json")))
    record.pop("payload_digest", None)
    return record


def _pending_sql(session_id: str, *, pending_only: bool, status: str | None) -> tuple[str, list[Any]]:
    clauses = ["target_session_id = ?"]
    params: list[Any] = [session_id]
    if pending_only:
        clauses.append("status IN ('queued', 'started', 'unknown')")
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    return " AND ".join(clauses), params


class SessionAdmissionsMixin:
    """Admission ledger verbs for ``SessionDB`` (HPACK-11).

    Every write verb runs in one ``BEGIN IMMEDIATE`` transaction through the store's
    ``_execute_write``; reads use ``_read_ctx``. Fence violations raise ``FenceStale`` and
    never overwrite durable state; an ``unknown`` admission is a fail-closed barrier that only
    an explicit resolution clears.
    """

    # ── Writes ────────────────────────────────────────────────────────────

    def admit(
        self,
        *,
        principal_id: str,
        session_id: str,
        request_id: str,
        payload: Mapping[str, Any],
        owner_epoch: int,
        intent: str = "queue",
        lineage: Sequence[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Admit one input; returns ``(row, created)``.

        The digest dedup identity is ``(principal, session, request)``: the same identity with
        the same digest returns the existing row and ``created`` False, a different digest
        raises ``AdmissionConflict``. The target session must exist.
        """
        _require_text(principal_id, "principal_id")
        _require_text(session_id, "session_id")
        _require_text(request_id, "request_id")
        if not isinstance(payload, Mapping):
            raise InvalidParams("payload must be a mapping")
        _require_count(owner_epoch, "owner_epoch")
        if intent not in ADMISSION_INTENTS:
            raise InvalidParams(f"intent must be one of {ADMISSION_INTENTS!r}")
        lineage_ids = tuple(lineage) if lineage is not None else (session_id,)
        if not lineage_ids or any(not isinstance(item, str) or not item for item in lineage_ids):
            raise InvalidParams("lineage must be a non-empty sequence of session ids")
        payload_text = _encode_json(dict(payload), "payload")
        lineage_text = _encode_json(list(lineage_ids), "lineage")
        digest = admission_digest(target_session_id=session_id, payload=json.loads(payload_text), intent=intent)

        def write(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
                raise LedgerNotFound("session", session_id)
            existing = conn.execute(
                "SELECT * FROM session_admissions "
                "WHERE principal_id = ? AND target_session_id = ? AND request_id = ?",
                (principal_id, session_id, request_id),
            ).fetchone()
            if existing is not None:
                if existing["payload_digest"] != digest:
                    raise AdmissionConflict(
                        "admission",
                        existing["admission_id"],
                        detail="this request id was already admitted with another payload",
                    )
                return _admission_row(existing), False
            admission_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO session_admissions(admission_id, request_id, principal_id, target_session_id, "
                "lineage_json, payload_json, payload_digest, intent, status, owner_epoch) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)",
                (admission_id, request_id, principal_id, session_id, lineage_text, payload_text, digest, intent, owner_epoch),
            )
            row = conn.execute(
                "SELECT * FROM session_admissions WHERE admission_id = ?", (admission_id,)
            ).fetchone()
            return _admission_row(row), True

        return self._execute_write(write)

    def claim_admission(self, admission_id: str, owner_epoch: int, generation: int) -> dict[str, Any]:
        """Start the FIFO head under ``owner_epoch`` at the session's next generation.

        ``generation`` is the session generation the caller observed. The claim is refused
        when another admission for the target session is queued or started ahead of this row
        (``AdmissionConflict``), while an ``unknown`` row of the session is an
        ``UnknownOutcomeBarrier``, and when ``generation`` is not the session's current one or
        ``owner_epoch`` is older than the epoch the row was admitted under
        (``FenceStale``).
        """
        _require_text(admission_id, "admission_id")
        _require_count(owner_epoch, "owner_epoch")
        _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._admission_or_raise(conn, admission_id)
            session_id = row["target_session_id"]
            status = row["status"]
            if status == "unknown":
                raise UnknownOutcomeBarrier("session", session_id)
            if status == "terminal":
                raise AdmissionConflict("admission", admission_id, detail="already terminal")
            if status == "started":
                raise AdmissionConflict("admission", admission_id, detail="already started")
            admitted_epoch = row["owner_epoch"]
            if admitted_epoch is not None and owner_epoch < int(admitted_epoch):
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "admission", admission_id)
            barrier = conn.execute(
                "SELECT admission_id FROM session_admissions "
                "WHERE target_session_id = ? AND status = 'unknown' LIMIT 1",
                (session_id,),
            ).fetchone()
            if barrier is not None:
                raise UnknownOutcomeBarrier("session", session_id)
            head = conn.execute(
                "SELECT admission_id FROM session_admissions "
                "WHERE target_session_id = ? AND status IN ('queued', 'started') ORDER BY seq LIMIT 1",
                (session_id,),
            ).fetchone()
            if head is None or head["admission_id"] != admission_id:
                raise AdmissionConflict(
                    "admission", admission_id, detail=f"not the FIFO head of session {session_id!r}"
                )
            current = self._runtime_generation(conn, session_id)
            if generation != current:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "session", session_id)
            next_generation = current + 1
            changed = conn.execute(
                "UPDATE session_admissions SET status = 'started', owner_epoch = ?, generation = ? "
                "WHERE admission_id = ? AND status = 'queued'",
                (owner_epoch, next_generation, admission_id),
            )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            return _admission_row(self._admission_or_raise(conn, admission_id))

        return self._execute_write(write)

    def settle_admission(
        self,
        admission_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        """Settle a started admission as terminal with ``outcome``.

        The optional fences must match the row, and the row must still be its session's
        current generation; an exact replay (already terminal with this outcome) returns the
        row unchanged. A queued row never started and an ``unknown`` row needs an explicit
        resolution instead.
        """
        _require_text(admission_id, "admission_id")
        _require_settle_outcome(outcome)
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")
        if generation is not None:
            _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._admission_or_raise(conn, admission_id)
            status = row["status"]
            if status == "terminal":
                if row["outcome"] == outcome:
                    return _admission_row(row)
                raise AdmissionConflict(
                    "admission", admission_id, detail=f"already settled as {row['outcome']!r}"
                )
            if status == "unknown":
                raise UnknownOutcomeBarrier("admission", admission_id)
            if status != "started":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            if owner_epoch is not None and int(row["owner_epoch"]) != owner_epoch:
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "admission", admission_id)
            if generation is not None and int(row["generation"]) != generation:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            current = self._runtime_generation(conn, row["target_session_id"])
            if int(row["generation"]) != current:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            changed = conn.execute(
                "UPDATE session_admissions SET status = 'terminal', outcome = ? "
                "WHERE admission_id = ? AND status = 'started'",
                (outcome, admission_id),
            )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            return _admission_row(self._admission_or_raise(conn, admission_id))

        return self._execute_write(write)

    def cancel_admission(self, admission_id: str, *, owner_epoch: int | None = None) -> dict[str, Any]:
        """Cancel a still-queued admission as terminal ``cancelled``.

        A terminal row is returned unchanged (idempotent cancel). A started row is a live
        claim and refuses; an ``unknown`` row refuses until resolved.
        """
        _require_text(admission_id, "admission_id")
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._admission_or_raise(conn, admission_id)
            status = row["status"]
            if status == "terminal":
                return _admission_row(row)
            if status == "unknown":
                raise UnknownOutcomeBarrier("admission", admission_id)
            if status == "started":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            if owner_epoch is not None and int(row["owner_epoch"]) != owner_epoch:
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "admission", admission_id)
            conn.execute(
                "UPDATE session_admissions SET status = 'terminal', outcome = 'cancelled' "
                "WHERE admission_id = ? AND status = 'queued'",
                (admission_id,),
            )
            return _admission_row(self._admission_or_raise(conn, admission_id))

        return self._execute_write(write)

    def mark_unknown_admissions(self, *, owner_epoch: int | None = None) -> int:
        """Recovery: a started admission without a settlement becomes ``unknown``.

        Called on open/restart. With an ``owner_epoch`` only foreign-epoch started rows are
        marked, so a caller does not recover its own live claims; without one every started
        row is recovered. Returns how many rows were marked.
        """
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")

        def write(conn: sqlite3.Connection) -> int:
            if owner_epoch is None:
                changed = conn.execute(
                    "UPDATE session_admissions SET status = 'unknown' WHERE status = 'started'"
                )
            else:
                changed = conn.execute(
                    "UPDATE session_admissions SET status = 'unknown' "
                    "WHERE status = 'started' AND (owner_epoch IS NULL OR owner_epoch <> ?)",
                    (owner_epoch,),
                )
            return int(changed.rowcount)

        return self._execute_write(write)

    def resolve_unknown_admission(
        self, admission_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        """The explicit resolution of an ``unknown`` admission; never a blind replay.

        ``outcome="requeued"`` returns the row to its original FIFO position as ``queued``
        under the resolving ``epoch`` (its generation is kept as the row's high-water mark, so
        the session's generation counter never regresses; the next claim assigns the next
        one). Any terminal outcome settles the row. ``generation`` must be the row's
        generation and a terminal row already holding this outcome replays.
        """
        _require_text(admission_id, "admission_id")
        _require_count(epoch, "epoch")
        _require_count(generation, "generation")
        requeue = outcome == ADMISSION_REQUEUED
        if not requeue:
            _require_settle_outcome(outcome)

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._admission_or_raise(conn, admission_id)
            if int(row["generation"] or 0) != generation:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            if row["status"] == "terminal":
                stored = row["outcome"]
                if not requeue and stored == outcome:
                    return _admission_row(row)
                raise AdmissionConflict(
                    "admission", admission_id, detail=f"already settled as {stored!r}"
                )
            if row["status"] != "unknown":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            if requeue:
                changed = conn.execute(
                    "UPDATE session_admissions SET status = 'queued', outcome = NULL, owner_epoch = ? "
                    "WHERE admission_id = ? AND status = 'unknown'",
                    (epoch, admission_id),
                )
            else:
                changed = conn.execute(
                    "UPDATE session_admissions SET status = 'terminal', outcome = ? "
                    "WHERE admission_id = ? AND status = 'unknown'",
                    (outcome, admission_id),
                )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "admission", admission_id)
            return _admission_row(self._admission_or_raise(conn, admission_id))

        return self._execute_write(write)

    # ── Reads ─────────────────────────────────────────────────────────────

    def admission_status(self, admission_id: str) -> dict[str, Any] | None:
        """The admission row, or ``None`` when absent."""
        with self._read_ctx() as conn:
            return _admission_row(
                conn.execute(
                    "SELECT * FROM session_admissions WHERE admission_id = ?", (admission_id,)
                ).fetchone()
            )

    def list_admissions(
        self,
        session_id: str | None = None,
        *,
        pending_only: bool = False,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Admission rows in ``seq`` order, optionally scoped to one session, pending rows, or a status."""
        if status is not None and status not in ADMISSION_STATUSES:
            raise InvalidParams(f"status must be one of {ADMISSION_STATUSES!r}")
        with self._read_ctx() as conn:
            if session_id is None:
                sql = "SELECT * FROM session_admissions"
                params: list[Any] = []
                clauses: list[str] = []
                if pending_only:
                    clauses.append("status IN ('queued', 'started', 'unknown')")
                if status is not None:
                    clauses.append("status = ?")
                    params.append(status)
                if clauses:
                    sql += " WHERE " + " AND ".join(clauses)
                sql += " ORDER BY seq"
                return [_admission_row(row) for row in conn.execute(sql, params)]
            where, params = _pending_sql(session_id, pending_only=pending_only, status=status)
            return [
                _admission_row(row)
                for row in conn.execute(
                    f"SELECT * FROM session_admissions WHERE {where} ORDER BY seq", params
                )
            ]

    def runtime_generation(self, session_id: str) -> int:
        """The session's current runtime generation: the highest generation any claim assigned it."""
        with self._read_ctx() as conn:
            return self._runtime_generation(conn, session_id)

    # ── Internals ─────────────────────────────────────────────────────────

    @staticmethod
    def _admission_or_raise(conn: sqlite3.Connection, admission_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM session_admissions WHERE admission_id = ?", (admission_id,)
        ).fetchone()
        if row is None:
            raise LedgerNotFound("admission", admission_id)
        return row

    @staticmethod
    def _runtime_generation(conn: sqlite3.Connection, session_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM session_admissions WHERE target_session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0] or 0)


#: The mixin classes the controller adds to ``SessionDB`` so one store serves both ledgers.
#: Kept here (not imported by ``SessionDB``) so this package stays free of import cycles:
#:
#:   class SessionDB(SessionAdmissionsMixin, SessionWorkerExecutionsMixin, <existing mixins...>):
#:
PERSISTENCE_LEDGER_MIXINS = (SessionAdmissionsMixin, SessionWorkerExecutionsMixin)
