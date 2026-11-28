"""SQLite metadata index for Atlas tasks (one row per conversation).

This is a *derived* store, not an authority: the conversation/session stores
own titles, transcripts and lifecycle. The index keeps the handful of fields a
task list needs (title, workspace scope, flags, counts, a search excerpt) so
listing and search do not have to walk transcripts. It may be deleted and
rebuilt at any time.

Isolation model:

* ``workspace_key`` is ``sha256`` of the normalized workspace path/URI, so a
  workspace scope cannot leak into another one.
* ``workspace_identity`` is the readable normalized path/URI (a local path or
  an ``ssh://user@host:port/path`` URI). A URI password is dropped, so the
  stored identity never contains a credential.
* ``searchable_text`` only ever holds a truncated title + preview; message
  bodies never reach this database.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import posixpath
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("atlas.task_index")

DEFAULT_DB_FILENAME = "task-index.db"
ENV_DB_PATH = "ATLAS_TASK_INDEX_DB"
#: ``AppServices`` field the server lifespan populates. The router and the
#: conversation sync resolve this field first; neither ever constructs a repo.
FIELD_NAME = "task_index"
#: Alternate injection seam: a registration on ``AppServices.service_registry``.
SERVICE_NAME = "task_index_repo"

TITLE_LIMIT = 300
PREVIEW_LIMIT = 500
SEARCHABLE_LIMIT = 800
IDENTITY_LIMIT = 512
MAX_TASK_ID = 200
MAX_PAGE = 500

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_index (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    workspace_key TEXT NOT NULL DEFAULT '',
    workspace_identity TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    unread INTEGER NOT NULL DEFAULT 0 CHECK (unread IN (0, 1)),
    searchable_text TEXT NOT NULL DEFAULT '',
    preview TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_task_index_workspace_updated
    ON task_index(workspace_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_index_pinned_archived
    ON task_index(pinned, archived);
"""

_FTS_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS task_index_fts USING fts5(
    task_id UNINDEXED,
    title,
    searchable_text,
    tokenize = 'unicode61'
);
"""

_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_NETWORK_PATH = re.compile(r"^\\\\[^\\]+\\")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class InvalidTaskCursor(ValueError):  # noqa: N818 - public name already documented
    """A pagination cursor that this store did not issue (or was corrupted)."""


# ---------------------------------------------------------------------------
# workspace normalization
# ---------------------------------------------------------------------------


def _netloc_parts(netloc: str) -> tuple[str, str]:
    """``(user, host[:port])`` with any password removed and host case-folded."""
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        user = userinfo.split(":", 1)[0]
    else:
        user, host = "", netloc
    return user, host.casefold()


def _normalize_ssh(raw: str) -> str:
    parts = urlsplit(raw)
    scheme = (parts.scheme or "ssh").casefold()
    user, host = _netloc_parts(parts.netloc)
    netloc = f"{user}@{host}" if user else host
    path = parts.path or ""
    if path:
        path = posixpath.normpath(path)
        if path == ".":
            path = ""
    # The query string can carry environment/profile selectors: keep it, since
    # dropping it would merge two distinct remote workspaces into one scope.
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def _normalize_local(raw: str) -> str:
    path = os.path.expanduser(raw)
    windows_style = os.name == "nt" or bool(_DRIVE_PATH.match(path)) or bool(
        _NETWORK_PATH.match(path)
    )
    if windows_style:
        path = os.path.abspath(path)
        try:
            path = os.path.realpath(path)
        except OSError:
            pass
        if path.startswith("\\\\?\\"):
            path = path[4:]
        path = path.replace("\\", "/")
        path = posixpath.normpath(path)
        return path.casefold()
    path = os.path.realpath(os.path.abspath(path))
    return posixpath.normpath(path)


def _normalize_workspace(workspace: str | Path | None) -> tuple[str, str]:
    """Return ``(key_input, readable_identity)`` for one workspace value.

    An empty/missing workspace yields ``("", "")``: a task without a workspace
    is deliberately not grouped into any real workspace scope.
    """
    raw = str(workspace or "").strip()
    if not raw:
        return "", ""
    if raw.casefold().startswith("ssh://"):
        normalized = _normalize_ssh(raw)
        return normalized, normalized[:IDENTITY_LIMIT]
    normalized = _normalize_local(raw)
    return normalized, normalized[:IDENTITY_LIMIT]


def workspace_key_for(workspace: str | Path | None) -> str:
    """Stable scope key: ``sha256`` of the normalized path/URI ('' if absent)."""
    key_input, _identity = _normalize_workspace(workspace)
    if not key_input:
        return ""
    return hashlib.sha256(key_input.encode("utf-8")).hexdigest()


def workspace_identity_for(workspace: str | Path | None) -> str:
    """Readable normalized workspace identifier, credentials removed."""
    return _normalize_workspace(workspace)[1]


# ---------------------------------------------------------------------------
# small value helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _timestamp(value: Any) -> str | None:
    """Normalize a timestamp to timezone-aware ISO-8601 (UTC, microseconds)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        try:
            moment = datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _task_id(value: Any) -> str:
    identifier = str(value or "").strip()
    if not identifier:
        raise ValueError("task_id is required")
    if len(identifier) > MAX_TASK_ID:
        raise ValueError("task_id is too long")
    if any(ord(char) < 32 for char in identifier):
        raise ValueError("task_id contains control characters")
    return identifier


