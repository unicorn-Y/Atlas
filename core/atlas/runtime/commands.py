"""Discovery and on-demand rendering for user-authored slash commands."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import shlex
import sqlite3
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import yaml

from atlas.runtime.command_registry import (
    refresh_dynamic_commands,
)

logger = logging.getLogger(__name__)

def refresh_user_command_registry() -> int:
    """Signal that file-backed user/project command definitions have changed."""
    return refresh_dynamic_commands()


#: The four ZCode acknowledgement states plus the two terminal extras Atlas
#: already needed (``noop`` for a guard that deliberately decides nothing and
#: ``failed`` for a backend that could not decide). ``duplicate`` is a replay
#: of an earlier terminal fact, never a second execution.
COMMAND_ACK_STATUSES: Final[frozenset[str]] = frozenset({
    "accepted", "rejected", "stale", "duplicate", "noop", "failed",
})
COMMAND_ACK_EVENTS: Final[tuple[str, ...]] = (
    "command/accepted", "command/rejected", "command/stale",
    "command/duplicate", "command/noop", "command/failed",
)
COMMAND_EVENTS: Final[frozenset[str]] = frozenset({
    "command/run", "command/done", *COMMAND_ACK_EVENTS,
})
#: Bounded durable ack facts per session (ZCode's idempotencyTablePerSession).
MAX_COMMAND_ACKS_PER_SESSION: Final[int] = 512
#: Bounded discarded-input ledger per session. The ledger is forensic, not a
#: message store; old rows are pruned once the bound is crossed.
MAX_DISCARDED_INPUTS_PER_SESSION: Final[int] = 512


class CommandInvocationStore:
    """Append-only durable log for human slash-command execution events.

    The log carries the whole acknowledgement lifecycle, not just run/done:
    ``command/accepted`` / ``command/rejected`` / ``command/stale`` /
    ``command/duplicate`` (and ``noop`` / ``failed``) are separate facts, so a
    retried client can query why an invocation did not execute instead of
    guessing from a missing ``command/done``. The table is append-only; the
    bounded queryable projections live in :class:`CommandAckLedger`.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            self._migrate_legacy_schema(db)
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS command_invocation_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    command_name TEXT NOT NULL,
                    input_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    reason_code TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS command_events_no_update
                BEFORE UPDATE ON command_invocation_events
                BEGIN SELECT RAISE(ABORT, 'command events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS command_events_no_delete
                BEFORE DELETE ON command_invocation_events
                BEGIN SELECT RAISE(ABORT, 'command events are append-only'); END;
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    @staticmethod
    def _migrate_legacy_schema(db: sqlite3.Connection) -> None:
        """Widen a pre-ack table without losing its append-only rows.

        Older stores declare ``CHECK(event IN ('command/run','command/done'))``
        and lack ``reason_code``/``message``. SQLite cannot alter a CHECK, so
        the table is rebuilt inside one transaction; the triggers are dropped
        first and recreated by ``__init__`` for the new table.
        """
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='command_invocation_events'",
        ).fetchone()
        if row is None or not row[0]:
            return
        sql = str(row[0])
        if "command/accepted" in sql and "reason_code" in sql:
            return
        db.executescript(
            """
            DROP TRIGGER IF EXISTS command_events_no_update;
            DROP TRIGGER IF EXISTS command_events_no_delete;
            ALTER TABLE command_invocation_events RENAME TO command_events_legacy;
            CREATE TABLE command_invocation_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                invocation_id TEXT NOT NULL,
                event TEXT NOT NULL,
                command_name TEXT NOT NULL,
                input_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                reason_code TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            INSERT INTO command_invocation_events
                (event_id, invocation_id, event, command_name, input_json, status,
                 result_json, error, reason_code, message, created_at)
            SELECT event_id, invocation_id, event, command_name, input_json, status,
                   result_json, error, '', '', created_at
            FROM command_events_legacy;
            DROP TABLE command_events_legacy;
            """
        )

    def command_run(
        self, command_name: str, arguments: dict[str, Any], *,
        invocation_id: str | None = None,
    ) -> str:
        invocation_id = invocation_id or uuid.uuid4().hex
        with self._connect() as db:
            db.execute(
                "INSERT INTO command_invocation_events "
                "(invocation_id,event,command_name,input_json,created_at) VALUES (?,?,?,?,?)",
                (invocation_id, "command/run", command_name,
                 json.dumps(arguments, ensure_ascii=False, default=str),
                 datetime.now(UTC).isoformat()),
            )
        return invocation_id

    def command_ack(
        self,
        invocation_id: str,
        event: str,
        command_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        status: str = "",
        reason_code: str = "",
        message: str = "",
    ) -> None:
        """Append one acknowledgement fact before/without a run/done pair."""
        if event not in COMMAND_ACK_EVENTS:
            raise ValueError(f"unsupported command ack event: {event}")
        if status and status not in COMMAND_ACK_STATUSES:
            raise ValueError(f"unsupported command ack status: {status}")
        with self._connect() as db:
            db.execute(
                "INSERT INTO command_invocation_events "
                "(invocation_id,event,command_name,input_json,status,reason_code,"
                "message,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (invocation_id, event, command_name,
                 json.dumps(arguments or {}, ensure_ascii=False, default=str),
                 status or event.removeprefix("command/"), reason_code, message,
                 datetime.now(UTC).isoformat()),
            )

    def command_done(
        self, invocation_id: str, *, status: str, result: Any = None, error: str = "",
    ) -> None:
        with self._connect() as db:
            row = db.execute(
                "SELECT command_name,input_json FROM command_invocation_events "
                "WHERE invocation_id=? AND event='command/run' ORDER BY event_id LIMIT 1",
                (invocation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown command invocation: {invocation_id}")
            db.execute(
                "INSERT INTO command_invocation_events "
                "(invocation_id,event,command_name,input_json,status,result_json,error,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (invocation_id, "command/done", row[0], row[1], status,
                 json.dumps(result, ensure_ascii=False, default=str) if result is not None else "",
                 error, datetime.now(UTC).isoformat()),
            )

    def events(self, invocation_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            if invocation_id is None:
                rows = db.execute("SELECT * FROM command_invocation_events ORDER BY event_id").fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM command_invocation_events WHERE invocation_id=? ORDER BY event_id",
                    (invocation_id,),
                ).fetchall()
        return [dict(row) for row in rows]


@dataclass(frozen=True)
class CommandEnvelope:
    """One client command invocation, identified by ``command_id``.

    ``command_id`` is the idempotency key: retrying the same id with the same
    request identity returns the earlier terminal acknowledgement
    (``duplicate``); reusing it for a different request is ``rejected`` with
    ``proto.commandConflict``. ``base_revision`` is the optimistic-concurrency
    watermark: a mismatch is ``stale``, never a silent re-execution.
    """

    command_id: str
    command: str
    arguments: dict[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    client_id: str = ""
    priority: str = "next"
    base_revision: int | None = None
    issued_at: str = ""
    kind: str = "command"

    @property
    def identity(self) -> str:
        """Stable request identity; mutable display fields are excluded."""
        payload = [self.client_id, self.command, self.session_id, self.arguments]
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "command": self.command,
            "arguments": dict(self.arguments),
            "session_id": self.session_id,
            "client_id": self.client_id,
            "priority": self.priority,
            "base_revision": self.base_revision,
            "issued_at": self.issued_at,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class CommandAck:
    """The answer a client can replay and query by ``command_id``."""

    command_id: str
    status: str
    reason_code: str = ""
    message: str = ""
    revision_at_decision: int = 0
    result: Any = None
    admission_seq: int | None = None
    session_id: str | None = None
    #: Atlas keeps the legacy ``invocation_id`` (one run/done pair) on the ack
    #: so an old ``/api/commands/invoke`` client can still load the event log.
    #: ZCode's CommandAck has no such field.
    invocation_id: str = ""

    def __post_init__(self) -> None:
        if self.status not in COMMAND_ACK_STATUSES:
            raise ValueError(f"unsupported command ack status: {self.status}")

    @property
    def executed(self) -> bool:
        return self.status == "accepted"

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "command_id": self.command_id,
            "status": self.status,
            "reason_code": self.reason_code,
            "message": self.message,
            "revision_at_decision": self.revision_at_decision,
            "result": self.result,
            "admission_seq": self.admission_seq,
            "session_id": self.session_id,
        }
        if self.invocation_id:
            payload["invocation_id"] = self.invocation_id
        return payload


@dataclass(frozen=True)
class CommandGuardDecision:
    """A business guard's verdict, mirroring ZCode's ``GuardDecision``."""

    verdict: str = "allow"  # allow | reject | stale | noop
    reason_code: str = ""
    message: str = ""
    result: Any = None


def _guard_decision(value: Any) -> CommandGuardDecision:
    if value is None or value is True:
        return CommandGuardDecision()
    if value is False:
        return CommandGuardDecision("reject", "command.rejected")
    if isinstance(value, CommandGuardDecision):
        return value
    if isinstance(value, dict):
        return CommandGuardDecision(
            str(value.get("verdict") or "allow"),
            str(value.get("reason_code") or ""),
            str(value.get("message") or ""),
            value.get("result"),
        )
    text = str(value)
    if text in {"allow", "reject", "stale", "noop"}:
        return CommandGuardDecision(text)
    return CommandGuardDecision("allow")


@dataclass
class CommandOutcome:
    """One admission decision plus the mandatory settle hook for execution."""

    kind: str  # execute | ack
    ack: CommandAck
    envelope: CommandEnvelope
    admission_seq: int | None = None
    admitted_at: str = ""
    settle: Callable[..., Any] | None = None

    async def complete(
        self, *, status: str = "accepted", result: Any = None,
        error: str = "", message: str = "",
    ) -> CommandAck:
        if self.kind != "execute" or self.settle is None:
            return self.ack
        return await self.settle(
            status=status, result=result, error=error, message=message,
        )


class CommandAckLedger:
    """Durable, bounded ack facts and the discarded-input ledger.

    The ledger is the cold-query source: an in-process ack cache dies with the
    process, but a retried command still must learn that its earlier attempt
    was rejected/stale/discarded. Rows are bounded per session and pruned on
    write, so a chatty client cannot grow the store without limit.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        max_acks_per_session: int = MAX_COMMAND_ACKS_PER_SESSION,
        max_discarded_per_session: int = MAX_DISCARDED_INPUTS_PER_SESSION,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_acks_per_session = max(1, int(max_acks_per_session))
        self.max_discarded_per_session = max(1, int(max_discarded_per_session))
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS command_ack_facts (
                    session_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    revision_at_decision INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL DEFAULT '',
                    identity TEXT NOT NULL DEFAULT '',
                    admission_seq INTEGER,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(session_id, command_id)
                );
                CREATE INDEX IF NOT EXISTS command_ack_facts_created
                    ON command_ack_facts(session_id, created_at);
                CREATE TABLE IF NOT EXISTS command_discarded_inputs (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    command_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    command TEXT NOT NULL DEFAULT '',
                    input_json TEXT NOT NULL DEFAULT '{}',
                    reason_code TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    discarded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS command_discarded_lookup
                    ON command_discarded_inputs(session_id, command_id);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    @staticmethod
    def _bucket(session_id: str | None) -> str:
        return session_id or "@global"

    def record_ack(
        self, ack: CommandAck, *, identity: str = "", admission_seq: int | None = None,
    ) -> None:
        bucket = self._bucket(ack.session_id)
        with self._connect() as db:
            db.execute(
                "INSERT INTO command_ack_facts "
                "(session_id,command_id,status,reason_code,message,revision_at_decision,"
                "result_json,identity,admission_seq,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(session_id,command_id) DO UPDATE SET "
                "status=excluded.status,reason_code=excluded.reason_code,"
                "message=excluded.message,revision_at_decision=excluded.revision_at_decision,"
                "result_json=excluded.result_json,"
                "identity=CASE WHEN excluded.identity='' THEN identity ELSE excluded.identity END,"
                "admission_seq=COALESCE(excluded.admission_seq, admission_seq),"
                "created_at=excluded.created_at",
                (bucket, ack.command_id, ack.status, ack.reason_code, ack.message,
                 int(ack.revision_at_decision or 0),
                 json.dumps(ack.result, ensure_ascii=False, default=str)
                 if ack.result is not None else "",
                 identity, admission_seq, datetime.now(UTC).isoformat()),
            )
            self._prune(
                db, "command_ack_facts", bucket, self.max_acks_per_session,
            )

    def lookup_ack(self, session_id: str | None, command_id: str) -> dict[str, Any] | None:
        bucket = self._bucket(session_id)
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM command_ack_facts WHERE session_id=? AND command_id=?",
                (bucket, command_id),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["result"] = _load_json(data.pop("result_json", ""))
        return data

    def discard_input(
        self,
        envelope: CommandEnvelope,
        *,
        reason_code: str,
        message: str = "",
    ) -> int:
        bucket = self._bucket(envelope.session_id)
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO command_discarded_inputs "
                "(command_id,session_id,command,input_json,reason_code,message,discarded_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (envelope.command_id, bucket, envelope.command,
                 json.dumps(envelope.arguments, ensure_ascii=False, default=str),
                 reason_code, message, datetime.now(UTC).isoformat()),
            )
            event_id = int(cursor.lastrowid or 0)
            self._prune(
                db, "command_discarded_inputs", bucket, self.max_discarded_per_session,
            )
        return event_id

    def discarded_input(
        self, session_id: str | None, command_id: str,
    ) -> dict[str, Any] | None:
        bucket = self._bucket(session_id)
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM command_discarded_inputs WHERE session_id=? AND command_id=? "
                "ORDER BY event_id DESC LIMIT 1",
                (bucket, command_id),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["input"] = _load_json(data.pop("input_json", ""))
        return data

    def discarded_inputs(
        self, session_id: str | None = None, *, limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), self.max_discarded_per_session))
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            if session_id is None:
                rows = db.execute(
                    "SELECT * FROM command_discarded_inputs ORDER BY event_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM command_discarded_inputs WHERE session_id=? "
                    "ORDER BY event_id DESC LIMIT ?",
                    (self._bucket(session_id), limit),
                ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["input"] = _load_json(data.pop("input_json", ""))
            result.append(data)
        return result

    def discarded_count(self, session_id: str | None = None) -> int:
        with self._connect() as db:
            if session_id is None:
                row = db.execute("SELECT COUNT(*) FROM command_discarded_inputs").fetchone()
            else:
                row = db.execute(
                    "SELECT COUNT(*) FROM command_discarded_inputs WHERE session_id=?",
                    (self._bucket(session_id),),
                ).fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _prune(db: sqlite3.Connection, table: str, bucket: str, limit: int) -> None:
        # The table name is internal, never user input.
        db.execute(
            f"DELETE FROM {table} WHERE session_id=? AND rowid NOT IN ("  # noqa: S608
            f"SELECT rowid FROM {table} WHERE session_id=? "
            "ORDER BY rowid DESC LIMIT ?)",
            (bucket, bucket, limit),
        )


@dataclass
class _CommandEntry:
    ack: CommandAck
    identity: str
    final: Any = None


@dataclass
class _SessionBook:
    in_flight: dict[str, _CommandEntry] = field(default_factory=dict)
    live: dict[str, _CommandEntry] = field(default_factory=dict)
    settled: dict[str, _CommandEntry] = field(default_factory=dict)
    admission_seq: int = 0
    revision: int | None = None


class CommandInbox:
    """Per-session command admission: dedup, ordering, stale and query.

    Semantics ported from ZCode's ``command-inbox.ts``:

    * ``duplicate`` - the same ``command_id`` + identity was already seen; the
      earlier terminal ack is replayed and the body is **not** executed again.
    * ``rejected`` — invalid payload / unknown session / same id with a
      different request identity (``proto.commandConflict``).
    * ``stale`` — the caller's ``base_revision`` no longer matches.
    * ``accepted`` — admitted once, with a monotonic per-session
      ``admission_seq`` so order is observable even across async callers.
    * ``noop`` — a guard deliberately decided nothing; remembered for retries.
    * ``failed`` — a backend could not produce a decision.

    ``query`` answers from in-flight/live/settled facts first, then the durable
    ack ledger, then the discarded-input ledger (which is where a prompt that
    was dropped on resume/cancel leaves its trace).
    """

    def __init__(
        self,
        ledger: CommandAckLedger | None = None,
        *,
        max_settled_per_session: int = MAX_COMMAND_ACKS_PER_SESSION,
        revision_lookup: Callable[[str], int | None] | None = None,
        session_lookup: Callable[[str], bool] | None = None,
        persistent_lookups: Sequence[Callable[[str | None, str], Any]] = (),
    ) -> None:
        self.ledger = ledger
        self.max_settled_per_session = max(1, int(max_settled_per_session))
        self._revision_lookup = revision_lookup
        self._session_lookup = session_lookup
        self._persistent_lookups = tuple(persistent_lookups)
        self._books: dict[str, _SessionBook] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _bucket(session_id: str | None) -> str:
        return session_id or "@global"

    def _book(self, session_id: str | None) -> _SessionBook:
        return self._books.setdefault(self._bucket(session_id), _SessionBook())

    def revision(self, session_id: str | None) -> int:
        book = self._books.get(self._bucket(session_id))
        if book is not None and book.revision is not None:
            return int(book.revision)
        if self._revision_lookup is not None:
            try:
                value = self._revision_lookup(str(session_id or ""))
            except Exception:  # noqa: BLE001 - unknown revision is 0, not a crash
                value = None
            return int(value or 0)
        return 0

    def set_revision(self, session_id: str | None, revision: int | None) -> None:
        with self._lock:
            self._book(session_id).revision = None if revision is None else int(revision)

    def bump_revision(self, session_id: str | None) -> int:
        with self._lock:
            book = self._book(session_id)
            book.revision = self.revision(session_id) + 1
            return book.revision

    async def handle(
        self,
        envelope: CommandEnvelope,
        *,
        session_exists: Callable[[str], bool] | None = None,
        guard: Callable[[CommandEnvelope], Any] | None = None,
    ) -> CommandOutcome:
        """Admit one envelope; ``execute`` outcomes must be settled exactly once."""
        invalid = self._validate(envelope)
        if invalid is not None:
            return self._ack_only(envelope, invalid)
        identity = envelope.identity
        existing: _CommandEntry | None = None
        conflict: CommandAck | None = None
        with self._lock:
            book = self._book(envelope.session_id)
            existing = (
                book.in_flight.get(envelope.command_id)
                or book.live.get(envelope.command_id)
                or book.settled.get(envelope.command_id)
            )
            if existing is not None and existing.identity and identity != existing.identity:
                conflict = CommandAck(
                    envelope.command_id, "rejected",
                    reason_code="proto.commandConflict",
                    message="Command ID was already used for a different request.",
                    revision_at_decision=self.revision(envelope.session_id),
                    session_id=envelope.session_id,
                )
        if conflict is not None:
            return self._reject(
                envelope, conflict.reason_code, conflict.message,
                revision_at_decision=conflict.revision_at_decision,
            )
        if existing is not None:
            ack = await self._replay_duplicate(existing)
            return CommandOutcome("ack", ack, envelope)
        if self.ledger is not None:
            cold = self.ledger.lookup_ack(envelope.session_id, envelope.command_id)
            if cold is not None:
                ack = _ack_from_row(cold, envelope.command_id, envelope.session_id)
                return CommandOutcome("ack", _as_duplicate(ack), envelope)
        checker = session_exists or self._session_lookup
        if envelope.session_id and checker is not None:
            try:
                exists = bool(checker(envelope.session_id))
            except Exception:  # noqa: BLE001 - an unknown session is not a match
                exists = False
            if not exists:
                return self._reject(
                    envelope, "proto.sessionNotFound", "Session is not available.",
                )
        if envelope.base_revision is not None:
            revision = self.revision(envelope.session_id)
            if int(envelope.base_revision) != revision:
                return self._reject(
                    envelope, "proto.staleRevision",
                    f"Command was based on revision {envelope.base_revision}, "
                    f"current revision is {revision}.",
                    status="stale", revision_at_decision=revision,
                )
        decision_input = guard(envelope) if guard is not None else None
        if inspect.isawaitable(decision_input):
            decision_input = await decision_input
        decision = _guard_decision(decision_input)
        if decision.verdict in {"reject", "stale"}:
            return self._reject(
                envelope, decision.reason_code or f"command.{decision.verdict}",
                decision.message, status=decision.verdict,
            )
        if decision.verdict == "noop":
            ack = CommandAck(
                envelope.command_id, "noop", reason_code=decision.reason_code,
                message=decision.message,
                revision_at_decision=self.revision(envelope.session_id),
                result=decision.result, session_id=envelope.session_id,
            )
            with self._lock:
                self._remember_settled(envelope.session_id, ack, identity)
            if self.ledger is not None:
                self.ledger.record_ack(ack, identity=identity)
            return CommandOutcome("ack", ack, envelope)
        with self._lock:
            book = self._book(envelope.session_id)
            book.admission_seq += 1
            seq = book.admission_seq
            ack = CommandAck(
                envelope.command_id, "accepted",
                revision_at_decision=self.revision(envelope.session_id),
                admission_seq=seq, session_id=envelope.session_id,
            )
            final = asyncio.get_running_loop().create_future()
            entry = _CommandEntry(ack=ack, identity=identity, final=final)
            book.in_flight[envelope.command_id] = entry
        if self.ledger is not None:
            self.ledger.record_ack(ack, identity=identity, admission_seq=seq)
        admitted_at = datetime.now(UTC).isoformat()
        outcome = CommandOutcome(
            "execute", ack, envelope, admission_seq=seq, admitted_at=admitted_at,
        )
        outcome.settle = lambda **kwargs: self._settle(
            envelope, seq, identity, final, **kwargs,
        )
        return outcome

    async def _replay_duplicate(self, entry: _CommandEntry) -> CommandAck:
        if entry.final is not None and not entry.final.done():
            try:
                final = await asyncio.shield(entry.final)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a broken settle still replays the ack
                final = entry.ack
            return _as_duplicate(final)
        return _as_duplicate(entry.ack)

    async def _settle(
        self, envelope: CommandEnvelope, seq: int, identity: str, final: Any,
        *, status: str = "accepted", result: Any = None, error: str = "",
        message: str = "",
    ) -> CommandAck:
        final_status = "failed" if (status == "failed" or error) else "accepted"
        ack = CommandAck(
            envelope.command_id, final_status,
            reason_code="" if final_status == "accepted" else "command.failed",
            message=message or error,
            revision_at_decision=self.revision(envelope.session_id),
            result=result, admission_seq=seq, session_id=envelope.session_id,
        )
        with self._lock:
            book = self._book(envelope.session_id)
            book.in_flight.pop(envelope.command_id, None)
            self._remember_settled(envelope.session_id, ack, identity)
        if self.ledger is not None:
            self.ledger.record_ack(ack, identity=identity, admission_seq=seq)
        if final is not None and not final.done():
            final.set_result(ack)
        return ack

    def _ack_only(self, envelope: CommandEnvelope, ack: CommandAck) -> CommandOutcome:
        if self.ledger is not None and ack.status in {"rejected", "stale", "failed"}:
            self.ledger.record_ack(ack)
        return CommandOutcome("ack", ack, envelope)

    def _reject(
        self, envelope: CommandEnvelope, reason_code: str, message: str = "",
        *, status: str = "rejected", revision_at_decision: int | None = None,
    ) -> CommandOutcome:
        ack = CommandAck(
            envelope.command_id, status, reason_code=reason_code, message=message,
            revision_at_decision=(
                self.revision(envelope.session_id)
                if revision_at_decision is None else revision_at_decision
            ),
            session_id=envelope.session_id,
        )
        if envelope.kind == "input" and self.ledger is not None:
            self.ledger.discard_input(
                envelope, reason_code=reason_code, message=message,
            )
        return self._ack_only(envelope, ack)

    @staticmethod
    def _validate(envelope: CommandEnvelope) -> CommandAck | None:
        if not str(envelope.command_id or "").strip():
            return CommandAck("", "rejected", reason_code="proto.invalidPayload",
                              message="command_id is required.")
        if not str(envelope.command or "").strip():
            return CommandAck(envelope.command_id, "rejected",
                              reason_code="proto.invalidPayload",
                              message="command name is required.",
                              session_id=envelope.session_id)
        if not isinstance(envelope.arguments, dict):
            return CommandAck(envelope.command_id, "rejected",
                              reason_code="proto.invalidPayload",
                              message="arguments must be an object.",
                              session_id=envelope.session_id)
        if envelope.priority not in {"now", "next", "later"}:
            return CommandAck(envelope.command_id, "rejected",
                              reason_code="proto.invalidPayload",
                              message="priority must be now, next or later.",
                              session_id=envelope.session_id)
        return None

    def _remember_settled(
        self, session_id: str | None, ack: CommandAck, identity: str,
    ) -> None:
        book = self._book(session_id)
        book.settled.pop(ack.command_id, None)
        book.settled[ack.command_id] = _CommandEntry(ack=ack, identity=identity)
        while len(book.settled) > self.max_settled_per_session:
            oldest = next(iter(book.settled), None)
            if oldest is None:
                break
            book.settled.pop(oldest, None)

    # -- queued live input -------------------------------------------------

    def pin_live_input(
        self, envelope: CommandEnvelope, ack: CommandAck | None = None,
    ) -> None:
        """Pin an admitted but not-yet-executed input so churn cannot evict it."""
        with self._lock:
            book = self._book(envelope.session_id)
            previous = (
                book.in_flight.pop(envelope.command_id, None)
                or book.live.get(envelope.command_id)
                or book.settled.get(envelope.command_id)
            )
            pinned = ack or (previous.ack if previous is not None else CommandAck(
                envelope.command_id, "accepted",
                revision_at_decision=self.revision(envelope.session_id),
                session_id=envelope.session_id,
            ))
            book.live[envelope.command_id] = _CommandEntry(
                ack=pinned, identity=envelope.identity,
            )

    def release_live_input(
        self, envelope: CommandEnvelope, final_ack: CommandAck | None = None,
    ) -> None:
        with self._lock:
            book = self._book(envelope.session_id)
            live = book.live.pop(envelope.command_id, None)
            if final_ack is not None or live is not None:
                self._remember_settled(
                    envelope.session_id, final_ack or live.ack, envelope.identity,
                )

    def discard_input(
        self,
        envelope: CommandEnvelope,
        *,
        reason_code: str,
        message: str = "",
    ) -> int | None:
        """Drop a pinned/queued input and leave a durable discard fact."""
        with self._lock:
            book = self._book(envelope.session_id)
            book.live.pop(envelope.command_id, None)
            book.in_flight.pop(envelope.command_id, None)
            ack = CommandAck(
                envelope.command_id, "rejected", reason_code=reason_code,
                message=message,
                revision_at_decision=self.revision(envelope.session_id),
                result={"discarded": True},
                session_id=envelope.session_id,
            )
            self._remember_settled(envelope.session_id, ack, envelope.identity)
        if self.ledger is None:
            return None
        self.ledger.record_ack(ack, identity=envelope.identity)
        return self.ledger.discard_input(
            envelope, reason_code=reason_code, message=message,
        )

    # -- query -------------------------------------------------------------

    async def query(
        self,
        keys: Sequence[tuple[str | None, str] | dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Answer ``(key, ack | "unknown")`` for 1..N command ids."""
        results: list[dict[str, Any]] = []
        for key in keys:
            if isinstance(key, dict):
                session_id = key.get("session_id")
                command_id = str(key.get("command_id") or "")
            else:
                session_id, command_id = key[0], str(key[1])
            ack = await self.query_one(session_id, command_id)
            results.append({
                "session_id": session_id, "command_id": command_id,
                "result": ack.to_dict() if ack is not None else "unknown",
            })
        return results

    async def query_one(
        self, session_id: str | None, command_id: str,
    ) -> CommandAck | None:
        if not command_id:
            return None
        entry: _CommandEntry | None = None
        with self._lock:
            book = self._books.get(self._bucket(session_id))
            if book is not None:
                entry = (
                    book.in_flight.get(command_id)
                    or book.live.get(command_id)
                    or book.settled.get(command_id)
                )
        if entry is not None:
            if entry.final is not None and not entry.final.done():
                try:
                    return await asyncio.shield(entry.final)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    return entry.ack
            return entry.ack
        if self.ledger is not None:
            cold = self.ledger.lookup_ack(session_id, command_id)
            if cold is not None:
                return _ack_from_row(cold, command_id, session_id)
            discarded = self.ledger.discarded_input(session_id, command_id)
            if discarded is not None:
                return CommandAck(
                    command_id, "rejected",
                    reason_code=str(discarded.get("reason_code") or "input.discarded"),
                    message=str(discarded.get("message") or ""),
                    session_id=session_id,
                    result={"discarded": True,
                            "discarded_at": discarded.get("discarded_at")},
                )
        for lookup in self._persistent_lookups:
            try:
                found = lookup(session_id, command_id)
                if inspect.isawaitable(found):
                    found = await found
            except Exception:  # noqa: BLE001 - one broken source must not fail query
                found = None
            if found is None:
                continue
            if isinstance(found, CommandAck):
                return found
            if isinstance(found, dict) and found.get("status") in COMMAND_ACK_STATUSES:
                return _ack_from_row(found, command_id, session_id)
        return None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                bucket: {
                    "in_flight": sorted(book.in_flight),
                    "live": sorted(book.live),
                    "settled": sorted(book.settled),
                    "admission_seq": book.admission_seq,
                    "revision": book.revision,
                }
                for bucket, book in self._books.items()
            }


