"""Durable worker execution ledger for ``SessionDB``: executions and their receipt stream.

A background worker owns one ``worker_executions`` row fenced by an authority epoch and an
execution generation. Every durable write it makes is one *receipted* operation: the receipt
row and the domain write commit in the same SQLite transaction, so a retry of the same
``(execution_id, sequence, payload_digest)`` replays the stored result instead of executing
the domain write twice.

The three tables this module owns live in the one existing Atlas state database; they are
created by :func:`ensure_worker_executions_schema` (idempotent) and never added to
``SCHEMA_SQL``. ``SessionWorkerExecutionsMixin`` is designed to be composed into
``SessionDB`` and therefore must never import ``atlas_state`` (an import cycle); it uses the
store's connection conventions (``_execute_write`` for one write transaction,
``_read_ctx`` for reads).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from typing import Any, Callable, Mapping, Optional

from atlas.storage.contracts.errors import (
    AdmissionConflict,
    FenceStale,
    InvalidParams,
    LedgerNotFound,
    ProofRejected,
    StaleFenceKind,
    UnknownOutcomeBarrier,
)

__all__ = [
    "WORKER_KINDS",
    "WORKER_RECEIPT_STATUSES",
    "WORKER_STATUSES",
    "SessionWorkerExecutionsMixin",
    "ensure_worker_executions_schema",
]

#: The stored producer kinds (``worker_executions.kind`` CHECK).
WORKER_KINDS = ("cron", "child", "compute", "kanban")

#: The stored execution statuses (``worker_executions.status`` CHECK).
WORKER_STATUSES = ("registered", "running", "unknown", "terminal")

#: Statuses in which a receipt may still be recorded.
WORKER_RECEIPT_STATUSES = ("registered", "running")

_WORKER_EXECUTIONS_DDL = (
    """
    CREATE TABLE IF NOT EXISTS worker_executions (
        execution_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE RESTRICT,
        kind TEXT NOT NULL CHECK (kind IN ('cron', 'child', 'compute', 'kanban')),
        owner_epoch INTEGER NOT NULL CHECK (owner_epoch >= 0),
        generation INTEGER NOT NULL CHECK (generation >= 0),
        status TEXT NOT NULL CHECK (status IN ('registered', 'running', 'unknown', 'terminal')),
        adoption_digest TEXT NOT NULL,
        last_sequence INTEGER NOT NULL DEFAULT 0 CHECK (last_sequence >= 0),
        outcome TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_worker_executions_session_status "
    "ON worker_executions(session_id, status)",
    """
    CREATE TABLE IF NOT EXISTS worker_receipts (
        execution_id TEXT NOT NULL REFERENCES worker_executions(execution_id) ON DELETE RESTRICT,
        sequence INTEGER NOT NULL CHECK (sequence > 0),
        payload_digest TEXT NOT NULL,
        result_json TEXT NOT NULL,
        PRIMARY KEY (execution_id, sequence)
    )
    """,
)

_MAX_TEXT = 1024


def ensure_worker_executions_schema(conn: sqlite3.Connection) -> None:
    """Create the worker ledger tables and indexes when absent; safe to call on every open.

    Runs plain ``execute`` statements, never ``executescript``: the caller may already hold a
    write transaction (``SessionDB._execute_write``), and ``executescript`` would commit it.
    """
    for statement in _WORKER_EXECUTIONS_DDL:
        conn.execute(statement)


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        raise InvalidParams(f"{field} must be a non-empty string of at most {_MAX_TEXT} characters")
    return value


