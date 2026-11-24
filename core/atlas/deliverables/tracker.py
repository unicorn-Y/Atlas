"""Notice files reported by tool results and index them as deliverables.

The tracker is deliberately forgiving: observing a tool result must never
break the agent loop, so malformed values are skipped and unexpected storage
failures yield ``[]``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from atlas.deliverables.registry import (
    DeliverableError,
    DeliverableRegistry,
    get_registry,
)

_ARGUMENT_PATH_KEYS = frozenset(
    {
        "path",
        "file_path",
        "filepath",
        "files",
        "paths",
        "target",
        "destination",
        "output_path",
        "artifact_paths",
    }
)
_RESULT_PATH_KEYS = frozenset(
    {
        "path",
        "file_path",
        "files",
        "created",
        "modified",
        "artifacts",
        "output_path",
        "deliverables",
    }
)
_RESULT_TEXT_KEYS = ("text", "output", "stdout", "stderr", "content", "message", "result")
_MAX_CANDIDATES = 50


def _flatten(value: Any, depth: int = 0) -> list[str]:
    """Flatten strings out of a path-ish value, preferring explicit path keys."""
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        for key in ("path", "file_path", "filepath"):
            nested = value.get(key)
            if isinstance(nested, str):
                return [nested]
        flattened: list[str] = []
        for nested in value.values():
            flattened.extend(_flatten(nested, depth + 1))
        return flattened
    if isinstance(value, (list, tuple, set, frozenset)):
        flattened = []
        for item in value:
            flattened.extend(_flatten(item, depth + 1))
        return flattened
    return []


def _text_blocks(value: Any, depth: int = 0) -> list[str]:
    """Flatten text blocks (plain strings or ``{"text": ...}`` content items)."""
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        text = value.get("text")
        return [text] if isinstance(text, str) else []
    if isinstance(value, (list, tuple)):
        blocks: list[str] = []
        for item in value:
            blocks.extend(_text_blocks(item, depth + 1))
        return blocks
    return []


def _line_candidates(line: str) -> list[str]:
    """Return path-looking strings from one result text line."""
    text = line.strip().strip("\"'`").strip()
    if not text or len(text) > 1000:
        return []
    if text.startswith(("- ", "* ", "+ ")):
        text = text[2:].strip()
    if not text or text.startswith("|"):
        return []
    candidates = [text]
    if " " in text:
        tail = text.rsplit(" ", 1)[-1].strip("\"'`")
        if tail and tail != text:
            candidates.append(tail)
    return candidates


def _collect_candidates(arguments: Any, result: Any, root: Path | None) -> list[Path]:
    """Extract bounded, existing, non-directory files from arguments and a result."""
    raw: list[str] = []

    def add(value: Any) -> None:
        if len(raw) >= _MAX_CANDIDATES:
            return
        for text in _flatten(value):
            if len(raw) >= _MAX_CANDIDATES:
                return
            stripped = text.strip()
            if stripped:
                raw.append(stripped)

    if isinstance(arguments, dict):
        for key, value in arguments.items():
            if isinstance(key, str) and key.lower() in _ARGUMENT_PATH_KEYS:
                add(value)

    sources: list[dict[str, Any]] = []
    if isinstance(result, dict):
        sources.append(result)
        data = result.get("data")
        if isinstance(data, dict):
            sources.append(data)
    for source in sources:
        for key, value in source.items():
            if isinstance(key, str) and key.lower() in _RESULT_PATH_KEYS:
                add(value)

    if root is not None:
        text_values: list[Any] = [result] if isinstance(result, str) else []
        for source in sources:
            for key in _RESULT_TEXT_KEYS:
                text_values.append(source.get(key))
        for value in text_values:
            for block in _text_blocks(value):
                for line in block.splitlines():
                    for candidate in _line_candidates(line):
                        add(candidate)

    resolved_paths: list[Path] = []
    seen: set[str] = set()
    for text in raw:
        try:
            candidate = Path(text).expanduser()
            if not candidate.is_absolute():
                if root is None:
                    continue
                candidate = root / candidate
            resolved = candidate.resolve(strict=False)
            if root is not None and not resolved.is_relative_to(root):
                continue
            if not resolved.is_file():
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        resolved_paths.append(resolved)
    return resolved_paths


class WorkspaceChangeTracker:
    """Registers non-directory files mentioned by successful tool results."""

    def __init__(self, registry: DeliverableRegistry | None = None) -> None:
        self._registry = registry if registry is not None else get_registry()

    def observe_tool_result(
        self,
        conversation_id: str,
        run_id: str,
        tool_name: str,
        arguments: Any,
        result: Any,
        *,
        workspace: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        """Index files a tool reported creating or modifying; never raises."""
        try:
            root: Path | None = None
            if workspace is not None and str(workspace).strip():
                root = Path(str(workspace)).expanduser().resolve(strict=False)
            registered: list[dict[str, Any]] = []
            for target in _collect_candidates(arguments, result, root):
                try:
                    record = self._registry.register(
                        conversation_id,
                        str(target),
                        run_id=run_id,
                        source_tool=tool_name,
                        presented=False,
                        workspace=str(root) if root is not None else None,
                    )
                except DeliverableError:
                    continue
                registered.append(record)
            return registered
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            sqlite3.Error,
            DeliverableError,
        ):
            return []
