"""Persistent enable/disable state for slash commands.

A command can come from Atlas user Markdown, a project directory, a plugin or
a Recipe. ``list_user_commands`` deliberately returns the complete inventory;
this store records the user's per-command switch so the listing can hide a
disabled command while settings still sees it. IDs are the stable command ids
already exposed by ``UserCommand.to_dict()`` (``source:relative`` or
``plugin-handler:<name>``).
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = ["CommandAvailabilityStore", "default_command_availability_path"]

#: Command ids contain ``:`` and ``/``; bound them and refuse control chars.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,300}$")


def default_command_availability_path() -> Path:
    """Live ``<data root>/data/command-availability.json``."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "data" / "command-availability.json"


class CommandAvailabilityStore:
    """Thread-safe, file-backed set of disabled command ids."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_command_availability_path()
        self._lock = threading.RLock()
        self._disabled: set[str] | None = None

    @staticmethod
    def _valid_id(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text if _ID_RE.fullmatch(text) else None

    def _load(self) -> set[str]:
        if self._disabled is not None:
            return self._disabled
        disabled: set[str] = set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict):
            raw = data.get("disabled")
            if isinstance(raw, list):
                disabled = {value for value in (self._valid_id(item) for item in raw) if value}
        self._disabled = disabled
        return disabled

    def _save(self, disabled: set[str]) -> None:
        payload = json.dumps(
            {
                "version": 1,
                "disabled": sorted(disabled),
                "updated_at": datetime.now(UTC).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def disabled_ids(self) -> set[str]:
        with self._lock:
            return set(self._load())

    def is_enabled(self, command_id: str) -> bool:
        value = self._valid_id(command_id)
        if value is None:
            return True
        with self._lock:
            return value not in self._load()

    def set_enabled(self, command_id: str, enabled: bool) -> dict[str, Any]:
        value = self._valid_id(command_id)
        if value is None:
            raise ValueError("command id must be a non-empty identifier")
        with self._lock:
            disabled = set(self._load())
            changed = False
            if enabled:
                if value in disabled:
                    disabled.remove(value)
                    changed = True
            elif value not in disabled:
                disabled.add(value)
                changed = True
            if changed:
                self._save(disabled)
                self._disabled = disabled
            return {
                "id": value,
                "enabled": bool(enabled),
                "changed": changed,
                "disabled_count": len(disabled),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            disabled = sorted(self._load())
        return {"version": 1, "disabled": disabled, "disabled_count": len(disabled)}
