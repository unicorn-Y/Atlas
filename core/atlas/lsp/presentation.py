"""Bounded, workspace-aware presentation for LSP definition/reference results.

LSP servers may answer with ``Location`` or ``LocationLink`` values and can return
large reference sets. Keep protocol normalization and display limits in the LSP
package so tool/API consumers can share one result policy.
"""
from __future__ import annotations

import ntpath
import posixpath
from typing import Any
from urllib.parse import unquote, urlsplit

DEFAULT_MAX_LOCATIONS = 100
DEFAULT_MAX_RESULT_CHARS = 16_000


def present_locations(
    result: Any,
    workspace: str,
    *,
    max_locations: int = DEFAULT_MAX_LOCATIONS,
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS,
) -> dict[str, Any]:
    """Normalize Location/LocationLink payloads into a bounded, readable result.

    Coordinates in the structured result and rendered text are one-based for user
    display. ``uri`` retains the original protocol URI; ``path`` is workspace-relative
    when the target belongs to the workspace, otherwise a decoded absolute path.
    """
    if not isinstance(max_locations, int) or max_locations < 1:
        raise ValueError("max_locations must be a positive integer")
    if not isinstance(max_result_chars, int) or max_result_chars < 1:
        raise ValueError("max_result_chars must be a positive integer")
    raw = result if isinstance(result, list) else ([] if result is None else [result])
    locations: list[dict[str, Any]] = []
    total = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri")
        range_value = (
            item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
        )
        start = range_value.get("start") if isinstance(range_value, dict) else None
        line, character = _position(start)
        if not isinstance(uri, str) or not uri or line is None or character is None:
            continue
        total += 1
        if len(locations) >= max_locations or len(uri) > 4096:
            continue
        try:
            path = _display_path(uri, workspace)
        except ValueError:
            continue
        locations.append({"uri": uri, "path": path, "line": line + 1, "character": character + 1})

    omitted = total - len(locations)
    lines = [f"{entry['path']}:{entry['line']}:{entry['character']}" for entry in locations]
    if omitted:
        lines.append(f"… {omitted} more locations omitted (limit {max_locations}).")
    rendered = "\n".join(lines) if lines else "No results."
    rendered, was_truncated = _bound(rendered, max_result_chars)
    return {
        "kind": "locations",
        "locations": locations,
        "total": total,
        "omitted": omitted,
        "truncated": was_truncated,
        "text": rendered,
    }


def _position(value: Any) -> tuple[int | None, int | None]:
    if not isinstance(value, dict):
        return None, None
    line, character = value.get("line"), value.get("character")
    if (isinstance(line, bool) or not isinstance(line, int) or line < 0
            or isinstance(character, bool) or not isinstance(character, int) or character < 0):
        return None, None
    return line, character


def _display_path(uri: str, workspace: str) -> str:
    parsed = urlsplit(uri)
    if parsed.scheme.lower() != "file":
        return uri
    target = unquote(parsed.path)
    if len(target) >= 3 and target[0] == "/" and target[2] == ":":
        target = target[1:]
    target_authority = parsed.netloc.casefold()
    root_parsed = urlsplit(workspace)
    if root_parsed.scheme.lower() == "file":
        root = unquote(root_parsed.path)
        root_authority = root_parsed.netloc.casefold()
        if len(root) >= 3 and root[0] == "/" and root[2] == ":":
            root = root[1:]
    else:
        root = workspace.replace("\\", "/")
        root_authority = ""
    windows_paths = bool(ntpath.splitdrive(target)[0] or ntpath.splitdrive(root)[0])
    normalize = ntpath.normcase if windows_paths else posixpath.normcase
    target_norm = normalize(target.replace("/", "\\") if windows_paths else target)
    root_norm = normalize(root.replace("/", "\\") if windows_paths else root)
    try:
        if target_authority == root_authority:
            relative = (
                ntpath.relpath(target_norm, root_norm) if windows_paths
                else posixpath.relpath(target_norm, root_norm)
            )
            if relative == ".":
                return "."
            if relative != ".." and not relative.startswith(("..\\", "../")):
                return relative.replace("\\", "/")
    except (ValueError, OSError):
        pass
    return target.replace("\\", "/") if windows_paths else posixpath.normpath(target)


def _bound(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    marker = f"\n… locations truncated (limit {limit} characters)."
    if len(marker) >= limit:
        return marker[:limit], True
    return value[:limit - len(marker)] + marker, True


__all__ = ["DEFAULT_MAX_LOCATIONS", "DEFAULT_MAX_RESULT_CHARS", "present_locations"]
