"""Persisted, searchable MCP tool catalog (ZCode ``tool-catalog-cache``).

The manager already owns live tool discovery, but two product behaviours need a
catalog that survives a single connection:

* a server that is reconnecting keeps advertising its last-known tools instead
  of flapping to zero between attempts;
* the settings/agent surface can search tools by name or description without
  walking every server, and ``alwaysLoad`` tools are always projected.

This module is deliberately pure over a manager ``status()`` snapshot plus one
JSON file below ``DATA_ROOT``. It never starts or stops a server, never reads
credentials, and every read is total so a corrupt cache degrades to an empty
catalog.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "MCP_TOOL_CATALOG_FILENAME",
    "ToolCatalogStore",
    "build_tool_catalog",
    "diff_tool_catalog",
    "search_tool_catalog",
]

MCP_TOOL_CATALOG_FILENAME = "mcp-tool-catalog.json"
_MAX_QUERY = 200


def _server_rows(server: Mapping[str, Any]) -> list[dict[str, Any]]:
    name = str(server.get("name") or "")
    if not name:
        return []
    config = server.get("config") if isinstance(server.get("config"), Mapping) else {}
    always_load = bool(server.get("always_load", config.get("always_load", False)))
    details = server.get("tool_details")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(details, list):
        for item in details:
            if not isinstance(item, Mapping):
                continue
            tool = str(item.get("name") or "")
            if not tool:
                continue
            seen.add(tool)
            rows.append({
                "server": name,
                "name": tool,
                "qualified_name": str(item.get("qualified_name") or f"mcp__{name}__{tool}"),
                "description": str(item.get("description") or "")[:500],
                "read_only": bool(item.get("read_only", False)),
                "always_load": always_load or bool(item.get("always_load", False)),
                "source": "live",
                "state": str(server.get("state") or ""),
            })
    # Fall back to the client's persisted catalog while the server reconnects.
    cached = server.get("cached_tools")
    if isinstance(cached, list):
        for tool_name in cached:
            if not isinstance(tool_name, str) or not tool_name or tool_name in seen:
                continue
            rows.append({
                "server": name,
                "name": tool_name,
                "qualified_name": f"mcp__{name}__{tool_name}",
                "description": "",
                "read_only": False,
                "always_load": always_load,
                "source": "cache",
                "state": str(server.get("state") or ""),
            })
    return rows


def build_tool_catalog(status: Mapping[str, Any] | None) -> dict[str, Any]:
    """Project a manager status snapshot into one flat, JSON-safe catalog."""
    servers = status.get("servers") if isinstance(status, Mapping) else None
    rows: list[dict[str, Any]] = []
    for server in servers if isinstance(servers, list) else []:
        if isinstance(server, Mapping):
            rows.extend(_server_rows(server))
    rows.sort(key=lambda row: (row["server"].casefold(), row["name"].casefold()))
    return {
        "format": "atlas-mcp-tool-catalog",
        "version": 1,
        "generatedAt": datetime.now(UTC).isoformat(),
        "tools": rows,
        "counts": {
            "tools": len(rows),
            "live": sum(1 for row in rows if row["source"] == "live"),
            "cached": sum(1 for row in rows if row["source"] == "cache"),
            "always_load": sum(1 for row in rows if row["always_load"]),
            "servers": len({row["server"] for row in rows}),
        },
    }


def search_tool_catalog(
    catalog: Mapping[str, Any],
    query: str,
    *,
    always_load_only: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Case-insensitive substring search over qualified name and description."""
    text = str(query or "").strip().casefold()[:_MAX_QUERY]
    if not text:
        return []
    rows = catalog.get("tools") if isinstance(catalog, Mapping) else None
    matches: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        if always_load_only and not row.get("always_load"):
            continue
        haystack = f"{row.get('qualified_name', '')} {row.get('name', '')} {row.get('description', '')}".casefold()
        if text in haystack:
            matches.append(dict(row))
            if len(matches) >= max(1, min(int(limit), 200)):
                break
    return matches


def _key(row: Mapping[str, Any]) -> str:
    return str(row.get("qualified_name") or f"{row.get('server')}__{row.get('name')}")


def diff_tool_catalog(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any],
) -> dict[str, Any]:
    """Announcement payload for ``notifications/tools/list_changed`` observers."""
    before = {_key(row): row for row in (previous or {}).get("tools", []) if isinstance(row, Mapping)} if isinstance(previous, Mapping) else {}
    after = {_key(row): row for row in current.get("tools", []) if isinstance(row, Mapping)}
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(
        name for name in set(before) & set(after)
        if before[name].get("description") != after[name].get("description")
        or before[name].get("always_load") != after[name].get("always_load")
        or before[name].get("source") != after[name].get("source")
    )
    return {
        "changed": bool(added or removed or changed),
        "added": added,
        "removed": removed,
        "changedTools": changed,
        "announcedAt": datetime.now(UTC).isoformat(),
    }


class ToolCatalogStore:
    """One atomically written catalog file used across reconnects/restarts."""

    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self._root = Path(root) if root is not None else None

    @property
    def path(self) -> Path:
        if self._root is not None:
            return self._root / MCP_TOOL_CATALOG_FILENAME
        from atlas.config import DATA_ROOT

        return Path(DATA_ROOT).expanduser() / MCP_TOOL_CATALOG_FILENAME

    def load(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("format") != "atlas-mcp-tool-catalog":
            return None
        if not isinstance(raw.get("tools"), list):
            return None
        return raw

    def save(self, catalog: Mapping[str, Any]) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        handle, temporary = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp",
        )
        temp_path = Path(temporary)
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, path)
        finally:
            try:
                temp_path.unlink()
            except OSError:
                pass

    def refresh(
        self,
        status: Mapping[str, Any] | None,
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Build the current catalog, announce the diff, and optionally persist."""
        previous = self.load()
        catalog = build_tool_catalog(status)
        announcement = diff_tool_catalog(previous, catalog)
        if persist:
            try:
                self.save(catalog)
            except OSError:
                pass
        return {"catalog": catalog, "announcement": announcement}