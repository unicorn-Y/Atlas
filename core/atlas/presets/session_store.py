"""Durable session presets previously persisted inline by ``u4_router``.

A session preset is the user's saved starting point — workspace, model,
reasoning effort, environment and skills — *not* an Agent capability set. It
shares the ``u4-data.json`` document with the U4 settings and proposal features,
so this module reads and rewrites only the ``presets`` key and leaves every
other key untouched.

The HTTP surface in :mod:`atlas.api.u4_router` is now a thin delegation to this
module; the validation and persistence used to live in the router itself, which
meant two copies of the "what is a legal preset" rules.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PRESET_FIELDS = ("label", "workspace", "model", "reasoning_effort", "env", "skills")


def _default_path() -> Path:
    from atlas.config import get_config

    return Path(get_config().db_path).parent / "u4-data.json"


def _read_document(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_document(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def normalize_session_preset(body: Any, *, preset_id: str | None = None) -> dict[str, Any]:
    """Validate one session-preset payload; raise ``ValueError`` with the user-facing reason."""
    if not isinstance(body, dict):
        raise ValueError("预设格式无效")
    label = str(body.get("label") or "").strip()
    if not label:
        raise ValueError("预设名称不能为空")
    preset = {key: body.get(key) for key in _PRESET_FIELDS}
    workspace = str(preset.get("workspace") or "").strip()
    if workspace:
        if not Path(workspace).is_absolute():
            raise ValueError(f"工作目录必须是绝对路径：{workspace}")
        if not Path(workspace).is_dir():
            raise ValueError(f"工作目录不存在：{workspace}")
    preset["workspace"] = workspace
    preset.update({
        "id": str(preset_id or body.get("id") or uuid.uuid4().hex),
        "updated_at": datetime.now(UTC).isoformat(),
    })
    return preset


def list_session_presets(path: Path | None = None) -> list[dict[str, Any]]:
    document = _read_document(path or _default_path())
    rows = document.get("presets", [])
    return [row for row in rows if isinstance(row, dict)]


def put_session_preset(body: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Create or replace one preset by id; returns the stored record."""
    preset = normalize_session_preset(body)
    target = path or _default_path()
    document = _read_document(target)
    presets = [row for row in document.get("presets", []) if isinstance(row, dict)]
    document["presets"] = [row for row in presets if row.get("id") != preset["id"]] + [preset]
    _write_document(target, document)
    return preset


def delete_session_preset(preset_id: str, path: Path | None = None) -> dict[str, bool]:
    target = path or _default_path()
    document = _read_document(target)
    document["presets"] = [
        row for row in document.get("presets", [])
        if isinstance(row, dict) and row.get("id") != preset_id
    ]
    _write_document(target, document)
    return {"deleted": True}


__all__ = [
    "delete_session_preset",
    "list_session_presets",
    "normalize_session_preset",
    "put_session_preset",
]
