"""Local feedback tickets stored in one SQLite database per Atlas data root.

``atlas.api.feedback_router`` records a like/dislike on a single message. A
feedback ticket is a different shape: a standalone report with a title, body,
category and an explicit lifecycle. Everything stays on this machine.

Storage
-------
``DATA_ROOT/data/feedback-tickets.db`` (override with
``ATLAS_FEEDBACK_TICKETS_DB`` for isolated runs). One connection per operation,
WAL mode and a busy timeout, so the FastAPI thread pool never shares a
connection object. All SQL is parameterized; the only interpolated fragments
are fixed column names.

Attachments
-----------
A ticket stores **path references**, never file bytes. A path must resolve to
an existing regular file inside ``DATA_ROOT`` and stay under
:data:`MAX_ATTACHMENT_BYTES`; relative paths are interpreted against
``DATA_ROOT``. Symlinks are resolved before the containment check.

Diagnostics
-----------
An optional JSON object (bounded by :data:`MAX_DIAGNOSTICS_CHARS`), stored as
JSON text and returned decoded. It is caller-supplied context, not a log store.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: The nine-state workflow. The first four values are the original local model
#: and remain valid forever (old rows and old clients keep reading/writing them);
#: the five newer states mirror ZCode's richer Chinese feedback flow.
STATUSES: tuple[str, ...] = (
    "open", "in_progress", "pending_confirmation", "planned", "deferred",
    "duplicate", "rejected", "resolved", "closed",
)
LEGACY_STATUSES: tuple[str, ...] = ("open", "in_progress", "resolved", "closed")

STATUS_LABELS: dict[str, str] = {
    "open": "待处理",
    "in_progress": "处理中",
    "pending_confirmation": "待确认",
    "planned": "已排期",
    "deferred": "已搁置",
    "duplicate": "重复",
    "rejected": "不予处理",
    "resolved": "已解决",
    "closed": "已关闭",
}

#: Ticket categories mirror ZCode's feedback ticket types (``bug``, ``feature``,
#: ``performance``, ``usage``) so an exported record reads the same on both sides.
CATEGORIES: tuple[str, ...] = ("bug", "feature", "performance", "usage")

#: Status moves the UI may request. Every state can be closed; ``closed`` is
#: terminal except for an explicit reopen. Re-requesting the current status is
#: accepted (it is a no-op, not a transition).
TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({
        "in_progress", "pending_confirmation", "planned", "deferred",
        "duplicate", "rejected", "resolved", "closed",
    }),
    "in_progress": frozenset({
        "open", "pending_confirmation", "planned", "deferred",
        "duplicate", "rejected", "resolved", "closed",
    }),
    "pending_confirmation": frozenset({
        "open", "in_progress", "planned", "deferred",
        "duplicate", "rejected", "resolved", "closed",
    }),
    "planned": frozenset({
        "open", "in_progress", "pending_confirmation", "deferred", "duplicate",
        "rejected", "resolved", "closed",
    }),
    "deferred": frozenset({
        "open", "in_progress", "pending_confirmation", "planned", "duplicate",
        "rejected", "resolved", "closed",
    }),
    "duplicate": frozenset({"open", "in_progress", "rejected", "resolved", "closed"}),
    "rejected": frozenset({"open", "closed"}),
    "resolved": frozenset({"open", "in_progress", "closed"}),
    "closed": frozenset({"open"}),
}

#: Background submission phases. ``queued``/``preparing``/``creating``/
#: ``attaching`` are resumable after a restart; the rest are terminal.
JOB_PHASES: tuple[str, ...] = (
    "queued", "preparing", "creating", "attaching", "done", "failed", "cancelled",
)
TERMINAL_JOB_PHASES: frozenset[str] = frozenset({"done", "failed", "cancelled"})
RESUMABLE_JOB_PHASES: frozenset[str] = frozenset({"queued", "preparing", "creating", "attaching"})

DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
MAX_TITLE = 200
MAX_BODY = 20_000
MAX_ATTACHMENTS = 20
#: Matches the diagnostics bundle cap so a generated bundle can be attached.
MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
MAX_DIAGNOSTICS_CHARS = 64 * 1024
MAX_QUERY = 200
MAX_COMMENT_BODY = 4_000
MAX_COMMENT_AUTHOR = 80
MAX_EVENTS = 500
MAX_SUBMIT_JOBS = 100
MAX_JOB_ERROR = 500

_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS feedback_tickets (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'bug',
        status TEXT NOT NULL DEFAULT 'open',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        attachment_paths TEXT NOT NULL DEFAULT '[]',
        diagnostics TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_feedback_tickets_status_updated
        ON feedback_tickets(status, updated_at);
    CREATE INDEX IF NOT EXISTS idx_feedback_tickets_updated
        ON feedback_tickets(updated_at);
    CREATE TABLE IF NOT EXISTS feedback_ticket_comments (
        id TEXT PRIMARY KEY,
        ticket_id TEXT NOT NULL,
        author TEXT NOT NULL DEFAULT 'user',
        body TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_feedback_ticket_comments_ticket
        ON feedback_ticket_comments(ticket_id, created_at);
    CREATE TABLE IF NOT EXISTS feedback_ticket_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        at TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        from_status TEXT NOT NULL DEFAULT '',
        to_status TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_feedback_ticket_events_ticket
        ON feedback_ticket_events(ticket_id, id);
    CREATE TABLE IF NOT EXISTS feedback_submit_jobs (
        id TEXT PRIMARY KEY,
        ticket_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'bug',
        attachment_paths TEXT NOT NULL DEFAULT '[]',
        diagnostics TEXT,
        phase TEXT NOT NULL DEFAULT 'queued',
        progress INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_feedback_submit_jobs_phase_updated
        ON feedback_submit_jobs(phase, updated_at);
"""


