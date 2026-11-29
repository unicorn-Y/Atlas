"""Bounded per-scope widget state for Gen UI pages.

Like ZCode, Gen UI pages may persist two JSON snapshots:

* ``modelContent`` — the small, model-relevant state that may be attached to a
  later user turn as context;
* ``privateContent`` — UI-only state used to restore the page on reload.

State is scoped by workspace identity and session, never by path alone, so two
workspaces cannot read each other's values.  Files stay below the Atlas data
directory and every write is atomic.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contract import (
    GEN_UI_CONTEXT_MAX_BYTES,
    GEN_UI_STATE_MAX_BYTES,
    GEN_UI_STATE_MAX_ENTRIES,
    GenUiError,
    GenUiReference,
)

_LOCK = threading.RLock()


def _serialize(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise GenUiError("Gen UI 状态必须是 JSON 值") from exc


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def validate_widget_state(state: Any) -> dict[str, Any]:
    """Normalize and bound one ``{modelContent, privateContent}`` snapshot."""

    if not isinstance(state, dict):
        raise GenUiError("Gen UI 状态必须是对象")
    unknown = set(state) - {"modelContent", "privateContent"}
    if unknown:
        raise GenUiError(f"Gen UI 状态包含未知字段：{', '.join(sorted(unknown))}")
    normalized = {
        "modelContent": state.get("modelContent"),
        "privateContent": state.get("privateContent"),
    }
    if _utf8_bytes(_serialize(normalized)) > GEN_UI_STATE_MAX_BYTES:
        raise GenUiError("Gen UI 状态超过 16 KiB 限制")
    return normalized


@dataclass(frozen=True)
class GenUiStateEntry:
    path: str
    model_content: Any
    private_content: Any
    updated_at: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "modelContent": self.model_content,
            "privateContent": self.private_content,
            "updated_at": self.updated_at,
        }


def scope_key(
    workspace_path: str,
    workspace_identity: str | None = None,
    session_id: str = "",
) -> str:
    """Stable scope identity: workspace identity outranks the path spelling."""

    identity = (workspace_identity or "").strip() or (workspace_path or "").strip()
    return json.dumps([identity, session_id], ensure_ascii=False, separators=(",", ":"))


class GenUiStateStore:
    """One JSON file per (workspace, session) scope below ``DATA_ROOT``."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self._root = Path(root) if root is not None else None

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        # Imported lazily so a launcher/test that changes DATA_ROOT is observed.
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT).expanduser() / "gen-ui-state"

    def _file(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> Path:
        key = scope_key(workspace_path, workspace_identity, session_id)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.root / f"{digest}.json"

    def _load(self, file: Path) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for path, value in entries.items():
            if not isinstance(path, str) or not isinstance(value, dict):
                continue
            try:
                state = validate_widget_state(
                    {
                        "modelContent": value.get("modelContent"),
                        "privateContent": value.get("privateContent"),
                    }
                )
            except GenUiError:
                continue
            cleaned[path] = {
                **state,
                "updated_at": float(value.get("updated_at") or 0),
            }
        return cleaned

    def _save(self, file: Path, entries: dict[str, dict[str, Any]]) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False)
        tmp = file.with_suffix(file.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, file)

    def get(
        self,
        workspace_path: str,
        session_id: str,
        path: str,
        workspace_identity: str | None = None,
    ) -> dict[str, Any] | None:
        with _LOCK:
            entries = self._load(self._file(workspace_path, session_id, workspace_identity))
            value = entries.get(path)
            if value is None:
                return None
            return {
                "modelContent": value.get("modelContent"),
                "privateContent": value.get("privateContent"),
                "updated_at": value.get("updated_at", 0),
            }

    def set(
        self,
        workspace_path: str,
        session_id: str,
        path: str,
        state: Any,
        workspace_identity: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise GenUiError("Gen UI 状态缺少页面路径")
        normalized = validate_widget_state(state)
        file = self._file(workspace_path, session_id, workspace_identity)
        with _LOCK:
            entries = self._load(file)
            if path not in entries and len(entries) >= GEN_UI_STATE_MAX_ENTRIES:
                raise GenUiError("Gen UI 状态条目超过 100 条限制")
            import time

            entries[path] = {**normalized, "updated_at": time.time()}
            self._save(file, entries)
        return normalized

    def list(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> list[dict[str, Any]]:
        with _LOCK:
            entries = self._load(self._file(workspace_path, session_id, workspace_identity))
        return [
            GenUiStateEntry(
                path=path,
                model_content=value.get("modelContent"),
                private_content=value.get("privateContent"),
                updated_at=value.get("updated_at", 0),
            ).as_dict()
            for path, value in sorted(entries.items())
        ]

    def model_context(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> list[dict[str, Any]]:
        """The bounded ``[{path, state: modelContent}]`` snapshot for a turn."""

        selected: list[dict[str, Any]] = []
        for entry in self.list(workspace_path, session_id, workspace_identity):
            if entry.get("modelContent") is None:
                continue
            next_entry = {"path": entry["path"], "state": entry["modelContent"]}
            if _utf8_bytes(_serialize([*selected, next_entry])) > GEN_UI_CONTEXT_MAX_BYTES:
                break
            if _utf8_bytes(_serialize(next_entry["state"])) > GEN_UI_STATE_MAX_BYTES:
                continue
            selected.append(next_entry)
            if len(selected) >= GEN_UI_STATE_MAX_ENTRIES:
                break
        return selected

    def delete_scope(
        self,
        workspace_path: str,
        session_id: str,
        workspace_identity: str | None = None,
    ) -> None:
        """Test/cleanup hook; production never deletes a user's page state."""

        with _LOCK:
            file = self._file(workspace_path, session_id, workspace_identity)
            try:
                file.unlink()
            except OSError:
                pass


def reference_path(reference: GenUiReference | str) -> str:
    return reference.path if isinstance(reference, GenUiReference) else reference