def _require_count(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise InvalidParams(f"{field} must be a non-negative integer")
    return value


def _require_sequence(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise InvalidParams("expected_sequence must be an integer of at least 1")
    return value


def _secret_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _encode_result(result: Any) -> str:
    """The receipt's stored result: JSON text, validated so a replay can always decode it."""
    if isinstance(result, str):
        try:
            json.loads(result)
        except (TypeError, ValueError) as exc:
            raise InvalidParams(f"result_json is not valid JSON text: {exc}") from exc
        return result
    try:
        return json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidParams(f"result_json is not JSON-encodable: {exc}") from exc


def _execution_row(row: sqlite3.Row | Mapping[str, Any] | None) -> Optional[dict[str, Any]]:
    """One ``worker_executions`` row as a record; the adoption digest is not published."""
    if row is None:
        return None
    record = dict(row)
    record.pop("adoption_digest", None)
    return record


def _receipt_row(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    record["result"] = json.loads(record.pop("result_json"))
    return record


class SessionWorkerExecutionsMixin:
    """Worker execution and receipt verbs for ``SessionDB`` (HPACK-11).

    ``SessionDB``'s connection conventions are used throughout: ``_execute_write(fn)`` runs
    ``fn(conn)`` in one ``BEGIN IMMEDIATE`` transaction with bounded retry, and ``_read_ctx()``
    yields a read connection. Nothing here commits, opens a second connection, or duplicates
    the store's SQL.
    """

    # ── Writes ────────────────────────────────────────────────────────────

    def register_worker_execution(
        self,
        *,
        execution_id: str,
        session_id: str,
        kind: str,
        owner_epoch: int,
        generation: int,
        adoption_secret: str,
    ) -> dict[str, Any]:
        """Register an execution; an exact re-register is idempotent, any other row conflicts.

        The adoption digest is the SHA-256 of ``adoption_secret``. A row already stored under
        this ``execution_id`` is returned when session, generation, kind, owner epoch and
        digest all match; any mismatch raises ``AdmissionConflict``.
        """
        _require_text(execution_id, "execution_id")
        _require_text(session_id, "session_id")
        if kind not in WORKER_KINDS:
            raise InvalidParams(f"kind must be one of {WORKER_KINDS!r}")
        _require_count(owner_epoch, "owner_epoch")
        _require_count(generation, "generation")
        _require_text(adoption_secret, "adoption_secret")
        digest = _secret_digest(adoption_secret)

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
                raise LedgerNotFound("session", session_id)
            existing = conn.execute(
                "SELECT * FROM worker_executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if existing is not None:
                same = (
                    existing["session_id"],
                    int(existing["generation"]),
                    existing["kind"],
                    int(existing["owner_epoch"]),
                    existing["adoption_digest"],
                ) == (session_id, generation, kind, owner_epoch, digest)
                if not same:
                    raise AdmissionConflict(
                        "worker_execution",
                        execution_id,
                        detail="already registered with another session, generation, kind, epoch or adoption digest",
                    )
                return _execution_row(existing)
            conn.execute(
                "INSERT INTO worker_executions(execution_id, session_id, kind, owner_epoch, generation, "
                "status, adoption_digest, last_sequence) VALUES(?, ?, ?, ?, ?, 'registered', ?, 0)",
                (execution_id, session_id, kind, owner_epoch, generation, digest),
            )
            return _execution_row(
                conn.execute(
                    "SELECT * FROM worker_executions WHERE execution_id = ?", (execution_id,)
                ).fetchone()
            )

        return self._execute_write(write)

    def start_worker_execution(
        self, *, execution_id: str, owner_epoch: int, generation: int
    ) -> dict[str, Any]:
        """Move a registered execution to ``running`` under the caller's epoch and generation.

        A running row owned by the same fences is returned unchanged (idempotent start). A
        foreign epoch raises ``FenceStale(STALE_EPOCH)``; another generation, a terminal row,
        or a row owned by an unknown-outcome recovery raises the matching refusal.
        """
        _require_text(execution_id, "execution_id")
        _require_count(owner_epoch, "owner_epoch")
        _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._worker_execution_or_raise(conn, execution_id)
            status = row["status"]
            if status == "unknown":
                raise UnknownOutcomeBarrier("worker_execution", execution_id)
            if status == "terminal":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            self._check_worker_fences(row, execution_id, owner_epoch=owner_epoch, generation=generation)
            if status == "registered":
                changed = conn.execute(
                    "UPDATE worker_executions SET status = 'running' "
                    "WHERE execution_id = ? AND status = 'registered'",
                    (execution_id,),
                )
                if changed.rowcount != 1:
                    raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            return _execution_row(self._worker_execution_or_raise(conn, execution_id))

        return self._execute_write(write)

    def record_worker_receipt(
        self,
        execution_id: str,
        expected_sequence: int,
        payload_digest: str,
        result_json: Any,
        write_fn: Callable[[sqlite3.Connection], Any] | None = None,
        *,
        session_id: str | None = None,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> Any:
        """Commit one sequenced receipt and its domain write in the same transaction.

        ``write_fn(conn)`` is the domain mutation: it runs on the receipt's transaction
        connection, must not commit, and its failure rolls the receipt back with it. A
        transaction-level retry forced by SQLite re-runs the whole callback (the failed
        attempt rolled back entirely), so ``write_fn`` must be a plain transaction-scoped
        mutation, like the store's other write callbacks. An exact duplicate (same sequence
        and digest) returns the stored result and never runs ``write_fn`` again; a committed
        sequence with another digest conflicts; a sequence other than ``last_sequence + 1``
        is refused as out of order. An execution recovered as ``unknown`` refuses receipts
        until it is explicitly resolved.

        The optional ``session_id``/``owner_epoch``/``generation`` are the worker owner's
        fences: when supplied they are enforced inside the transaction before the committed
        receipt is even read, so a stale owner cannot replay or append a receipt. A different
        session raises ``AdmissionConflict``; a different generation or epoch raises
        ``FenceStale(STALE_GENERATION)`` / ``FenceStale(STALE_EPOCH)``.
        """
        _require_text(execution_id, "execution_id")
        sequence = _require_sequence(expected_sequence)
        _require_text(payload_digest, "payload_digest")
        encoded = _encode_result(result_json)
        if write_fn is not None and not callable(write_fn):
            raise InvalidParams("write_fn must be callable")
        if session_id is not None:
            _require_text(session_id, "session_id")
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")
        if generation is not None:
            _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> Any:
            row = self._worker_execution_or_raise(conn, execution_id)
            if session_id is not None and row["session_id"] != session_id:
                raise AdmissionConflict(
                    "worker_receipt",
                    execution_id,
                    detail=f"execution is assigned to session {row['session_id']!r}",
                )
            if generation is not None and int(row["generation"]) != generation:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            if owner_epoch is not None and int(row["owner_epoch"]) != owner_epoch:
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "worker_execution", execution_id)
            committed = conn.execute(
                "SELECT * FROM worker_receipts WHERE execution_id = ? AND sequence = ?",
                (execution_id, sequence),
            ).fetchone()
            if committed is not None:
                if committed["payload_digest"] != payload_digest:
                    raise AdmissionConflict(
                        "worker_receipt",
                        f"{execution_id}:{sequence}",
                        detail="another payload was committed at this sequence",
                    )
                return json.loads(committed["result_json"])
            status = row["status"]
            if status == "unknown":
                raise UnknownOutcomeBarrier("worker_execution", execution_id)
            if status not in WORKER_RECEIPT_STATUSES:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            expected = int(row["last_sequence"]) + 1
            if sequence != expected:
                raise InvalidParams(
                    f"expected_sequence {sequence} is out of order for execution {execution_id!r}: "
                    f"the next committed sequence is {expected}"
                )
            if write_fn is not None:
                write_fn(conn)
            conn.execute(
                "INSERT INTO worker_receipts(execution_id, sequence, payload_digest, result_json) "
                "VALUES(?, ?, ?, ?)",
                (execution_id, sequence, payload_digest, encoded),
            )
            conn.execute(
                "UPDATE worker_executions SET last_sequence = ?, status = 'running' WHERE execution_id = ?",
                (sequence, execution_id),
            )
            return json.loads(encoded)

        return self._execute_write(write)

    def settle_worker_execution(
        self,
        execution_id: str,
        outcome: str,
        *,
        owner_epoch: int | None = None,
        generation: int | None = None,
    ) -> dict[str, Any]:
        """Settle a running or unknown execution as terminal, recording ``outcome``.

        An exact replay (already terminal with the same outcome) returns the row unchanged. A
        registered row never started; a different outcome on a terminal row conflicts.
        Settling an ``unknown`` execution requires both fences explicitly: the recovery
        verdict is not cleared without naming the owning epoch and the execution generation,
        so a caller that cannot prove both must go through
        :meth:`resolve_unknown_worker_execution` (or supply them here).
        """
        _require_text(execution_id, "execution_id")
        _require_text(outcome, "outcome")
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")
        if generation is not None:
            _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._worker_execution_or_raise(conn, execution_id)
            status = row["status"]
            if status == "terminal":
                if row["outcome"] == outcome:
                    return _execution_row(row)
                raise AdmissionConflict(
                    "worker_execution", execution_id, detail=f"already settled as {row['outcome']!r}"
                )
            if status == "registered":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            if status == "unknown":
                if owner_epoch is None:
                    raise FenceStale(StaleFenceKind.STALE_EPOCH, "worker_execution", execution_id)
                if generation is None:
                    raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            self._check_worker_fences(row, execution_id, owner_epoch=owner_epoch, generation=generation)
            changed = conn.execute(
                "UPDATE worker_executions SET status = 'terminal', outcome = ? "
                "WHERE execution_id = ? AND status IN ('running', 'unknown')",
                (outcome, execution_id),
            )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            return _execution_row(self._worker_execution_or_raise(conn, execution_id))

        return self._execute_write(write)

    def recover_unknown_worker_executions(self, *, owner_epoch: int | None = None) -> int:
        """Recovery: a running execution without a settlement becomes ``unknown``.

        Called on open/restart. With an ``owner_epoch`` the caller's own live executions are
        left running and only foreign-epoch rows are recovered; without one every running row
        is recovered. Returns how many rows were marked.
        """
        if owner_epoch is not None:
            _require_count(owner_epoch, "owner_epoch")

        def write(conn: sqlite3.Connection) -> int:
            if owner_epoch is None:
                changed = conn.execute(
                    "UPDATE worker_executions SET status = 'unknown' WHERE status = 'running'"
                )
            else:
                changed = conn.execute(
                    "UPDATE worker_executions SET status = 'unknown' "
                    "WHERE status = 'running' AND owner_epoch <> ?",
                    (owner_epoch,),
                )
            return int(changed.rowcount)

        return self._execute_write(write)

    def resolve_unknown_worker_execution(
        self, execution_id: str, outcome: str, *, epoch: int, generation: int
    ) -> dict[str, Any]:
        """The explicit resolution of an ``unknown`` execution: terminal with ``outcome``.

        ``epoch`` is the resolving authority epoch and ``generation`` must be the row's
        generation; a terminal row already holding this outcome replays. Replaying the work
        itself is never implied and never performed here.
        """
        _require_text(execution_id, "execution_id")
        _require_text(outcome, "outcome")
        _require_count(epoch, "epoch")
        _require_count(generation, "generation")

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._worker_execution_or_raise(conn, execution_id)
            if int(row["generation"]) != generation:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            if row["status"] == "terminal":
                if row["outcome"] == outcome:
                    return _execution_row(row)
                raise AdmissionConflict(
                    "worker_execution", execution_id, detail=f"already settled as {row['outcome']!r}"
                )
            if row["status"] != "unknown":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            changed = conn.execute(
                "UPDATE worker_executions SET status = 'terminal', outcome = ? "
                "WHERE execution_id = ? AND status = 'unknown'",
                (outcome, execution_id),
            )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            return _execution_row(self._worker_execution_or_raise(conn, execution_id))

        return self._execute_write(write)

    def adopt_worker_execution(
        self,
        *,
        execution_id: str,
        session_id: str,
        generation: int,
        adoption_secret: str,
        owner_epoch: int,
    ) -> dict[str, Any]:
        """Re-own an execution under a newer epoch on proof of its adoption secret.

        The row must be assigned to ``session_id`` and carry ``generation``; an epoch older
        than the row's raises ``FenceStale(STALE_EPOCH)``, a digest mismatch raises
        ``ProofRejected``, and a terminal row is refused. Adoption never rewinds
        ``last_sequence`` and never replays a receipt.
        """
        _require_text(execution_id, "execution_id")
        _require_text(session_id, "session_id")
        _require_count(generation, "generation")
        _require_text(adoption_secret, "adoption_secret")
        _require_count(owner_epoch, "owner_epoch")
        digest = _secret_digest(adoption_secret)

        def write(conn: sqlite3.Connection) -> dict[str, Any]:
            row = self._worker_execution_or_raise(conn, execution_id)
            if row["session_id"] != session_id:
                raise AdmissionConflict(
                    "worker_execution", execution_id, detail=f"assigned to session {row['session_id']!r}"
                )
            if int(row["generation"]) != generation:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            if row["status"] == "terminal":
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            if not hmac.compare_digest(str(row["adoption_digest"]), digest):
                raise ProofRejected("worker_execution", execution_id, detail="adoption secret does not match")
            if owner_epoch < int(row["owner_epoch"]):
                raise FenceStale(StaleFenceKind.STALE_EPOCH, "worker_execution", execution_id)
            changed = conn.execute(
                "UPDATE worker_executions SET owner_epoch = ?, status = 'running' "
                "WHERE execution_id = ? AND status IN ('registered', 'running', 'unknown')",
                (owner_epoch, execution_id),
            )
            if changed.rowcount != 1:
                raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)
            return _execution_row(self._worker_execution_or_raise(conn, execution_id))

        return self._execute_write(write)

    # ── Reads ─────────────────────────────────────────────────────────────

    def worker_execution_status(self, execution_id: str) -> dict[str, Any] | None:
        """The execution row, or ``None`` when absent."""
        with self._read_ctx() as conn:
            return _execution_row(
                conn.execute("SELECT * FROM worker_executions WHERE execution_id = ?", (execution_id,)).fetchone()
            )

    def list_worker_executions(
        self, session_id: str | None = None, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        """Execution rows in insertion order, optionally scoped to a session and a status."""
        if status is not None and status not in WORKER_STATUSES:
            raise InvalidParams(f"status must be one of {WORKER_STATUSES!r}")
        sql = "SELECT * FROM worker_executions"
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid"
        with self._read_ctx() as conn:
            return [_execution_row(row) for row in conn.execute(sql, params)]

    def worker_receipts(self, execution_id: str) -> list[dict[str, Any]]:
        """The execution's committed receipts in sequence order, with results decoded."""
        with self._read_ctx() as conn:
            return [
                _receipt_row(row)
                for row in conn.execute(
                    "SELECT * FROM worker_receipts WHERE execution_id = ? ORDER BY sequence",
                    (execution_id,),
                )
            ]

    # ── Internals ─────────────────────────────────────────────────────────

    @staticmethod
    def _worker_execution_or_raise(conn: sqlite3.Connection, execution_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM worker_executions WHERE execution_id = ?", (execution_id,)).fetchone()
        if row is None:
            raise LedgerNotFound("worker_execution", execution_id)
        return row

    @staticmethod
    def _check_worker_fences(
        row: sqlite3.Row,
        execution_id: str,
        *,
        owner_epoch: int | None,
        generation: int | None,
    ) -> None:
        if owner_epoch is not None and int(row["owner_epoch"]) != owner_epoch:
            raise FenceStale(StaleFenceKind.STALE_EPOCH, "worker_execution", execution_id)
        if generation is not None and int(row["generation"]) != generation:
            raise FenceStale(StaleFenceKind.STALE_GENERATION, "worker_execution", execution_id)