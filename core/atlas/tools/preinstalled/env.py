"""PATH injection helpers for managed preinstalled tools.

Agent subprocesses inherit Atlas's environment. These helpers prepend the
``bin`` directories of currently installed tools (derived from each tool's
``current.json`` + ``manifest.json``) without reading or trusting arbitrary
paths from the environment.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

__all__ = [
    "agent_environment",
    "agent_path_injection",
    "agent_path_value",
    "installed_path_entries",
]


def _data_root(data_root: str | os.PathLike[str] | None = None) -> Path:
    if data_root is not None:
        return Path(data_root).expanduser().resolve()
    configured = os.environ.get("ATLAS_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    from atlas.config import DATA_ROOT

    return DATA_ROOT


def _safe_child(root: Path, relative: str) -> Path | None:
    text = str(relative or "").replace("\\", "/")
    if text in {"", "."}:
        return root
    candidate = (root / text).resolve(strict=False)
    try:
        common = os.path.commonpath([str(root.resolve()), str(candidate)])
    except ValueError:
        return None
    if os.path.normcase(common) != os.path.normcase(str(root.resolve())):
        return None
    return candidate


def _manifest_entries(tool_dir: Path) -> list[str]:
    try:
        current = json.loads((tool_dir / "current.json").read_text(encoding="utf-8"))
        version = str(current.get("version") or "")
        if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,63}", version):
            return []
        manifest = json.loads((tool_dir / version / "manifest.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError, AttributeError):
        return []
    if manifest.get("name") != tool_dir.name or manifest.get("version") != version:
        return []
    install_dir = tool_dir / version
    entries: list[str] = []
    raw_entries = manifest.get("path_entries")
    for relative in raw_entries if isinstance(raw_entries, list) else []:
        candidate = _safe_child(install_dir, str(relative))
        if candidate is not None and candidate.is_dir():
            entries.append(str(candidate))
    return entries


def _manager_entries(value: Any) -> list[str] | None:
    """Accept a :class:`PreinstalledToolsManager` where a data path is expected."""
    method = getattr(value, "path_entries", None)
    if not callable(method):
        return None
    try:
        mapping = method()
    except (OSError, RuntimeError, ValueError):
        return None
    if not isinstance(mapping, dict):
        return None
    entries: list[str] = []
    for values in mapping.values():
        if isinstance(values, (list, tuple)):
            entries.extend(str(item) for item in values)
    return entries


def installed_path_entries(
    data_root: str | os.PathLike[str] | Any | None = None,
) -> list[str]:
    """Return PATH entries for every valid active installation, sorted by tool."""
    managed = _manager_entries(data_root)
    if managed is not None:
        return managed
    root = _data_root(data_root) / "tools" / "preinstalled"
    if not root.is_dir():
        return []
    entries: list[str] = []
    seen: set[str] = set()
    for tool_dir in sorted(root.iterdir(), key=lambda item: item.name.lower()):
        if not tool_dir.is_dir() or tool_dir.is_symlink() or tool_dir.name.startswith("."):
            continue
        for entry in _manifest_entries(tool_dir):
            key = os.path.normcase(entry)
            if key not in seen:
                seen.add(key)
                entries.append(entry)
    return entries


def _dedupe_path(value: str) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for part in value.split(os.pathsep):
        if not part:
            continue
        key = os.path.normcase(os.path.normpath(part))
        if key in seen:
            continue
        seen.add(key)
        parts.append(part)
    return os.pathsep.join(parts)


def agent_path_value(
    base_path: str | None = None,
    *,
    data_root: str | os.PathLike[str] | None = None,
) -> str:
    """Prepend managed tool directories to *base_path* (defaults to ``PATH``)."""
    base = os.environ.get("PATH", "") if base_path is None else base_path
    entries = installed_path_entries(data_root)
    if not entries:
        return base
    return _dedupe_path(os.pathsep.join([*entries, base]) if base else os.pathsep.join(entries))


def agent_path_injection(
    *,
    data_root: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Return ``{"entries": [...], "path": ...}`` for diagnostics/UI."""
    entries = installed_path_entries(data_root)
    return {
        "entries": entries,
        "path": agent_path_value(data_root=data_root) if entries else "",
    }


def agent_environment(
    base_path: str | None = None,
    *,
    data_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Environment overrides that expose installed tools to agent subprocesses."""
    entries = installed_path_entries(data_root)
    if not entries:
        return {}
    env = {"PATH": agent_path_value(base_path, data_root=data_root)}
    managed_root = getattr(data_root, "root_dir", None)
    env["ATLAS_PREINSTALLED_TOOLS"] = str(
        managed_root
        if managed_root is not None
        else _data_root(data_root) / "tools" / "preinstalled"
    )
    return env