def _load_json(text: str) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return None


def _ack_from_row(
    row: dict[str, Any], command_id: str, session_id: str | None,
) -> CommandAck:
    status = str(row.get("status") or "")
    if status not in COMMAND_ACK_STATUSES:
        status = "failed"
    return CommandAck(
        command_id, status,
        reason_code=str(row.get("reason_code") or ""),
        message=str(row.get("message") or ""),
        revision_at_decision=int(row.get("revision_at_decision") or 0),
        result=row.get("result"),
        admission_seq=row.get("admission_seq"),
        session_id=row.get("session_id", session_id) or session_id,
    )


def _as_duplicate(ack: CommandAck) -> CommandAck:
    # ``failed`` is a terminal fact: a retry must not be relabelled as a
    # successful replay, or a UI would offer "already done" for a broken run.
    if ack.status == "failed":
        return ack
    return CommandAck(
        ack.command_id, "duplicate", reason_code=ack.reason_code,
        message=ack.message, revision_at_decision=ack.revision_at_decision,
        result=ack.result, admission_seq=ack.admission_seq,
        session_id=ack.session_id,
    )


@dataclass(frozen=True)
class RegisteredSlashCommand:
    name: str
    description: str
    input: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    registration_id: str


class SlashCommandRegistry:
    """Runtime registry for plugin commands invoked directly by a human."""

    def __init__(self):
        self._commands: dict[str, RegisteredSlashCommand] = {}
        self._lock = threading.RLock()
        self._inbox: CommandInbox | None = None
        self._inbox_ledger_path: str = ""

    def register(
        self, name: str, description: str, input: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
    ) -> Callable[[], None]:
        command_name = name.strip()
        if not command_name or not callable(handler):
            raise ValueError("slash command requires a name and callable handler")
        command = RegisteredSlashCommand(command_name, description, dict(input), handler, uuid.uuid4().hex)
        with self._lock:
            if command_name in self._commands:
                raise ValueError(f"slash command already registered: {command_name}")
            self._commands[command_name] = command

        def dispose() -> None:
            with self._lock:
                current = self._commands.get(command_name)
                if current and current.registration_id == command.registration_id:
                    self._commands.pop(command_name, None)

        return dispose

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"name": item.name, "description": item.description, "input": dict(item.input)}
                for item in sorted(self._commands.values(), key=lambda value: value.name.casefold())
            ]

    async def invoke(
        self, name: str, arguments: dict[str, Any], *, event_store: CommandInvocationStore,
    ) -> Any:
        _invocation_id, result = await self.invoke_with_id(name, arguments, event_store=event_store)
        return result

    async def invoke_with_id(
        self, name: str, arguments: dict[str, Any], *, event_store: CommandInvocationStore,
    ) -> tuple[str, Any]:
        with self._lock:
            command = self._commands.get(name)
        if command is None:
            raise KeyError(f"unknown slash command: {name}")
        invocation_id = event_store.command_run(command.name, arguments)
        try:
            result = command.handler(arguments)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 - handler failures become a failed ack
            event_store.command_done(invocation_id, status="error", error=str(exc))
            raise
        event_store.command_done(invocation_id, status="ok", result=result)
        return invocation_id, result

    def command_inbox(
        self, event_store: CommandInvocationStore | None = None,
        *, ledger_path: str | Path | None = None,
    ) -> CommandInbox:
        """Return this registry's admission inbox (one per process).

        The inbox keeps dedup/order facts in memory and the replay/query facts
        in the durable ledger. When a store is supplied its database becomes
        the ledger path, so acks survive a restart next to the invocation log.
        """
        resolved = str(ledger_path or (event_store.path if event_store is not None else ""))
        if self._inbox is None or (resolved and resolved != self._inbox_ledger_path):
            ledger = CommandAckLedger(resolved) if resolved else None
            self._inbox = CommandInbox(ledger)
            self._inbox_ledger_path = resolved
        return self._inbox

    async def invoke_envelope(
        self,
        envelope: CommandEnvelope,
        *,
        event_store: CommandInvocationStore,
        inbox: CommandInbox | None = None,
        session_exists: Callable[[str], bool] | None = None,
        guard: Callable[[CommandEnvelope], Any] | None = None,
    ) -> CommandAck:
        """Admit and (on acceptance only) execute one command envelope.

        This is the kernel command entry with ZCode's four-state ack contract:
        a duplicate/stale/rejected envelope never reaches the handler, and its
        ack is durably queryable by ``command_id``. Unlike
        :meth:`invoke_with_id`, failures are returned as a ``failed`` ack
        instead of raising, because the caller needs the same replayable
        answer a retry would receive.
        """
        active_inbox = inbox or self.command_inbox(event_store)
        outcome = await active_inbox.handle(
            envelope, session_exists=session_exists, guard=guard,
        )
        if outcome.kind != "execute":
            self._record_ack_event(event_store, envelope, outcome.ack)
            return outcome.ack
        with self._lock:
            command = self._commands.get(envelope.command)
        if command is None:
            ack = await outcome.complete(
                status="failed", error=f"unknown slash command: {envelope.command}",
            )
            self._record_ack_event(event_store, envelope, ack)
            return ack
        invocation_id = uuid.uuid4().hex
        # The acknowledgement fact is keyed by the client's durable
        # ``command_id`` (its idempotency key), while run/done keep the legacy
        # invocation id a pre-ack client queries. Both live in the same table.
        event_store.command_ack(
            envelope.command_id or invocation_id, "command/accepted", command.name,
            envelope.arguments, status="accepted",
        )
        try:
            event_store.command_run(
                command.name, envelope.arguments, invocation_id=invocation_id,
            )
            result = command.handler(envelope.arguments)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # noqa: BLE001 - handler failures become a failed ack
            event_store.command_done(invocation_id, status="error", error=str(exc))
            ack = await outcome.complete(status="failed", error=str(exc))
            return replace(ack, invocation_id=invocation_id)
        event_store.command_done(invocation_id, status="ok", result=result)
        ack = await outcome.complete(status="accepted", result=result)
        return replace(ack, invocation_id=invocation_id)

    @staticmethod
    def _record_ack_event(
        event_store: CommandInvocationStore, envelope: CommandEnvelope,
        ack: CommandAck,
    ) -> None:
        event = (
            f"command/{ack.status}"
            if ack.status in {"rejected", "stale", "duplicate", "noop", "failed"}
            else "command/rejected"
        )
        event_store.command_ack(
            envelope.command_id or uuid.uuid4().hex, event, envelope.command,
            envelope.arguments, status=ack.status, reason_code=ack.reason_code,
            message=ack.message,
        )


