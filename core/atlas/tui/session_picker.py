"""Read-only session listing and resume for the native Atlas TUI.

The picker opens the engine state database in read-only mode for the duration
of one query, so listing or previewing sessions can never mutate the store the
agent is writing to.  Resume returns the session metadata plus the last
messages, which the TUI prints before the next turn and uses to keep the same
conversation id.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ResumeView",
    "SessionPicker",
    "SessionSummary",
    "TranscriptEntry",
    "default_state_db_path",
]

_MAX_PREVIEW_CHARS = 160
_ROLE_LABELS = {"user": "用户", "assistant": "Atlas", "tool": "工具"}


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """One resumable session row, reduced to display fields."""

    session_id: str
    title: str
    model: str
    updated_at: float
    message_count: int
    source: str
    preview: str = ""
    cwd: str = ""

    @property
    def display_title(self) -> str:
        """Title with a stable fallback."""
        return self.title.strip() or "（未命名会话）"

    @property
    def display_model(self) -> str:
        """Model id with a stable fallback."""
        return self.model.strip() or "未知模型"

    @property
    def updated_label(self) -> str:
        """Local ``YYYY-MM-DD HH:MM`` label for the last activity."""
        if self.updated_at <= 0:
            return "未知时间"
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.updated_at))
        except (OSError, OverflowError, ValueError):
            return "未知时间"

    def display_line(self, index: int) -> str:
        """Numbered one-line row used by ``/sessions``."""
        return (
            f"{index:>2}. {self.display_title} · {self.display_model} · "
            f"{self.message_count} 条消息 · {self.updated_label} · {self.session_id}"
        )


@dataclass(frozen=True, slots=True)
class TranscriptEntry:
    """One message from a resumed transcript preview."""

    role: str
    content: str
    tool_name: str = ""

    @property
    def role_label(self) -> str:
        """Localized role label."""
        return _ROLE_LABELS.get(self.role, self.role or "消息")

    def display_line(self) -> str:
        """Indented preview line."""
        content = " ".join(self.content.split())
        if len(content) > _MAX_PREVIEW_CHARS:
            content = content[: _MAX_PREVIEW_CHARS - 1] + "…"
        suffix = f"（{self.tool_name}）" if self.tool_name else ""
        return f"  {self.role_label}{suffix}: {content}"


@dataclass(frozen=True, slots=True)
class ResumeView:
    """A session plus the transcript preview loaded for it."""

    session: SessionSummary
    messages: tuple[TranscriptEntry, ...]

    def preview_lines(self) -> list[str]:
        """Display lines for the loaded preview."""
        return [entry.display_line() for entry in self.messages]


class SessionPicker:
    """List and resume sessions from a read-only ``SessionDB`` handle."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        limit: int = 20,
        preview_limit: int = 6,
        db_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._db_path = Path(db_path).expanduser() if db_path is not None else None
        self._limit = max(1, limit)
        self._preview_limit = max(1, preview_limit)
        self._db_factory = db_factory
        self.last_error: str | None = None

    @property
    def db_path(self) -> Path:
        """Resolved database path (defaults to the engine state DB)."""
        if self._db_path is not None:
            return self._db_path
        return default_state_db_path()

    @property
    def available(self) -> bool:
        """Whether the state database file exists."""
        try:
            return self.db_path.is_file()
        except OSError:
            return False

    # -- queries ------------------------------------------------------------

    def list_sessions(self, *, limit: int | None = None) -> list[SessionSummary]:
        """Return resumable sessions, newest activity first."""
        bound = max(1, limit if limit is not None else self._limit)
        with self._open_db() as db:
            if db is None:
                return []
            try:
                rows = db.list_sessions_rich(
                    limit=bound,
                    order_by_last_active=True,
                    include_archived=False,
                )
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return []
        return [_summary_from_row(row) for row in rows]

    def get(self, session_id: str) -> SessionSummary | None:
        """Return one session summary by exact id."""
        target = session_id.strip()
        if not target:
            return None
        with self._open_db() as db:
            if db is None:
                return None
            try:
                row = db.get_session(target)
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return None
        if not row:
            return None
        return _summary_from_row(row)

    def transcript(self, session_id: str, *, limit: int | None = None) -> list[TranscriptEntry]:
        """Load the newest messages of ``session_id`` in chronological order."""
        bound = max(1, limit if limit is not None else self._preview_limit)
        with self._open_db() as db:
            if db is None:
                return []
            try:
                rows = db.get_messages(session_id, limit=bound, latest=True)
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return []
        entries: list[TranscriptEntry] = []
        for row in rows:
            role = str(row.get("role") or "")
            if role not in _ROLE_LABELS:
                continue
            content = row.get("content")
            text = content if isinstance(content, str) else ""
            tool_name = str(row.get("tool_name") or "")
            entries.append(TranscriptEntry(role=role, content=text, tool_name=tool_name))
        return entries

    def resume(self, selector: str | int) -> ResumeView | None:
        """Resolve ``selector`` (index, id or unique id prefix) and load its preview."""
        sessions = self.list_sessions()
        if not sessions:
            return None
        summary = self._resolve_selector(sessions, selector)
        if summary is None:
            return None
        return ResumeView(summary, tuple(self.transcript(summary.session_id)))

    def render_rows(self, sessions: list[SessionSummary] | None = None) -> list[str]:
        """Numbered display lines for a session list."""
        rows = self.list_sessions() if sessions is None else sessions
        return [summary.display_line(index) for index, summary in enumerate(rows, start=1)]

    # -- internals ----------------------------------------------------------

    def _resolve_selector(
        self, sessions: list[SessionSummary], selector: str | int
    ) -> SessionSummary | None:
        if isinstance(selector, int):
            index = selector
        else:
            text = selector.strip()
            if not text:
                return None
            if text.isdigit():
                index = int(text)
            else:
                exact = next((row for row in sessions if row.session_id == text), None)
                if exact is not None:
                    return exact
                prefix = [row for row in sessions if row.session_id.startswith(text)]
                return prefix[0] if len(prefix) == 1 else None
        if 1 <= index <= len(sessions):
            return sessions[index - 1]
        if 0 <= index < len(sessions):
            return sessions[index]
        return None

    @contextmanager
    def _open_db(self) -> Iterator[Any]:
        path = self.db_path
        if not path.is_file():
            yield None
            return
        factory = self._db_factory
        if factory is None:
            from atlas.engine.state.atlas_state import SessionDB

            def factory(db_path: Path, *, read_only: bool = True) -> Any:
                return SessionDB(db_path=db_path, read_only=read_only)

        try:
            db = factory(path, read_only=True)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            yield None
            return
        try:
            yield db
        finally:
            close = getattr(db, "close", None)
            if callable(close):
                try:
                    close()
                except (sqlite3.Error, OSError, RuntimeError) as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"


def default_state_db_path() -> Path:
    """Engine state database resolved through the same home as ``SessionDB``."""
    from atlas.engine.atlas_constants import get_atlas_home

    return get_atlas_home() / "state.db"


def _summary_from_row(row: Any) -> SessionSummary:
    def text(key: str) -> str:
        value = row.get(key) if hasattr(row, "get") else None
        return str(value).strip() if value is not None else ""

    updated = 0.0
    for key in ("last_active", "last_activity_at", "started_at"):
        value = row.get(key) if hasattr(row, "get") else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            updated = float(value)
            break
    count = row.get("message_count") if hasattr(row, "get") else 0
    try:
        message_count = int(count or 0)
    except (TypeError, ValueError):
        message_count = 0
    return SessionSummary(
        session_id=text("id"),
        title=text("title"),
        model=text("model"),
        updated_at=updated,
        message_count=message_count,
        source=text("source"),
        preview=text("preview"),
        cwd=text("cwd"),
    )