def _strip_controls(text: str, *, keep_newlines: bool = False) -> str:
    kept = []
    for char in text:
        if char in "\n\t" and keep_newlines:
            kept.append(char)
        elif ord(char) >= 32 and char != "\x7f":
            kept.append(char)
    return "".join(kept)


def _clean_title(value: Any) -> str:
    text = _strip_controls(str(value or ""))
    return " ".join(text.split())[:TITLE_LIMIT]


def _clean_preview(value: Any) -> str:
    text = _strip_controls(str(value or ""), keep_newlines=True)
    return text.strip()[:PREVIEW_LIMIT]


def _clean_identity(value: Any) -> str:
    return _strip_controls(str(value or "")).strip()[:IDENTITY_LIMIT]


def _searchable_text(title: str, preview: str) -> str:
    return "\n".join(part for part in (title, preview) if part)[:SEARCHABLE_LIMIT]


def _message_count(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _encode_cursor(pinned: int, updated_at: str, task_id: str) -> str:
    payload = json.dumps([int(pinned), updated_at, task_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[int, str, str]:
    try:
        padded = str(cursor) + "=" * (-len(str(cursor)) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, list) or len(payload) != 3:
            raise ValueError("cursor payload has the wrong shape")
        pinned, updated_at, task_id = payload
        pinned_int = 1 if int(pinned) else 0
        updated_text = str(updated_at)
        identifier = str(task_id)
        if not updated_text or not identifier or len(identifier) > MAX_TASK_ID:
            raise ValueError("cursor payload is incomplete")
        return pinned_int, updated_text, identifier
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidTaskCursor("invalid task index cursor") from exc


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_id": str(row["task_id"]),
        "title": str(row["title"] or ""),
        "workspace_key": str(row["workspace_key"] or ""),
        "workspace_identity": str(row["workspace_identity"] or ""),
        "updated_at": str(row["updated_at"] or ""),
        "created_at": str(row["created_at"] or ""),
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
        "unread": bool(row["unread"]),
        "searchable_text": str(row["searchable_text"] or ""),
        "preview": str(row["preview"] or ""),
        "message_count": int(row["message_count"] or 0),
    }


# ---------------------------------------------------------------------------
# default path / composition-root builder
# ---------------------------------------------------------------------------


def _config_lookup(config: Any, key: str) -> Any:
    if config is None:
        return None
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(key)
        except (KeyError, TypeError, ValueError):
            return None
    return None


def default_database_path(config: Any = None) -> Path:
    """``ATLAS_TASK_INDEX_DB``, else ``<data>/data/task-index.db``."""
    override = (os.environ.get(ENV_DB_PATH) or "").strip()
    if override:
        return Path(override).expanduser()
    configured = _config_lookup(config, "task_index.db_path")
    if isinstance(configured, (str, Path)) and str(configured).strip():
        return Path(configured).expanduser()
    from atlas.config import DATA_ROOT

    return DATA_ROOT / "data" / DEFAULT_DB_FILENAME


def build_task_index_repo(config: Any = None, *, enable_fts: bool = True) -> TaskIndexRepo:
    """Composition-root factory; the router never calls this itself."""
    return TaskIndexRepo(default_database_path(config), enable_fts=enable_fts)


# ---------------------------------------------------------------------------
# repository
# ---------------------------------------------------------------------------


class TaskIndexRepo:
    """Task metadata index over one SQLite database file.

    Every public method opens its own short-lived connection, so instances are
    safe to call from ``asyncio.to_thread`` workers and from request handlers
    without sharing a connection across threads.
    """

    def __init__(self, database: str | Path, *, enable_fts: bool = True) -> None:
        self.database = Path(database).expanduser().resolve()
        self._enable_fts = bool(enable_fts)
        self._initialized = False
        self._fts = False
        self._init_lock = threading.Lock()

    # -- connection/schema ------------------------------------------------

    @property
    def fts_enabled(self) -> bool:
        """True when this database actually has an FTS5 table."""
        with self._connect():
            pass
        return self._fts

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            db.execute("PRAGMA busy_timeout=15000")
            for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL"):
                try:
                    db.execute(pragma)
                except sqlite3.OperationalError as exc:
                    # WAL is an optimization, not a correctness requirement: a
                    # filesystem that refuses it must not take the index down.
                    logger.warning("task index pragma failed (%s): %s", pragma, exc)
            db.executescript(_SCHEMA_SQL)
            self._fts = self._enable_fts and self._create_fts(db)
            db.commit()
            self._initialized = True

    def _create_fts(self, db: sqlite3.Connection) -> bool:
        try:
            db.executescript(_FTS_SCHEMA_SQL)
            return True
        except sqlite3.OperationalError as exc:
            # SQLite built without FTS5 raises "no such module: fts5". Search
            # then degrades to LIKE; the repository never fails to open.
            logger.warning("SQLite FTS5 unavailable; task search falls back to LIKE: %s", exc)
            return False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.database), timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=15000")
            self._ensure_schema(db)
            yield db
        finally:
            db.close()

    @contextmanager
    def _connect_write(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as db, db:
            yield db

    # -- writes -----------------------------------------------------------

    def upsert_task(
        self,
        task_id: str,
        *,
        title: str | None = None,
        workspace: str | None = None,
        workspace_key: str | None = None,
        workspace_identity: str | None = None,
        updated_at: Any = None,
        created_at: Any = None,
        message_count: Any = None,
        preview: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        unread: bool | None = None,
    ) -> dict[str, Any]:
        """Insert or refresh one task row.

        ``None`` means "leave the stored value alone" for every optional field,
        which is what a best-effort sync from a partial conversation summary
        needs. Flags are only overwritten when explicitly supplied.
        """
        identifier = _task_id(task_id)
        now = _now_iso()
        with self._connect_write() as db:
            existing = db.execute(
                "SELECT * FROM task_index WHERE task_id = ?", (identifier,)
            ).fetchone()
            if workspace_key is None and workspace is None and existing is not None:
                stored_key = str(existing["workspace_key"] or "")
                stored_identity = str(existing["workspace_identity"] or "")
            else:
                key_input, readable = _normalize_workspace(workspace)
                if workspace_key is not None:
                    stored_key = str(workspace_key)
                elif key_input:
                    stored_key = hashlib.sha256(key_input.encode("utf-8")).hexdigest()
                else:
                    stored_key = ""
                stored_identity = _clean_identity(
                    workspace_identity if workspace_identity is not None else readable
                )
            old_title = str(existing["title"] or "") if existing is not None else ""
            title_value = _clean_title(title) if title is not None else old_title
            if not title_value and existing is not None:
                title_value = old_title
            old_preview = str(existing["preview"] or "") if existing is not None else ""
            preview_value = _clean_preview(preview) if preview is not None else old_preview
            searchable = _searchable_text(title_value, preview_value)
            count_value = _message_count(message_count)
            if existing is None:
                created_value = _timestamp(created_at) or now
                updated_value = _timestamp(updated_at) or created_value
                db.execute(
                    "INSERT INTO task_index (task_id, title, workspace_key, workspace_identity, "
                    "updated_at, created_at, pinned, archived, unread, searchable_text, preview, "
                    "message_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        identifier,
                        title_value,
                        stored_key,
                        stored_identity,
                        updated_value,
                        created_value,
                        int(bool(pinned)),
                        int(bool(archived)),
                        int(bool(unread)),
                        searchable,
                        preview_value,
                        count_value or 0,
                    ),
                )
            else:
                updated_value = _timestamp(updated_at) or _now_iso()
                count_existing = int(existing["message_count"] or 0)
                db.execute(
                    "UPDATE task_index SET title = ?, workspace_key = ?, workspace_identity = ?, "
                    "updated_at = ?, pinned = ?, archived = ?, unread = ?, searchable_text = ?, "
                    "preview = ?, message_count = ? WHERE task_id = ?",
                    (
                        title_value,
                        stored_key,
                        stored_identity,
                        updated_value,
                        int(pinned) if pinned is not None else int(bool(existing["pinned"])),
                        int(archived) if archived is not None else int(bool(existing["archived"])),
                        int(unread) if unread is not None else int(bool(existing["unread"])),
                        searchable,
                        preview_value,
                        count_value if count_value is not None else count_existing,
                        identifier,
                    ),
                )
            if self._fts:
                db.execute("DELETE FROM task_index_fts WHERE task_id = ?", (identifier,))
                db.execute(
                    "INSERT INTO task_index_fts (task_id, title, searchable_text) VALUES (?, ?, ?)",
                    (identifier, title_value, searchable),
                )
            row = db.execute(
                "SELECT * FROM task_index WHERE task_id = ?", (identifier,)
            ).fetchone()
        return _row_to_dict(row)

    def set_flags(
        self,
        task_id: str,
        *,
        pinned: bool | None = None,
        archived: bool | None = None,
        unread: bool | None = None,
    ) -> dict[str, Any] | None:
        """Update any of the tri-state UI flags; ``None`` leaves it untouched."""
        identifier = _task_id(task_id)
        assignments: list[str] = []
        params: list[Any] = []
        for column, value in (("pinned", pinned), ("archived", archived), ("unread", unread)):
            if value is None:
                continue
            assignments.append(f"{column} = ?")
            params.append(int(bool(value)))
        if not assignments:
            raise ValueError("at least one flag must be provided")
        with self._connect_write() as db:
            db.execute(
                f"UPDATE task_index SET {', '.join(assignments)} WHERE task_id = ?",
                (*params, identifier),
            )
            row = db.execute(
                "SELECT * FROM task_index WHERE task_id = ?", (identifier,)
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def delete_task(self, task_id: str) -> bool:
        identifier = _task_id(task_id)
        with self._connect_write() as db:
            deleted = db.execute(
                "DELETE FROM task_index WHERE task_id = ?", (identifier,)
            ).rowcount
            if self._fts:
                db.execute("DELETE FROM task_index_fts WHERE task_id = ?", (identifier,))
        return bool(deleted)

    # -- reads ------------------------------------------------------------

    def _fts_match_ids(self, db: sqlite3.Connection, needle: str) -> list[str]:
        tokens = _WORD.findall(needle.casefold())
        if not tokens:
            return []
        expression = " AND ".join(f'"{token}"*' for token in tokens[:16])
        try:
            rows = db.execute(
                "SELECT task_id FROM task_index_fts WHERE task_index_fts MATCH ? LIMIT 2000",
                (expression,),
            ).fetchall()
        except sqlite3.Error as exc:
            # A malformed/corrupt index must not fail the listing; the caller
            # adds the LIKE arms anyway.
            logger.warning("task index FTS query failed, using LIKE: %s", exc)
            return []
        return [str(row[0]) for row in rows]

    def _search_clauses(
        self, db: sqlite3.Connection, needle: str
    ) -> tuple[str, list[Any]]:
        like = f"%{_escape_like(needle)}%"
        if self._fts:
            match_ids = self._fts_match_ids(db, needle)
            if match_ids:
                placeholders = ", ".join("?" for _ in match_ids)
                return (
                    f"(task_id IN ({placeholders}) OR title LIKE ? ESCAPE '\\' "
                    "OR searchable_text LIKE ? ESCAPE '\\')",
                    [*match_ids, like, like],
                )
        return (
            "(title LIKE ? ESCAPE '\\' OR searchable_text LIKE ? ESCAPE '\\')",
            [like, like],
        )

    def list_tasks(
        self,
        workspace_key: str | None = None,
        query: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        *,
        archived: bool | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        """One page of task summaries ordered ``pinned DESC, updated_at DESC``.

        ``cursor`` is the opaque ``next_cursor`` from the previous page. The
        cursor carries the full sort tuple, so pinned rows page correctly even
        when they sort ahead of newer activity.
        """
        try:
            size = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        if size < 1 or size > MAX_PAGE:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
        clauses: list[str] = []
        params: list[Any] = []
        with self._connect() as db:
            if workspace_key is not None:
                clauses.append("workspace_key = ?")
                params.append(str(workspace_key))
            if archived is not None:
                clauses.append("archived = ?")
                params.append(int(bool(archived)))
            if pinned is not None:
                clauses.append("pinned = ?")
                params.append(int(bool(pinned)))
            needle = (query or "").strip()
            if needle:
                clause, search_params = self._search_clauses(db, needle)
                clauses.append(clause)
                params.extend(search_params)
            if cursor:
                cursor_pinned, cursor_updated, cursor_task = _decode_cursor(cursor)
                clauses.append(
                    "(pinned < ? OR (pinned = ? AND (updated_at < ? "
                    "OR (updated_at = ? AND task_id > ?))))"
                )
                params.extend(
                    [cursor_pinned, cursor_pinned, cursor_updated, cursor_updated, cursor_task]
                )
            sql = "SELECT * FROM task_index"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY pinned DESC, updated_at DESC, task_id ASC LIMIT ?"
            params.append(size + 1)
            rows = db.execute(sql, params).fetchall()
        items = [_row_to_dict(row) for row in rows[:size]]
        next_cursor = None
        if len(rows) > size and items:
            last = items[-1]
            next_cursor = _encode_cursor(
                int(last["pinned"]), last["updated_at"], last["task_id"]
            )
        return {"items": items, "next_cursor": next_cursor}

    def counts(self, workspace_key: str | None = None) -> dict[str, int]:
        """Totals for badges; scoped to one workspace when ``workspace_key`` is set."""
        where = ""
        params: list[Any] = []
        if workspace_key is not None:
            where = " WHERE workspace_key = ?"
            params.append(str(workspace_key))
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(pinned), 0) AS pinned, "
                "COALESCE(SUM(archived), 0) AS archived, COALESCE(SUM(unread), 0) AS unread, "
                "COUNT(DISTINCT CASE WHEN workspace_key <> '' THEN workspace_key END) "
                "AS workspaces FROM task_index" + where,
                params,
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "pinned": int(row["pinned"] or 0),
            "archived": int(row["archived"] or 0),
            "unread": int(row["unread"] or 0),
            "workspaces": int(row["workspaces"] or 0),
        }
