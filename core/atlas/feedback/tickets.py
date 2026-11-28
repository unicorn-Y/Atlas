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
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STATUSES: tuple[str, ...] = ("open", "in_progress", "resolved", "closed")

#: Ticket categories mirror ZCode's feedback ticket types (``bug``, ``feature``,
#: ``performance``, ``usage``) so an exported record reads the same on both sides.
CATEGORIES: tuple[str, ...] = ("bug", "feature", "performance", "usage")

#: Status moves the UI may request. Every state can be closed; ``closed`` is
#: terminal except for an explicit reopen. Re-requesting the current status is
#: accepted (it is a no-op, not a transition).
TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"in_progress", "resolved", "closed"}),
    "in_progress": frozenset({"open", "resolved", "closed"}),
    "resolved": frozenset({"open", "in_progress", "closed"}),
    "closed": frozenset({"open"}),
}

DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
MAX_TITLE = 200
MAX_BODY = 20_000
MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_DIAGNOSTICS_CHARS = 64 * 1024
MAX_QUERY = 200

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
"""


class TicketError(Exception):
    """Base class for expected ticket-domain failures."""


class TicketNotFoundError(TicketError):
    """No ticket with the requested id exists."""

    def __init__(self, ticket_id: str) -> None:
        super().__init__(f"反馈工单不存在：{ticket_id}")
        self.ticket_id = ticket_id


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
                db.execute(
                    f"UPDATE feedback_tickets SET {assignments}, updated_at = ? WHERE id = ?",
                    [*values, _now(), ticket_id],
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
                db.execute(
                    "UPDATE feedback_tickets SET attachment_paths = ?, updated_at = ? WHERE id = ?",
                    (
                        json.dumps(paths, ensure_ascii=False, separators=(",", ":")),
                        _now(),
                        ticket_id,
                    ),
                )
                db.commit()
                row = self._fetch(db, ticket_id)
            except Exception:
                db.rollback()
                raise
        if row is None:  # pragma: no cover
            raise TicketNotFoundError(ticket_id)
        return _row_to_ticket(row)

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