async def execute_command_envelope(
    envelope: CommandEnvelope,
    *,
    registry: SlashCommandRegistry,
    event_store: CommandInvocationStore,
    inbox: CommandInbox | None = None,
    session_exists: Callable[[str], bool] | None = None,
    guard: Callable[[CommandEnvelope], Any] | None = None,
) -> CommandAck:
    """Run one envelope through the registry with the ack contract.

    Kept as a function so a kernel/CLI caller does not need to own a registry
    instance just to admit and query commands.
    """
    return await registry.invoke_envelope(
        envelope, event_store=event_store, inbox=inbox,
        session_exists=session_exists, guard=guard,
    )


async def query_command_acks(
    inbox: CommandInbox,
    keys: Sequence[tuple[str | None, str] | dict[str, Any]],
) -> list[dict[str, Any]]:
    """Answer ``(session_id, command_id)`` queries; unknown ids stay ``unknown``."""
    return await inbox.query(keys)


@dataclass(frozen=True)
class CommandSource:
    name: str
    root: Path
    priority: int
    plugin: bool = False


@dataclass(frozen=True)
class UserCommand:
    id: str
    name: str
    description: str
    argument_hint: str
    source: str
    source_priority: int
    path: str | None = None
    recipe_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "argument_hint": self.argument_hint, "source": self.source,
            "source_priority": self.source_priority,
            "recipe_id": self.recipe_id,
        }


