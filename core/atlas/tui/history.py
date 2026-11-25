"""Persistent input history for the native Atlas TUI.

Entries are stored one JSON string per line.  Writes go through Atlas'
atomic write helper so a crash mid-save cannot truncate the history, and the
store survives process restarts because every append persists immediately.

The class is also the navigator: Up/Down walk the list, consecutive duplicates
are ignored, and prefix search backs completion of earlier prompts.
"""

from __future__ import annotations

import json
from pathlib import Path

__all__ = ["HistoryStore"]

_MAX_LIMIT = 10_000


class HistoryStore:
    """Append-only history file with navigation and prefix search."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_entries: int = 1000,
        autosave: bool = True,
    ) -> None:
        self._path = Path(path).expanduser() if path is not None else None
        self._max_entries = max(1, max_entries)
        self._autosave = autosave
        self._entries: list[str] = []
        self._nav_index: int | None = None
        self._nav_draft = ""
        if self._path is not None:
            self._entries = self._read_entries(self._path)[-self._max_entries :]

    # -- read-only surface -------------------------------------------------

    @property
    def path(self) -> Path | None:
        """Backing file, or ``None`` for a memory-only store."""
        return self._path

    @property
    def entries(self) -> tuple[str, ...]:
        """All retained entries, oldest first."""
        return tuple(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    # -- mutation -----------------------------------------------------------

    def append(self, text: str) -> bool:
        """Append ``text`` unless it equals the newest entry; persist it.

        Returns whether the history changed.
        """
        entry = text.strip()
        if not entry:
            return False
        if self._entries and self._entries[-1] == entry:
            return False
        self._entries.append(entry)
        if len(self._entries) > self._max_entries:
            del self._entries[: len(self._entries) - self._max_entries]
        self._nav_index = None
        self._nav_draft = ""
        if self._autosave:
            self.save()
        return True

    def clear(self) -> None:
        """Remove every entry and persist the empty file."""
        self._entries.clear()
        self._nav_index = None
        self._nav_draft = ""
        if self._autosave:
            self.save()

    def save(self) -> None:
        """Atomically write the history to its backing file."""
        path = self._path
        if path is None:
            return
        payload = "".join(
            json.dumps(entry, ensure_ascii=False) + "\n" for entry in self._entries
        )
        from atlas.atomic_io import atomic_write_text

        atomic_write_text(path, payload, encoding="utf-8", create_parents=True, mode=0o600)

    # -- navigation ---------------------------------------------------------

    def reset_navigation(self) -> None:
        """Leave history navigation and drop the saved draft."""
        self._nav_index = None
        self._nav_draft = ""

    def previous(self, draft: str = "") -> str | None:
        """Return the previous entry, or ``None`` when history is empty/at the start."""
        if not self._entries:
            return None
        if self._nav_index is None:
            self._nav_draft = draft
            self._nav_index = len(self._entries) - 1
        else:
            self._nav_index = max(0, self._nav_index - 1)
        return self._entries[self._nav_index]

    def next(self) -> str | None:
        """Return the next entry, restoring the saved draft at the end."""
        if self._nav_index is None:
            return None
        if self._nav_index >= len(self._entries) - 1:
            self._nav_index = None
            return self._nav_draft
        self._nav_index += 1
        return self._entries[self._nav_index]

    def search_prefix(self, prefix: str, *, limit: int = 50) -> list[str]:
        """Entries starting with ``prefix``, newest first."""
        needle = prefix.strip().lower()
        bound = max(1, min(limit, _MAX_LIMIT))
        matches: list[str] = []
        for entry in reversed(self._entries):
            if not needle or entry.lower().startswith(needle):
                matches.append(entry)
                if len(matches) >= bound:
                    break
        return matches

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _read_entries(path: Path) -> list[str]:
        if not path.exists():
            return []
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        entries: list[str] = []
        for line in raw.splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            try:
                value = json.loads(candidate)
            except json.JSONDecodeError:
                value = candidate
            if isinstance(value, str) and value.strip():
                entries.append(value)
        return entries
