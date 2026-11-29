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
from collections.abc import Iterator, Sequence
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
    message_count INTEGER NOT NULL DEFAULT 0,
    provider TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    migration_source TEXT NOT NULL DEFAULT '',
    forked_from_task_id TEXT NOT NULL DEFAULT '',
    task_status TEXT NOT NULL DEFAULT 'active',
    root_path TEXT NOT NULL DEFAULT '',
    worktree_root TEXT NOT NULL DEFAULT '',
    cron_automation_id TEXT NOT NULL DEFAULT '',
    off_peak_task_id TEXT NOT NULL DEFAULT '',
    remote_session_id TEXT NOT NULL DEFAULT '',
    generation INTEGER NOT NULL DEFAULT 0,
    scope_key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_task_index_workspace_updated
    ON task_index(workspace_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_index_pinned_archived
    ON task_index(pinned, archived);
"""

#: Columns added after the first task-index schema shipped. ``CREATE TABLE IF
#: NOT EXISTS`` cannot add them to an existing database, so ``_ensure_schema``
#: reconciles them with ``ALTER TABLE ADD COLUMN``. Defaults keep old rows
#: readable without a rewrite.
_TASK_INDEX_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("provider", "TEXT NOT NULL DEFAULT ''"),
    ("mode", "TEXT NOT NULL DEFAULT ''"),
    ("model", "TEXT NOT NULL DEFAULT ''"),
    ("migration_source", "TEXT NOT NULL DEFAULT ''"),
    ("forked_from_task_id", "TEXT NOT NULL DEFAULT ''"),
    ("task_status", "TEXT NOT NULL DEFAULT 'active'"),
    ("root_path", "TEXT NOT NULL DEFAULT ''"),
    ("worktree_root", "TEXT NOT NULL DEFAULT ''"),
    ("cron_automation_id", "TEXT NOT NULL DEFAULT ''"),
    ("off_peak_task_id", "TEXT NOT NULL DEFAULT ''"),
    ("remote_session_id", "TEXT NOT NULL DEFAULT ''"),
    ("generation", "INTEGER NOT NULL DEFAULT 0"),
    ("scope_key", "TEXT NOT NULL DEFAULT ''"),
)

_FTS_SCHEMA_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS task_index_fts USING fts5(
    task_id UNINDEXED,
    title,
    searchable_text,
    tokenize = 'unicode61'
);
"""

#: A purge tombstone survives the row it deleted. A later bulk reindex must not
#: resurrect a task the user explicitly deleted, so ``upsert_task`` consults this
#: table unless the caller asks for an explicit ``resurrect``.
_TOMBSTONE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_index_tombstones (
    task_id TEXT PRIMARY KEY,
    purged_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);
"""

#: Task groups live in the *same* database as the index (ZCode keeps
#: ``task_groups``/``task_group_members`` in one tasks database), so a group and
#: its members move with the index file and cannot drift.
_GROUPS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_groups (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    workspace_key TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_group_members (
    group_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (group_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_task_groups_workspace
    ON task_groups(workspace_key, position);
CREATE INDEX IF NOT EXISTS idx_task_group_members_task
    ON task_group_members(task_id);
"""

_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_NETWORK_PATH = re.compile(r"^\\\\[^\\]+\\")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class InvalidTaskCursor(ValueError):  # noqa: N818 - public name already documented
    """A pagination cursor that this store did not issue (or was corrupted)."""


class TaskIndexTombstoned(ValueError):
    """An upsert targeted a task that was explicitly purged from the index."""


#: Sort fields the task list accepts. ZCode's ``sortBy`` exposes the same pair.
SORT_FIELDS: tuple[str, ...] = ("updated", "created")
#: List kinds. ``pinned`` and ``archived`` are views over the flag columns.
LIST_KINDS: tuple[str, ...] = ("all", "pinned", "archived")
SNIPPET_CHARS = 180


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


def _encode_cursor(sort_by: str, pinned: int, sort_value: str, task_id: str) -> str:
    payload = json.dumps(
        [sort_by, int(pinned), sort_value, task_id], separators=(",", ":")
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, *, expected_sort: str) -> tuple[int, str, str]:
    try:
        padded = str(cursor) + "=" * (-len(str(cursor)) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(payload, list) or len(payload) != 4:
            raise ValueError("cursor payload has the wrong shape")
        sort_by, pinned, sort_value, task_id = payload
        if sort_by not in SORT_FIELDS:
            raise ValueError("cursor sort field is unknown")
        if sort_by != expected_sort:
            raise ValueError("cursor belongs to a different sort order")
        pinned_int = 1 if int(pinned) else 0
        sort_text = str(sort_value)
        identifier = str(task_id)
        if not sort_text or not identifier or len(identifier) > MAX_TASK_ID:
            raise ValueError("cursor payload is incomplete")
        return pinned_int, sort_text, identifier
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as exc:
        raise InvalidTaskCursor("invalid task index cursor") from exc


def _snippet(text: str, needle: str, *, width: int = SNIPPET_CHARS) -> str | None:
    """A bounded excerpt around the first match, or ``None`` without a match.

    The snippet is built from the stored searchable text only (title +
    preview), so it can never leak message bodies the index never held.
    """
    if not text:
        return None
    haystack = text.casefold()
    index = haystack.find(needle.casefold()) if needle else 0
    if index < 0:
        return None
    start = max(0, index - width // 3)
    end = min(len(text), start + width)
    excerpt = " ".join(text[start:end].split())
    if not excerpt:
        return None
    prefix = "\u2026" if start > 0 else ""
    suffix = "\u2026" if end < len(text) else ""
    return f"{prefix}{excerpt}{suffix}"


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
        "provider": str(row["provider"] or ""),
        "mode": str(row["mode"] or ""),
        "model": str(row["model"] or ""),
        "migration_source": str(row["migration_source"] or ""),
        "forked_from_task_id": str(row["forked_from_task_id"] or ""),
        "task_status": str(row["task_status"] or "active"),
        "root_path": str(row["root_path"] or ""),
        "worktree_root": str(row["worktree_root"] or ""),
        "cron_automation_id": str(row["cron_automation_id"] or ""),
        "off_peak_task_id": str(row["off_peak_task_id"] or ""),
        "remote_session_id": str(row["remote_session_id"] or ""),
        "remoteSessionId": str(row["remote_session_id"] or "") or None,
        "generation": int(row["generation"] or 0),
        "scope_key": str(row["scope_key"] or ""),
        "scopeKey": str(row["scope_key"] or "") or None,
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
            db.executescript(_TOMBSTONE_SCHEMA_SQL)
            db.executescript(_GROUPS_SCHEMA_SQL)
            existing_columns = {
                str(row[1]) for row in db.execute("PRAGMA table_info(task_index)")
            }
            for column, declaration in _TASK_INDEX_EXTRA_COLUMNS:
                if column in existing_columns:
                    continue
                db.execute(
                    f"ALTER TABLE task_index ADD COLUMN {column} {declaration}"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_index_status "
                "ON task_index(task_status)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_index_scope "
                "ON task_index(scope_key)"
            )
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
        provider: str | None = None,
        mode: str | None = None,
        model: str | None = None,
        migration_source: str | None = None,
        forked_from_task_id: str | None = None,
        task_status: str | None = None,
        root_path: str | None = None,
        worktree_root: str | None = None,
        cron_automation_id: str | None = None,
        off_peak_task_id: str | None = None,
        remote_session_id: str | None = None,
        remoteSessionId: str | None = None,  # noqa: N803 - API payload spelling
        generation: Any = None,
        scope_key: str | None = None,
        scopeKey: str | None = None,  # noqa: N803 - API payload spelling
        resurrect: bool = False,
    ) -> dict[str, Any]:
        """Insert or refresh one task row.

        ``None`` means "leave the stored value alone" for every optional field,
        which is what a best-effort sync from a partial conversation summary
        needs. Flags are only overwritten when explicitly supplied.

        A remote address (``workspace`` + ``remoteSessionId`` + ``generation``)
        is validated as one scope: the same task cannot silently move to a
        different session at the same generation, a generation regression is
        refused, and a newer generation rebinds the row (the host reconnected).

        A purged task id keeps a tombstone: the upsert refuses with
        :class:`TaskIndexTombstoned` unless ``resurrect=True`` is passed for an
        explicit operator action.
        """

        from atlas.remote.workspace import (
            WorkspaceScopeError,
            workspace_scope,
        )

        identifier = _task_id(task_id)
        now = _now_iso()
        supplied_session = (
            remoteSessionId if remoteSessionId is not None else remote_session_id
        )
        supplied_scope = scopeKey if scopeKey is not None else scope_key
        generation_value: int | None = None
        if generation not in (None, ""):
            if isinstance(generation, bool):
                raise ValueError("generation 必须是非负整数")
            try:
                generation_value = int(generation)
            except (TypeError, ValueError) as exc:
                raise ValueError("generation 必须是非负整数") from exc
            if generation_value < 0:
                raise ValueError("generation 必须是非负整数")
        with self._connect_write() as db:
            existing = db.execute(
                "SELECT * FROM task_index WHERE task_id = ?", (identifier,)
            ).fetchone()
            tombstone = db.execute(
                "SELECT task_id FROM task_index_tombstones WHERE task_id = ?",
                (identifier,),
            ).fetchone()
            if tombstone is not None:
                if not resurrect:
                    raise TaskIndexTombstoned(
                        f"task {identifier!r} was purged from the index; "
                        "pass resurrect=True to index it again"
                    )
                db.execute(
                    "DELETE FROM task_index_tombstones WHERE task_id = ?", (identifier,)
                )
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
            existing_session = (
                str(existing["remote_session_id"] or "") if existing is not None else ""
            )
            existing_generation = (
                int(existing["generation"] or 0) if existing is not None else 0
            )
            existing_scope_key = (
                str(existing["scope_key"] or "") if existing is not None else ""
            )
            candidate = None
            raw_workspace = str(workspace or "").strip()
            if raw_workspace and supplied_session:
                try:
                    candidate = workspace_scope(
                        raw_workspace,
                        remote_session_id=supplied_session,
                        generation=generation_value or 0,
                    )
                except WorkspaceScopeError as exc:
                    raise ValueError(str(exc)) from exc
                if supplied_scope and str(supplied_scope) != candidate.scope_key:
                    raise ValueError("scopeKey 与 workspace/remoteSessionId/generation 不一致")
                stored_key = candidate.workspace_key
                stored_identity = candidate.workspace_identity
            if candidate is not None and (existing_session or existing_generation):
                from atlas.remote.workspace import require_compatible_scope

                try:
                    require_compatible_scope(
                        candidate,
                        stored_workspace_key=str(existing["workspace_key"] or ""),
                        stored_remote_session_id=existing_session,
                        stored_generation=existing_generation,
                        stored_scope_key=existing_scope_key,
                    )
                except WorkspaceScopeError as exc:
                    raise ValueError(str(exc)) from exc
                stored_session = str(candidate.remote_session_id or "")
                stored_generation = candidate.generation
                stored_scope = candidate.scope_key
            elif candidate is not None:
                stored_session = str(candidate.remote_session_id or "")
                stored_generation = candidate.generation
                stored_scope = candidate.scope_key
            elif supplied_session:
                stored_session = str(supplied_session)
                stored_generation = generation_value or 0
                stored_scope = str(supplied_scope or "")
            elif raw_workspace and existing_session and stored_key == str(
                existing["workspace_key"] or ""
            ):
                # A partial sync refreshed only the path/title: keep the
                # remote address that still describes it.
                stored_session = existing_session
                stored_generation = existing_generation
                stored_scope = existing_scope_key
            else:
                # A different workspace (or a local one) clears the remote
                # address instead of pairing a stale session with a new path.
                stored_session = ""
                stored_generation = 0
                stored_scope = ""
            old_title = str(existing["title"] or "") if existing is not None else ""
            title_value = _clean_title(title) if title is not None else old_title
            if not title_value and existing is not None:
                title_value = old_title
            old_preview = str(existing["preview"] or "") if existing is not None else ""
            preview_value = _clean_preview(preview) if preview is not None else old_preview
            searchable = _searchable_text(title_value, preview_value)
            count_value = _message_count(message_count)
            extra_values: dict[str, str] = {}
            for column, supplied in (
                ("provider", provider),
                ("mode", mode),
                ("model", model),
                ("migration_source", migration_source),
                ("forked_from_task_id", forked_from_task_id),
                ("task_status", task_status),
                ("root_path", root_path),
                ("worktree_root", worktree_root),
                ("cron_automation_id", cron_automation_id),
                ("off_peak_task_id", off_peak_task_id),
            ):
                if supplied is not None:
                    extra_values[column] = _clean_identity(supplied)
                elif existing is not None:
                    extra_values[column] = str(existing[column] or "")
                else:
                    extra_values[column] = "active" if column == "task_status" else ""
            extra_values["remote_session_id"] = stored_session
            extra_values["scope_key"] = stored_scope
            extra_columns = tuple(extra_values)
            if existing is None:
                created_value = _timestamp(created_at) or now
                updated_value = _timestamp(updated_at) or created_value
                db.execute(
                    "INSERT INTO task_index (task_id, title, workspace_key, workspace_identity, "
                    "updated_at, created_at, pinned, archived, unread, searchable_text, preview, "
                    "message_count, generation, " + ", ".join(extra_columns) + ") VALUES ("
                    + ", ".join("?" for _ in range(13 + len(extra_columns))) + ")",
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
                        int(stored_generation),
                        *(extra_values[column] for column in extra_columns),
                    ),
                )
            else:
                updated_value = _timestamp(updated_at) or _now_iso()
                count_existing = int(existing["message_count"] or 0)
                extra_assignments = ", ".join(
                    f"{column} = ?" for column in extra_columns
                )
                db.execute(
                    "UPDATE task_index SET title = ?, workspace_key = ?, workspace_identity = ?, "
                    "updated_at = ?, pinned = ?, archived = ?, unread = ?, searchable_text = ?, "
                    "preview = ?, message_count = ?, generation = ?, " + extra_assignments
                    + " WHERE task_id = ?",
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
                        int(stored_generation),
                        *(extra_values[column] for column in extra_columns),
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

    def delete_task(self, task_id: str, *, reason: str = "") -> bool:
        """Remove one row and record a purge tombstone for its id.

        The tombstone means a later bulk reindex (or a partial sync replaying an
        old conversation summary) cannot resurrect a task the user deleted. The
        caller can still force re-indexing with ``upsert_task(...,
        resurrect=True)``.
        """
        identifier = _task_id(task_id)
        with self._connect_write() as db:
            deleted = db.execute(
                "DELETE FROM task_index WHERE task_id = ?", (identifier,)
            ).rowcount
            if self._fts:
                db.execute("DELETE FROM task_index_fts WHERE task_id = ?", (identifier,))
            db.execute("DELETE FROM task_group_members WHERE task_id = ?", (identifier,))
            db.execute(
                "INSERT INTO task_index_tombstones (task_id, purged_at, reason) "
                "VALUES (?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
                "purged_at = excluded.purged_at, reason = excluded.reason",
                (identifier, _now_iso(), _clean_identity(reason)),
            )
        return bool(deleted)

    def purge_tombstones(self, *, before: Any = None) -> int:
        """Drop tombstones older than ``before`` (or all of them); returns the count."""
        with self._connect_write() as db:
            cutoff = _timestamp(before) if before not in (None, "") else None
            if cutoff is None:
                removed = db.execute("DELETE FROM task_index_tombstones").rowcount
            else:
                removed = db.execute(
                    "DELETE FROM task_index_tombstones WHERE purged_at < ?",
                    (cutoff,),
                ).rowcount
        return int(removed)

    def is_tombstoned(self, task_id: str) -> bool:
        identifier = _task_id(task_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM task_index_tombstones WHERE task_id = ?",
                (identifier,),
            ).fetchone()
        return row is not None

    def tombstone_count(self) -> int:
        with self._connect() as db:
            row = db.execute("SELECT COUNT(*) FROM task_index_tombstones").fetchone()
        return int(row[0] or 0)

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
        task_status: str | None = None,
        provider: str | None = None,
        mode: str | None = None,
        sort_by: str = "updated",
        kind: str = "all",
        snippet: bool = False,
    ) -> dict[str, Any]:
        """One page of task summaries plus the matching ``total``.

        Ordering is pinned first, then the requested ``sort_by`` column
        (``updated`` or ``created``) descending, then ``task_id`` ascending as
        the deterministic tiebreak. ``kind`` selects the ZCode list views:
        ``all`` (no flag filter), ``pinned`` (only pinned rows) or ``archived``
        (only archived rows). ``cursor`` is the opaque ``next_cursor`` of the
        previous page and carries the sort field, so a cursor cannot be replayed
        against a different order.
        """
        try:
            size = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        if size < 1 or size > MAX_PAGE:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
        normalized_sort = str(sort_by or "updated").strip().casefold()
        if normalized_sort not in SORT_FIELDS:
            raise ValueError(f"sort_by must be one of: {', '.join(SORT_FIELDS)}")
        normalized_kind = str(kind or "all").strip().casefold()
        if normalized_kind not in LIST_KINDS:
            raise ValueError(f"kind must be one of: {', '.join(LIST_KINDS)}")
        if normalized_kind == "pinned":
            pinned = True
        elif normalized_kind == "archived":
            archived = True
        sort_column = "updated_at" if normalized_sort == "updated" else "created_at"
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
            if task_status:
                clauses.append("task_status = ?")
                params.append(str(task_status))
            if provider:
                clauses.append("provider = ?")
                params.append(str(provider))
            if mode:
                clauses.append("mode = ?")
                params.append(str(mode))
            needle = (query or "").strip()
            if needle:
                clause, search_params = self._search_clauses(db, needle)
                clauses.append(clause)
                params.extend(search_params)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            total = int(
                db.execute(
                    "SELECT COUNT(*) FROM task_index" + where, params
                ).fetchone()[0]
                or 0
            )
            page_clauses = list(clauses)
            page_params = list(params)
            if cursor:
                cursor_pinned, cursor_sort, cursor_task = _decode_cursor(
                    cursor, expected_sort=normalized_sort
                )
                page_clauses.append(
                    "(pinned < ? OR (pinned = ? AND (" + sort_column + " < ? "
                    "OR (" + sort_column + " = ? AND task_id > ?))))"
                )
                page_params.extend(
                    [cursor_pinned, cursor_pinned, cursor_sort, cursor_sort, cursor_task]
                )
            sql = "SELECT * FROM task_index"
            if page_clauses:
                sql += " WHERE " + " AND ".join(page_clauses)
            sql += (
                f" ORDER BY pinned DESC, {sort_column} DESC, task_id ASC LIMIT ?"
            )
            page_params.append(size + 1)
            rows = db.execute(sql, page_params).fetchall()
        items = [_row_to_dict(row) for row in rows[:size]]
        if snippet:
            for item in items:
                item["snippet"] = _snippet(str(item["searchable_text"]), needle)
        next_cursor = None
        if len(rows) > size and items:
            last = items[-1]
            next_cursor = _encode_cursor(
                normalized_sort,
                int(last["pinned"]),
                str(last["updated_at" if normalized_sort == "updated" else "created_at"]),
                str(last["task_id"]),
            )
        return {
            "items": items,
            "next_cursor": next_cursor,
            "total": total,
            "has_more": next_cursor is not None,
            "sort_by": normalized_sort,
            "kind": normalized_kind,
        }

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

    # -- task groups (same database) --------------------------------------

    @staticmethod
    def _group_id(value: Any) -> str:
        identifier = str(value or "").strip()
        if not identifier:
            raise ValueError("group_id is required")
        if len(identifier) > MAX_TASK_ID or any(ord(c) < 32 for c in identifier):
            raise ValueError("group_id is invalid")
        return identifier

    def _group_row(self, db: sqlite3.Connection, group_id: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT * FROM task_groups WHERE group_id = ?", (group_id,)
        ).fetchone()
        if row is None:
            return None
        members = [
            str(member[0])
            for member in db.execute(
                "SELECT task_id FROM task_group_members WHERE group_id = ? "
                "ORDER BY position ASC, task_id ASC",
                (group_id,),
            ).fetchall()
        ]
        return {
            "group_id": str(row["group_id"]),
            "name": str(row["name"] or ""),
            "workspace_key": str(row["workspace_key"] or ""),
            "position": int(row["position"] or 0),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
            "members": members,
            "member_count": len(members),
        }

    def upsert_group(
        self,
        group_id: str,
        *,
        name: str | None = None,
        workspace: str | None = None,
        workspace_key: str | None = None,
        position: int | None = None,
        members: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Create or rename one task group; ``members`` replaces membership."""
        identifier = self._group_id(group_id)
        now = _now_iso()
        if workspace_key is not None:
            key = str(workspace_key)
        elif workspace is not None:
            key = workspace_key_for(workspace)
        else:
            key = ""
        if position is None:
            position_value = 0
        elif isinstance(position, bool) or not isinstance(position, int):
            raise ValueError("position must be an integer")
        elif position < 0:
            raise ValueError("position must be non-negative")
        else:
            position_value = position
        with self._connect_write() as db:
            existing = db.execute(
                "SELECT * FROM task_groups WHERE group_id = ?", (identifier,)
            ).fetchone()
            if existing is None:
                db.execute(
                    "INSERT INTO task_groups (group_id, name, workspace_key, position, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        identifier,
                        _clean_title(name) if name is not None else "",
                        key,
                        position_value,
                        now,
                        now,
                    ),
                )
            else:
                db.execute(
                    "UPDATE task_groups SET name = ?, workspace_key = ?, position = ?, "
                    "updated_at = ? WHERE group_id = ?",
                    (
                        _clean_title(name) if name is not None else str(existing["name"] or ""),
                        key if workspace is not None or workspace_key is not None
                        else str(existing["workspace_key"] or ""),
                        position_value if position is not None else int(existing["position"] or 0),
                        now,
                        identifier,
                    ),
                )
            if members is not None:
                clean_members: list[str] = []
                for member in members:
                    task = _task_id(member)
                    if task not in clean_members:
                        clean_members.append(task)
                db.execute(
                    "DELETE FROM task_group_members WHERE group_id = ?", (identifier,)
                )
                db.executemany(
                    "INSERT INTO task_group_members (group_id, task_id, position, added_at) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (identifier, task, index, now)
                        for index, task in enumerate(clean_members)
                    ],
                )
            group = self._group_row(db, identifier)
        if group is None:  # defensive: the row was inserted/selected in one transaction
            raise RuntimeError("task group disappeared during upsert")
        return group

    def delete_group(self, group_id: str) -> bool:
        identifier = self._group_id(group_id)
        with self._connect_write() as db:
            db.execute(
                "DELETE FROM task_group_members WHERE group_id = ?", (identifier,)
            )
            deleted = db.execute(
                "DELETE FROM task_groups WHERE group_id = ?", (identifier,)
            ).rowcount
        return bool(deleted)

    def list_groups(self, workspace_key: str | None = None) -> list[dict[str, Any]]:
        clauses = ""
        params: list[Any] = []
        if workspace_key is not None:
            clauses = " WHERE workspace_key = ?"
            params.append(str(workspace_key))
        with self._connect() as db:
            rows = db.execute(
                "SELECT group_id FROM task_groups" + clauses
                + " ORDER BY position ASC, group_id ASC",
                params,
            ).fetchall()
            groups = [self._group_row(db, str(row[0])) for row in rows]
        return [group for group in groups if group is not None]

    def set_group_members(self, group_id: str, members: Sequence[str]) -> dict[str, Any] | None:
        identifier = self._group_id(group_id)
        clean: list[str] = []
        for member in members:
            task = _task_id(member)
            if task not in clean:
                clean.append(task)
        now = _now_iso()
        with self._connect_write() as db:
            if db.execute(
                "SELECT 1 FROM task_groups WHERE group_id = ?", (identifier,)
            ).fetchone() is None:
                return None
            db.execute("DELETE FROM task_group_members WHERE group_id = ?", (identifier,))
            db.executemany(
                "INSERT INTO task_group_members (group_id, task_id, position, added_at) "
                "VALUES (?, ?, ?, ?)",
                [(identifier, task, index, now) for index, task in enumerate(clean)],
            )
            db.execute(
                "UPDATE task_groups SET updated_at = ? WHERE group_id = ?",
                (now, identifier),
            )
            return self._group_row(db, identifier)

    def groups_for_task(self, task_id: str) -> list[str]:
        identifier = _task_id(task_id)
        with self._connect() as db:
            return [
                str(row[0])
                for row in db.execute(
                    "SELECT group_id FROM task_group_members WHERE task_id = ? "
                    "ORDER BY group_id ASC",
                    (identifier,),
                ).fetchall()
            ]