@dataclass
class RenderedCommand:
    prompt: str
    model: str | None = None
    tool_allow: list[str] | None = None
    tool_deny: list[str] = field(default_factory=list)
    mode: str | None = None
    active_skills: list[str] = field(default_factory=list)
    workspace: str | None = None
    profile_id: str | None = None


def _frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) != 3:
        return {}, text
    metadata = yaml.safe_load(parts[1]) or {}
    if not isinstance(metadata, dict):
        raise ValueError("command frontmatter must be a mapping")
    return metadata, parts[2].lstrip("\r\n")


def _read_command(source: CommandSource, path: Path) -> UserCommand:
    raw = path.read_text(encoding="utf-8")
    try:
        metadata, _body = _frontmatter(raw)
    except ValueError as exc:
        # One malformed command file must not take down the whole listing.
        raise LookupError(f"{path}: {exc}") from exc
    relative = path.relative_to(source.root).with_suffix("").as_posix()
    local_name = relative.replace("/", ":")
    if source.plugin:
        local_name = f"{source.name}:{local_name}"
    argument_hint = metadata.get("argument-hint") or ""
    if isinstance(argument_hint, list):
        argument_hint = " ".join(str(item) for item in argument_hint)
    return UserCommand(
        id=f"{source.name}:{relative}", name=local_name,
        description=str(metadata.get("description") or "").strip(),
        argument_hint=str(argument_hint).strip(),
        source=source.name, source_priority=source.priority, path=str(path),
        metadata={key: metadata[key] for key in (
            "arguments", "allowed-tools", "disallowed-tools", "model",
            "disable-model-invocation", "user-invocable", "mode",
        ) if key in metadata},
    )