class TicketError(Exception):
    """Base class for expected ticket-domain failures."""


class TicketNotFoundError(TicketError):
    """No ticket with the requested id exists."""

    def __init__(self, ticket_id: str) -> None:
        super().__init__(f"反馈工单不存在：{ticket_id}")
        self.ticket_id = ticket_id


class JobNotFoundError(TicketError):
    """No background submission job with the requested id exists."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"反馈提交任务不存在：{job_id}")
        self.job_id = job_id


class InvalidTicketFieldError(TicketError):
    """A create/update field fails validation (empty title, unknown category...)."""


class InvalidTicketTransitionError(TicketError):
    """The requested status move is not in :data:`TRANSITIONS`."""

    def __init__(self, current: str, target: str) -> None:
        allowed = sorted(TRANSITIONS.get(current, frozenset()))
        super().__init__(
            f"工单状态不能从 {current} 变为 {target}（允许：{', '.join(allowed) or '无'}）"
        )
        self.current = current
        self.target = target
        self.allowed = allowed


class InvalidAttachmentError(TicketError):
    """An attachment path is missing, outside DATA_ROOT, too large, or duplicated."""


def default_database_path() -> Path:
    """``DATA_ROOT/data/feedback-tickets.db``, or the ``ATLAS_FEEDBACK_TICKETS_DB`` override.

    ``atlas.config`` is imported inside the function on purpose: tests (and
    portable installs) swap ``config.DATA_ROOT`` after import, and a bound
    module-level constant would keep pointing at the old root.
    """
    override = os.environ.get("ATLAS_FEEDBACK_TICKETS_DB", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    from atlas import config

    return Path(config.DATA_ROOT).resolve() / "data" / "feedback-tickets.db"


def _data_root() -> Path:
    from atlas import config

    return Path(config.DATA_ROOT).resolve()


_RUNNING_JOBS: set[str] = set()
_RUNNING_JOBS_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clean_text(value: Any, field: str, *, max_length: int, allow_empty: bool) -> str:
    if not isinstance(value, str):
        raise InvalidTicketFieldError(f"{field} 必须是字符串")
    text = value.strip()
    if not text and not allow_empty:
        raise InvalidTicketFieldError(f"{field} 不能为空")
    if len(text) > max_length:
        raise InvalidTicketFieldError(f"{field} 最多 {max_length} 个字符")
    return text


def _clean_category(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in CATEGORIES:
        raise InvalidTicketFieldError(f"未知的反馈分类：{value!r}（允许：{', '.join(CATEGORIES)}）")
    return value.strip()


def _clean_status(value: Any) -> str:
    if not isinstance(value, str) or value.strip() not in STATUSES:
        raise InvalidTicketFieldError(f"未知的工单状态：{value!r}（允许：{', '.join(STATUSES)}）")
    return value.strip()


def _encode_diagnostics(value: Any) -> str | None:
    """Serialize diagnostics once, bounded and JSON-safe; ``None`` clears them."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvalidTicketFieldError("diagnostics 必须是 JSON 对象")
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise InvalidTicketFieldError("diagnostics 必须是可序列化为 JSON 的对象") from exc
    if len(encoded) > MAX_DIAGNOSTICS_CHARS:
        raise InvalidTicketFieldError(f"diagnostics 最多 {MAX_DIAGNOSTICS_CHARS} 个字符")
    return encoded


