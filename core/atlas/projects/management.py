"""Project-management projection (ZCode ``ProjectManagement`` parity).

The project CRUD API already exists; this module answers the management view
questions a desktop list needs without turning the store into a second owner:

* which *device* hosts the project (``local`` or the SSH authority),
* how many conversations are attached and when the last one was active,
* whether the directory is missing on this machine,
* which projects are unused (no conversations) or idle for 90+ days,
* and one sorted row set plus summary counters for the UI.

Everything is pure: the router supplies already-loaded project rows,
association lists and conversation summaries.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

__all__ = ["build_project_management_rows", "project_device", "summarize_management_rows"]

IDLE_DAYS = 90


def _timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # SQLite CURRENT_TIMESTAMP is seconds only when the caller converted it;
        # accept both seconds and milliseconds defensively.
        number = float(value)
        return number / 1000.0 if number > 10_000_000_000 else number
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def project_device(workspace_path: str | None) -> str:
    """Human-readable host identity encoded by the primary root."""
    value = str(workspace_path or "").strip()
    if value.casefold().startswith("ssh://"):
        authority = value[6:].split("/", 1)[0].strip()
        return f"ssh:{authority}" if authority else "ssh"
    return "local"


def _local_directory_exists(workspace_path: str) -> bool:
    try:
        return Path(workspace_path).expanduser().is_dir()
    except (OSError, ValueError, RuntimeError):
        return False


def build_project_management_rows(
    projects: Iterable[Mapping[str, Any]],
    conversations_by_project: Mapping[str, Sequence[str]],
    conversation_summaries: Mapping[str, Mapping[str, Any]],
    *,
    now: float | None = None,
    directory_exists: Callable[[str], bool] = _local_directory_exists,
) -> list[dict[str, Any]]:
    """Build sorted management rows from the store's plain data."""
    import time

    current = time.time() if now is None else float(now)
    rows: list[dict[str, Any]] = []
    for project in projects:
        project_id = str(project.get("project_id") or "")
        if not project_id:
            continue
        workspace = str(project.get("workspace_path") or "")
        conversation_ids = [
            str(item) for item in (conversations_by_project.get(project_id) or []) if str(item)
        ]
        last_active: float | None = None
        for conversation_id in conversation_ids:
            summary = conversation_summaries.get(conversation_id)
            if not isinstance(summary, Mapping):
                continue
            for key in ("updated_at", "last_message_at", "created_at"):
                stamp = _timestamp(summary.get(key))
                if stamp is not None and (last_active is None or stamp > last_active):
                    last_active = stamp
                    break
        if last_active is None:
            last_active = _timestamp(project.get("updated_at"))
        device = project_device(workspace)
        local = device == "local"
        missing_directory = bool(workspace) and local and not directory_exists(workspace)
        idle_days = (
            max(0.0, (current - last_active) / 86400.0) if last_active is not None else None
        )
        rows.append({
            "project_id": project_id,
            "name": str(project.get("name") or project_id),
            "workspace_path": workspace,
            "device": device,
            "status": str(project.get("status") or "active"),
            "pinned": bool(project.get("pinned")),
            "conversation_count": len(conversation_ids),
            "last_active_at": last_active,
            "idle_days": round(idle_days, 1) if idle_days is not None else None,
            "unused": len(conversation_ids) == 0,
            "missing_directory": missing_directory,
            "idle_90d": idle_days is not None and idle_days >= IDLE_DAYS,
        })
    rows.sort(key=lambda row: (
        0 if row["pinned"] else 1,
        -(float(row["last_active_at"]) if row["last_active_at"] is not None else 0.0),
        str(row["name"]).casefold(),
    ))
    return rows


def summarize_management_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Counters shown above the management table."""
    return {
        "total": len(rows),
        "active": sum(1 for row in rows if row.get("status") == "active"),
        "archived": sum(1 for row in rows if row.get("status") == "archived"),
        "unused": sum(1 for row in rows if row.get("unused")),
        "missing_directory": sum(1 for row in rows if row.get("missing_directory")),
        "idle_90d": sum(1 for row in rows if row.get("idle_90d")),
        "pinned": sum(1 for row in rows if row.get("pinned")),
    }