def list_user_commands(
    workspace: Path | None = None,
    user_dir: Path | None = None,
    plugin_sources: Sequence[CommandSource] = (),
    recipes: Sequence[dict[str, Any]] = (),
) -> list[UserCommand]:
    """Return summaries for Atlas, Claude, plugin, and Recipe commands.

    Command bodies are read only while rendering a selected command. Higher
    source priority wins same-name collisions; ties use source name and path.
    """
    sources: list[CommandSource] = []
    if user_dir is not None:
        sources.append(CommandSource("atlas", Path(user_dir) / "commands", 50))
        sources.append(CommandSource("claude-user", Path(user_dir) / ".claude" / "commands", 40))
    if workspace is not None:
        root = Path(workspace)
        sources.extend((
            CommandSource("atlas-project", root / ".atlas" / "commands", 35),
            CommandSource("claude-project", root / ".claude" / "commands", 30),
            CommandSource("agents-project", root / ".agents" / "commands", 20),
        ))
    sources.extend(plugin_sources)

    candidates: list[UserCommand] = []
    for source in sources:
        if not source.root.is_dir():
            continue
        for path in sorted(source.root.rglob("*.md"), key=lambda item: item.as_posix().casefold()):
            try:
                candidates.append(_read_command(source, path))
            except LookupError as exc:
                logger.warning("skipping malformed command file: %s", exc)

    for recipe in recipes:
        recipe_id = str(recipe.get("id", ""))
        name = str(recipe.get("name", "")).strip()
        if not recipe_id or not name:
            continue
        params = recipe.get("params", [])
        hint = " ".join(f"[{item['name']}]" for item in params if isinstance(item, dict) and item.get("name"))
        candidates.append(UserCommand(
            id=f"recipe:{recipe_id}", name=f"recipe:{name}",
            description=str(recipe.get("description") or "Atlas 配方"),
            argument_hint=hint, source="recipe", source_priority=5,
            recipe_id=recipe_id,
        ))

    winners: dict[str, UserCommand] = {}
    for command in sorted(candidates, key=lambda item: (-item.source_priority, item.source, item.id)):
        winners.setdefault(command.name.casefold(), command)
    return sorted(winners.values(), key=lambda item: (item.name.casefold(), item.id))