def _decode_paths(raw: Any) -> list[str]:
    if not isinstance(raw, str) or not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _decode_diagnostics(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _row_to_ticket(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "body": row["body"],
        "category": row["category"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "attachment_paths": _decode_paths(row["attachment_paths"]),
        "diagnostics": _decode_diagnostics(row["diagnostics"]),
    }


def _row_to_comment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ticket_id": row["ticket_id"],
        "author": row["author"],
        "body": row["body"],
        "created_at": row["created_at"],
    }


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "ticket_id": row["ticket_id"],
        "kind": row["kind"],
        "at": row["at"],
        "detail": row["detail"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
    }


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ticket_id": row["ticket_id"] or None,
        "title": row["title"],
        "body": row["body"],
        "category": row["category"],
        "attachment_paths": _decode_paths(row["attachment_paths"]),
        "diagnostics": _decode_diagnostics(row["diagnostics"]),
        "phase": row["phase"],
        "progress": int(row["progress"]),
        "error": row["error"],
        "attempts": int(row["attempts"]),
        "cancel_requested": bool(row["cancel_requested"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _insert_ticket_row(
    db: sqlite3.Connection,
    *,
    ticket_id: str,
    title: str,
    body: str,
    category: str,
    diagnostics: str | None,
    now: str,
) -> None:
    """Insert the ticket and its creation event inside the caller's transaction."""
    db.execute(
        """INSERT INTO feedback_tickets
            (id, title, body, category, status, created_at, updated_at,
             attachment_paths, diagnostics)
           VALUES (?, ?, ?, ?, 'open', ?, ?, '[]', ?)""",
        (ticket_id, title, body, category, now, now, diagnostics),
    )
    _append_event(db, ticket_id, "created", at=now, detail=title, to_status="open")


def _append_event(
    db: sqlite3.Connection,
    ticket_id: str,
    kind: str,
    *,
    at: str | None = None,
    detail: str = "",
    from_status: str = "",
    to_status: str = "",
) -> None:
    """Record one timeline event inside the caller's transaction."""
    db.execute(
        """INSERT INTO feedback_ticket_events
            (ticket_id, kind, at, detail, from_status, to_status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (ticket_id, kind, at or _now(), detail[:1_000], from_status, to_status),
    )


def resume_existing_submit_jobs(limit: int = 10) -> list[dict[str, Any]]:
    """Best-effort startup resume that never creates a database just to check.

    Called from the application lifespan: if no feedback database exists yet,
    nothing happens and no file is created. A corrupt/unreadable database is an
    ignored best-effort failure (the next explicit resume request can retry).
    """
    try:
        path = default_database_path()
        if not path.is_file():
            return []
        return TicketStore(path).resume_submit_jobs(limit=limit)
    except (TicketError, OSError, sqlite3.Error, ValueError, TypeError):
        return []


class TicketStore:
    """CRUD over ``feedback_tickets``; one instance is cheap and stateless."""

    def __init__(self, database: Path | str | None = None) -> None:
        self.database = (
            Path(database).expanduser().resolve()
            if database is not None
            else default_database_path()
        )

    # -- plumbing ---------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=10000")
        db.executescript(_SCHEMA_SQL)
        db.commit()
        return db

    def _fetch(self, db: sqlite3.Connection, ticket_id: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM feedback_tickets WHERE id = ?", (ticket_id,)).fetchone()

    # -- operations -------------------------------------------------------

    def create_ticket(
        self,
        *,
        title: str,
        body: str = "",
        category: str = "bug",
        diagnostics: Any = None,
    ) -> dict[str, Any]:
        clean_title = _clean_text(title, "title", max_length=MAX_TITLE, allow_empty=False)
        clean_body = _clean_text(body, "body", max_length=MAX_BODY, allow_empty=True)
        clean_category = _clean_category(category)
        encoded = _encode_diagnostics(diagnostics)
        ticket_id = f"ft_{uuid.uuid4().hex}"
        now = _now()
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO feedback_tickets
                    (id, title, body, category, status, created_at, updated_at,
                     attachment_paths, diagnostics)
                   VALUES (?, ?, ?, ?, 'open', ?, ?, '[]', ?)""",
                (ticket_id, clean_title, clean_body, clean_category, now, now, encoded),
            )
            _append_event(
                db, ticket_id, "created", at=now, detail=clean_title, to_status="open",
            )
            row = self._fetch(db, ticket_id)
        if row is None:  # pragma: no cover - INSERT then SELECT cannot lose the row here
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

    def get_ticket(self, ticket_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = self._fetch(db, ticket_id)
        if row is None:
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

    def list_tickets(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses = ["1 = 1"]
        parameters: list[Any] = []
        if status is not None:
            parameters.append(_clean_status(status))
            clauses.append("status = ?")
        if category is not None:
            parameters.append(_clean_category(category))
            clauses.append("category = ?")
        needle = (query or "").strip()
        if needle:
            if len(needle) > MAX_QUERY:
                raise InvalidTicketFieldError(f"搜索词最多 {MAX_QUERY} 个字符")
            parameters.extend([f"%{needle}%", f"%{needle}%"])
            clauses.append("(title LIKE ? OR body LIKE ?)")
        bounded_limit = min(MAX_LIST_LIMIT, max(1, int(limit)))
        bounded_offset = max(0, int(offset))
        where = " AND ".join(clauses)
        with closing(self._connect()) as db:
            total = db.execute(
                f"SELECT COUNT(*) FROM feedback_tickets WHERE {where}", parameters
            ).fetchone()[0]
            rows = db.execute(
                f"""SELECT * FROM feedback_tickets WHERE {where}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT ? OFFSET ?""",
                [*parameters, bounded_limit, bounded_offset],
            ).fetchall()
        return {
            "items": [_row_to_ticket(row) for row in rows],
            "count": int(total),
            "limit": bounded_limit,
            "offset": bounded_offset,
        }

    def update_ticket(self, ticket_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial update. Only keys present in ``changes`` are touched."""
        unknown = set(changes) - {"title", "body", "category", "status", "diagnostics"}
        if unknown:
            raise InvalidTicketFieldError(f"不支持更新的字段：{', '.join(sorted(unknown))}")
        if not changes:
            raise InvalidTicketFieldError("至少提供一个要更新的字段")
        normalized: dict[str, Any] = {}
        if "title" in changes:
            normalized["title"] = _clean_text(
                changes["title"], "title", max_length=MAX_TITLE, allow_empty=False
            )
        if "body" in changes:
            normalized["body"] = _clean_text(
                changes["body"], "body", max_length=MAX_BODY, allow_empty=True
            )
        if "category" in changes:
            normalized["category"] = _clean_category(changes["category"])
        if "status" in changes:
            normalized["status"] = _clean_status(changes["status"])
        if "diagnostics" in changes:
            normalized["diagnostics"] = _encode_diagnostics(changes["diagnostics"])

        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, ticket_id)
                if row is None:
                    raise TicketNotFoundError(ticket_id)
                current = _row_to_ticket(row)
                target_status = normalized.get("status", current["status"])
                if target_status != current["status"] and (
                    target_status not in TRANSITIONS.get(current["status"], frozenset())
                ):
                    raise InvalidTicketTransitionError(current["status"], target_status)
                assignments = ", ".join(f"{column} = ?" for column in normalized)
                values = list(normalized.values())
                changed_at = _now()
                db.execute(
                    f"UPDATE feedback_tickets SET {assignments}, updated_at = ? WHERE id = ?",
                    [*values, changed_at, ticket_id],
                )
                if target_status != current["status"]:
                    _append_event(
                        db, ticket_id, "status", at=changed_at,
                        from_status=current["status"], to_status=target_status,
                    )
                if "diagnostics" in normalized and normalized["diagnostics"] != (
                    _encode_diagnostics(current["diagnostics"])
                ):
                    _append_event(
                        db, ticket_id, "diagnostics", at=changed_at,
                        detail="cleared" if normalized["diagnostics"] is None else "updated",
                    )
                db.commit()
                row = self._fetch(db, ticket_id)
            except Exception:
                db.rollback()
                raise
        if row is None:  # pragma: no cover - the UPDATE just matched this id
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

    def delete_ticket(self, ticket_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, ticket_id)
                if row is None:
                    raise TicketNotFoundError(ticket_id)
                ticket = _row_to_ticket(row)
                db.execute("DELETE FROM feedback_tickets WHERE id = ?", (ticket_id,))
                db.execute(
                    "DELETE FROM feedback_ticket_comments WHERE ticket_id = ?", (ticket_id,)
                )
                db.execute(
                    "DELETE FROM feedback_ticket_events WHERE ticket_id = ?", (ticket_id,)
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return ticket

    def add_attachment(self, ticket_id: str, path: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, ticket_id)
                if row is None:
                    raise TicketNotFoundError(ticket_id)
                # Validate only after the ticket exists, so a missing ticket is a
                # 404 even when the supplied path is also invalid.
                resolved = self._validate_attachment_path(path)
                stored_path = str(resolved)
                current = _row_to_ticket(row)
                paths = current["attachment_paths"]
                if stored_path in paths:
                    raise InvalidAttachmentError("该附件路径已记录在此工单上")
                if len(paths) >= MAX_ATTACHMENTS:
                    raise InvalidAttachmentError(f"每张工单最多记录 {MAX_ATTACHMENTS} 个附件")
                paths.append(stored_path)
                changed_at = _now()
                db.execute(
                    "UPDATE feedback_tickets SET attachment_paths = ?, updated_at = ? WHERE id = ?",
                    (
                        json.dumps(paths, ensure_ascii=False, separators=(",", ":")),
                        changed_at,
                        ticket_id,
                    ),
                )
                _append_event(
                    db, ticket_id, "attachment", at=changed_at, detail=stored_path,
                )
                db.commit()
                row = self._fetch(db, ticket_id)
            except Exception:
                db.rollback()
                raise
        if row is None:  # pragma: no cover
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

    def remove_attachment(self, ticket_id: str, path: str) -> dict[str, Any]:
        """Remove one recorded path reference from a ticket.

        The filter is the stored path; a relative path is also accepted when it
        resolves to the same file inside DATA_ROOT. The file itself is never
        deleted (it may be shared with another ticket or the live log directory).
        """
        raw = path.strip() if isinstance(path, str) else ""
        if not raw:
            raise InvalidAttachmentError("附件路径不能为空")
        resolved = None
        try:
            resolved = str(self._validate_attachment_path(raw))
        except InvalidAttachmentError:
            # The file may have been removed; removing its stale reference is
            # still valid as long as the stored path matches verbatim.
            resolved = None
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, ticket_id)
                if row is None:
                    raise TicketNotFoundError(ticket_id)
                current = _row_to_ticket(row)
                paths = list(current["attachment_paths"])
                target = raw if raw in paths else resolved if resolved in paths else None
                if target is None:
                    raise InvalidAttachmentError("该附件不在工单的附件列表中")
                paths.remove(target)
                changed_at = _now()
                db.execute(
                    "UPDATE feedback_tickets SET attachment_paths = ?, updated_at = ? WHERE id = ?",
                    (
                        json.dumps(paths, ensure_ascii=False, separators=(",", ":")),
                        changed_at,
                        ticket_id,
                    ),
                )
                _append_event(
                    db, ticket_id, "attachment_removed", at=changed_at, detail=target,
                )
                db.commit()
                row = self._fetch(db, ticket_id)
            except Exception:
                db.rollback()
                raise
        if row is None:  # pragma: no cover
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

    # -- background submit jobs -------------------------------------------

    def create_submit_job(
        self,
        *,
        title: str,
        body: str = "",
        category: str = "bug",
        attachment_paths: list[str] | None = None,
        diagnostics: Any = None,
    ) -> dict[str, Any]:
        """Queue a durable submit job; attachment paths are validated now.

        The job owns the same validation as a direct create, so an invalid path
        fails the request instead of failing later in the background.
        """
        clean_title = _clean_text(title, "title", max_length=MAX_TITLE, allow_empty=False)
        clean_body = _clean_text(body, "body", max_length=MAX_BODY, allow_empty=True)
        clean_category = _clean_category(category)
        encoded = _encode_diagnostics(diagnostics)
        normalized: list[str] = []
        raw_paths = attachment_paths or []
        if not isinstance(raw_paths, (list, tuple)):
            raise InvalidTicketFieldError("attachments 必须是路径列表")
        for item in raw_paths:
            if not isinstance(item, str):
                raise InvalidTicketFieldError("附件路径必须是字符串")
            stored = str(self._validate_attachment_path(item))
            if stored not in normalized:
                normalized.append(stored)
        if len(normalized) > MAX_ATTACHMENTS:
            raise InvalidAttachmentError(f"每张工单最多记录 {MAX_ATTACHMENTS} 个附件")
        job_id = f"fj_{uuid.uuid4().hex}"
        now = _now()
        with closing(self._connect()) as db, db:
            db.execute(
                """INSERT INTO feedback_submit_jobs
                    (id, ticket_id, title, body, category, attachment_paths,
                     diagnostics, phase, progress, error, attempts,
                     cancel_requested, created_at, updated_at)
                   VALUES (?, '', ?, ?, ?, ?, ?, 'queued', 0, '', 0, 0, ?, ?)""",
                (
                    job_id, clean_title, clean_body, clean_category,
                    json.dumps(normalized, ensure_ascii=False, separators=(",", ":")),
                    encoded, now, now,
                ),
            )
            row = db.execute(
                "SELECT * FROM feedback_submit_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        if row is None:  # pragma: no cover
            raise JobNotFoundError(job_id)
        return _row_to_job(row)

    def _fetch_job(self, db: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM feedback_submit_jobs WHERE id = ?", (job_id,)
        ).fetchone()

    def get_submit_job(self, job_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = self._fetch_job(db, job_id)
        if row is None:
            raise JobNotFoundError(job_id)
        return _row_to_job(row)

    def list_submit_jobs(
        self,
        *,
        phase: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        bounded = min(MAX_SUBMIT_JOBS, max(1, int(limit)))
        clauses = ["1 = 1"]
        parameters: list[Any] = []
        if phase is not None:
            if phase not in JOB_PHASES:
                raise InvalidTicketFieldError(f"未知的任务状态：{phase!r}")
            parameters.append(phase)
            clauses.append("phase = ?")
        where = " AND ".join(clauses)
        with closing(self._connect()) as db:
            total = db.execute(
                f"SELECT COUNT(*) FROM feedback_submit_jobs WHERE {where}", parameters
            ).fetchone()[0]
            rows = db.execute(
                f"""SELECT * FROM feedback_submit_jobs WHERE {where}
                    ORDER BY updated_at DESC, created_at DESC
                    LIMIT ?""",
                [*parameters, bounded],
            ).fetchall()
        return {
            "items": [_row_to_job(row) for row in rows],
            "count": int(total),
            "limit": bounded,
        }

    def cancel_submit_job(self, job_id: str) -> dict[str, Any]:
        """Request cancellation. A queued job is cancelled immediately.

        A job that already started preparing stops before the ticket row is
        written (the runner checks the flag before creation); once the local
        ticket exists cancellation is best-effort and the ticket is kept.
        """
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_job(db, job_id)
                if row is None:
                    raise JobNotFoundError(job_id)
                phase = str(row["phase"])
                now = _now()
                if phase in TERMINAL_JOB_PHASES:
                    db.commit()
                    return _row_to_job(row)
                if phase == "queued":
                    db.execute(
                        """UPDATE feedback_submit_jobs
                           SET cancel_requested = 1, phase = 'cancelled', updated_at = ?
                           WHERE id = ?""",
                        (now, job_id),
                    )
                else:
                    db.execute(
                        """UPDATE feedback_submit_jobs
                           SET cancel_requested = 1, updated_at = ?
                           WHERE id = ?""",
                        (now, job_id),
                    )
                db.commit()
                row = self._fetch_job(db, job_id)
            except Exception:
                db.rollback()
                raise
        if row is None:  # pragma: no cover
            raise JobNotFoundError(job_id)
        return _row_to_job(row)

    def _fail_submit_job(self, job_id: str, error: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """UPDATE feedback_submit_jobs
                   SET phase = 'failed', error = ?, updated_at = ? WHERE id = ?""",
                (error[:MAX_JOB_ERROR], _now(), job_id),
            )

    def _run_submit_job(self, job_id: str) -> dict[str, Any]:
        """Execute one job with crash-safe, per-step commits.

        Each step commits before the next starts: ticket insertion and the
        job's ``ticket_id`` are written in the same transaction, so a crash can
        never leave a job that duplicates a ticket on resume. Attachment rows
        are idempotent (a path already on the ticket is skipped).
        """
        job = self.get_submit_job(job_id)
        if job["phase"] in TERMINAL_JOB_PHASES:
            return job
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_job(db, job_id)
                if row is None:
                    raise JobNotFoundError(job_id)
                if str(row["phase"]) in TERMINAL_JOB_PHASES:
                    db.commit()
                    return _row_to_job(row)
                now = _now()
                if bool(row["cancel_requested"]):
                    db.execute(
                        """UPDATE feedback_submit_jobs
                           SET phase = 'cancelled', updated_at = ? WHERE id = ?""",
                        (now, job_id),
                    )
                    db.commit()
                    return _row_to_job(row)
                db.execute(
                    """UPDATE feedback_submit_jobs
                       SET phase = 'preparing', progress = 10, error = '',
                           attempts = attempts + 1, updated_at = ?
                       WHERE id = ?""",
                    (now, job_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

        job = self.get_submit_job(job_id)
        try:
            # Re-check cancellation right before the irreversible create.
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._fetch_job(db, job_id)
                    if row is None:
                        raise JobNotFoundError(job_id)
                    if bool(row["cancel_requested"]):
                        db.execute(
                            """UPDATE feedback_submit_jobs
                               SET phase = 'cancelled', updated_at = ? WHERE id = ?""",
                            (_now(), job_id),
                        )
                        db.commit()
                        return self.get_submit_job(job_id)
                    job_paths = _decode_paths(row["attachment_paths"])
                    ticket_id = str(row["ticket_id"] or "")
                    now = _now()
                    if not ticket_id:
                        ticket_id = f"ft_{uuid.uuid4().hex}"
                        _insert_ticket_row(
                            db,
                            ticket_id=ticket_id,
                            title=str(row["title"]),
                            body=str(row["body"]),
                            category=str(row["category"]),
                            diagnostics=row["diagnostics"],
                            now=now,
                        )
                    db.execute(
                        """UPDATE feedback_submit_jobs
                           SET ticket_id = ?, phase = 'attaching', progress = 30,
                               updated_at = ?
                           WHERE id = ?""",
                        (ticket_id, now, job_id),
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    raise

            total = max(1, len(job_paths))
            for index, raw_path in enumerate(job_paths):
                with closing(self._connect()) as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        ticket_row = self._fetch(db, ticket_id)
                        if ticket_row is None:
                            raise TicketNotFoundError(ticket_id)
                        current = _row_to_ticket(ticket_row)
                        paths = list(current["attachment_paths"])
                        stored = str(self._validate_attachment_path(raw_path))
                        if stored not in paths:
                            paths.append(stored)
                            changed_at = _now()
                            db.execute(
                                """UPDATE feedback_tickets
                                   SET attachment_paths = ?, updated_at = ? WHERE id = ?""",
                                (
                                    json.dumps(paths, ensure_ascii=False, separators=(",", ":")),
                                    changed_at,
                                    ticket_id,
                                ),
                            )
                            _append_event(
                                db, ticket_id, "attachment", at=changed_at, detail=stored,
                            )
                        progress = min(90, 30 + round(60 * (index + 1) / total))
                        db.execute(
                            """UPDATE feedback_submit_jobs
                               SET phase = 'attaching', progress = ?, updated_at = ?
                               WHERE id = ?""",
                            (progress, _now(), job_id),
                        )
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise

            with closing(self._connect()) as db, db:
                db.execute(
                    """UPDATE feedback_submit_jobs
                       SET phase = 'done', progress = 100, error = '', updated_at = ?
                       WHERE id = ?""",
                    (_now(), job_id),
                )
        except Exception as exc:  # noqa: BLE001 - the job records its own failure
            self._fail_submit_job(job_id, str(exc) or type(exc).__name__)
        return self.get_submit_job(job_id)

    def process_submit_job(self, job_id: str) -> dict[str, Any]:
        """Run a job exactly once per process at a time (single-flight)."""
        with _RUNNING_JOBS_LOCK:
            if job_id in _RUNNING_JOBS:
                return self.get_submit_job(job_id)
            _RUNNING_JOBS.add(job_id)
        try:
            return self._run_submit_job(job_id)
        finally:
            with _RUNNING_JOBS_LOCK:
                _RUNNING_JOBS.discard(job_id)

    def resume_submit_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        """Continue jobs interrupted by a crash/restart (bounded, oldest first)."""
        bounded = min(MAX_SUBMIT_JOBS, max(1, int(limit)))
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT * FROM feedback_submit_jobs
                   WHERE phase IN ('queued', 'preparing', 'creating', 'attaching')
                   ORDER BY created_at ASC LIMIT ?""",
                (bounded,),
            ).fetchall()
        resumed: list[dict[str, Any]] = []
        for row in rows:
            try:
                resumed.append(self.process_submit_job(str(row["id"])))
            except (TicketError, OSError, ValueError, TypeError):
                # One broken job must not stop the others.
                continue
        return resumed

    def add_comment(
        self, ticket_id: str, body: str, *, author: str = "user",
    ) -> dict[str, Any]:
        """Append one local comment and mirror it into the ticket timeline."""
        clean_body = _clean_text(
            body, "comment", max_length=MAX_COMMENT_BODY, allow_empty=False,
        )
        clean_author = _clean_text(
            author or "user", "author", max_length=MAX_COMMENT_AUTHOR, allow_empty=False,
        )
        comment_id = f"fc_{uuid.uuid4().hex}"
        now = _now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, ticket_id)
                if row is None:
                    raise TicketNotFoundError(ticket_id)
                db.execute(
                    """INSERT INTO feedback_ticket_comments
                        (id, ticket_id, author, body, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (comment_id, ticket_id, clean_author, clean_body, now),
                )
                _append_event(
                    db, ticket_id, "comment", at=now,
                    detail=f"{clean_author}: {clean_body}",
                )
                db.execute(
                    "UPDATE feedback_tickets SET updated_at = ? WHERE id = ?",
                    (now, ticket_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {
            "id": comment_id,
            "ticket_id": ticket_id,
            "author": clean_author,
            "body": clean_body,
            "created_at": now,
        }

    def list_comments(self, ticket_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            if self._fetch(db, ticket_id) is None:
                raise TicketNotFoundError(ticket_id)
            rows = db.execute(
                """SELECT * FROM feedback_ticket_comments
                   WHERE ticket_id = ? ORDER BY created_at ASC, id ASC""",
                (ticket_id,),
            ).fetchall()
        items = [_row_to_comment(row) for row in rows]
        return {"items": items, "count": len(items)}

    def list_events(self, ticket_id: str, *, limit: int = MAX_EVENTS) -> dict[str, Any]:
        with closing(self._connect()) as db:
            if self._fetch(db, ticket_id) is None:
                raise TicketNotFoundError(ticket_id)
            rows = db.execute(
                """SELECT * FROM feedback_ticket_events
                   WHERE ticket_id = ? ORDER BY id ASC LIMIT ?""",
                (ticket_id, min(MAX_EVENTS, max(1, int(limit)))),
            ).fetchall()
        items = [_row_to_event(row) for row in rows]
        return {"items": items, "count": len(items)}

    def _validate_attachment_path(self, path: str) -> Path:
        raw = path.strip() if isinstance(path, str) else ""
        if not raw:
            raise InvalidAttachmentError("附件路径不能为空")
        root = _data_root()
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            candidate = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise InvalidAttachmentError(f"附件路径不存在或不可读：{raw}") from exc
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise InvalidAttachmentError("附件必须位于 Atlas 数据目录（DATA_ROOT）内") from exc
        if not candidate.is_file():
            raise InvalidAttachmentError("附件路径必须指向一个文件")
        size = candidate.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            limit_mb = MAX_ATTACHMENT_BYTES / (1024 * 1024)
            raise InvalidAttachmentError(f"附件超过大小上限（{limit_mb:g} MB）")
        return candidate
