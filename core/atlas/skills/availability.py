"""Persistent user enable/disable state for discovered skills.

``SKILL.md`` frontmatter describes a skill; it is not a per-installation
switch. The Skill Registry already stores installed-package lifecycle state,
but built-in and filesystem-discovered skills need a small durable preference
store that the ``SkillManager`` consults while building its index. This module
is that store: one JSON document under the data root, atomic writes, and a
corrupt file degrades to "everything enabled" instead of breaking discovery.

The store is intentionally name-keyed (not path-keyed): renaming a skill is a
new skill, while moving the same name between sources keeps the user's choice.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = ["SkillAvailabilityStore", "default_skill_availability_path"]

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def default_skill_availability_path() -> Path:
    """Live ``<data root>/data/skill-availability.json``, resolved per call."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "data" / "skill-availability.json"


class SkillAvailabilityStore:
    """Thread-safe, file-backed set of disabled skill names."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_skill_availability_path()
        self._lock = threading.RLock()
        self._disabled: set[str] | None = None

    @staticmethod
    def _valid_name(name: Any) -> str | None:
        if not isinstance(name, str):
            return None
        value = name.strip()
        return value if _NAME_RE.fullmatch(value) else None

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
                disabled = {
                    value for value in (self._valid_name(item) for item in raw) if value
                }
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

    def disabled_names(self) -> set[str]:
        with self._lock:
            return set(self._load())

    def is_enabled(self, name: str) -> bool:
        value = self._valid_name(name)
        if value is None:
            return True
        with self._lock:
            return value not in self._load()

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        value = self._valid_name(name)
        if value is None:
            raise ValueError("skill name must be a non-empty identifier")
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
                "name": value,
                "enabled": bool(enabled),
                "changed": changed,
                "disabled_count": len(disabled),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            disabled = sorted(self._load())
        return {"version": 1, "disabled": disabled, "disabled_count": len(disabled)}