def _list_value(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [item for item in re.split(r"[\s,]+", value.strip()) if item]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("command tool metadata must be a string or list of strings")


def _render_template(template: str, arguments: str, names: Any) -> str:
    try:
        values = shlex.split(arguments)
    except ValueError:
        values = arguments.split()
    replacements = {"ARGUMENTS": arguments}
    # Claude Code convention: $1..$n are positional; $0 kept as an alias of $1.
    replacements.update({str(index): value for index, value in enumerate(values, start=1)})
    if values:
        replacements["0"] = values[0]
    if isinstance(names, str):
        names = names.split()
    if isinstance(names, list):
        replacements.update({str(name): values[index] for index, name in enumerate(names)
                             if isinstance(name, str) and index < len(values)})
    return re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*|\d+)",
                  lambda match: replacements.get(match.group(1), match.group(0)), template)


def render_user_command(
    command: UserCommand,
    arguments: str = "",
    *,
    invocation_source: str = "user",
    recipes: Sequence[dict[str, Any]] = (),
    recipe_renderer: Callable[[dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> RenderedCommand:
    """Load a selected body and expand Claude positional placeholders."""
    if invocation_source not in {"user", "model"}:
        raise ValueError("invocation_source must be 'user' or 'model'")
    if invocation_source == "user" and command.metadata.get("user-invocable") is False:
        raise PermissionError("command does not allow user invocation")
    if invocation_source == "model" and command.metadata.get("disable-model-invocation") is True:
        raise PermissionError("command does not allow model invocation")
    if command.recipe_id:
        recipe = next((item for item in recipes if str(item.get("id")) == command.recipe_id), None)
        if recipe is None:
            raise KeyError(f"Unknown Recipe: {command.recipe_id}")
        params = recipe.get("params", [])
        values = shlex.split(arguments) if arguments else []
        supplied = {str(item["name"]): values[index] for index, item in enumerate(params)
                    if isinstance(item, dict) and item.get("name") and index < len(values)}
        rendered = recipe_renderer(recipe, supplied) if recipe_renderer else {"prompt": recipe.get("prompt", "")}
        return RenderedCommand(
            prompt=str(rendered.get("prompt", "")),
            mode=rendered.get("mode", recipe.get("mode")),
            active_skills=list(rendered.get("active_skills", recipe.get("active_skills", []))),
            workspace=rendered.get("workspace", recipe.get("workspace")),
            profile_id=rendered.get("profile_id", recipe.get("profile_id")),
        )

    if command.path is None:
        raise ValueError("command has no source file")
    metadata, body = _frontmatter(Path(command.path).read_text(encoding="utf-8"))
    allowed_tools = _list_value(metadata.get("allowed-tools"))
    denied_tools = _list_value(metadata.get("disallowed-tools")) or []
    model = metadata.get("model")
    mode = metadata.get("mode")
    return RenderedCommand(
        prompt=_render_template(body, arguments, metadata.get("arguments")),
        model=str(model) if model else None,
        tool_allow=allowed_tools,
        tool_deny=denied_tools,
        mode=str(mode) if mode in {"act", "plan"} else None,
    )
