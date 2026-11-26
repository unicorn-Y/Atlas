"""Append-only meeting transcript storage.

Every line is one JSON object::

    {"ts": 1700000000.0, "speaker": "Alice", "text": "...", "final": true}

Appends are single ``write`` calls on an ``O_APPEND`` handle, so concurrent
writers cannot interleave halves of a line.  Readers skip malformed or partial
lines (a crash mid-append) instead of failing the whole transcript, and support
incremental reads by line number so a polling caller never re-reads everything.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def append_line(
    path: str | Path,
    *,
    speaker: str,
    text: str,
    final: bool = True,
    ts: float | None = None,
) -> dict[str, Any]:
    """Append one transcript line; returns the stored record."""
    body = " ".join(str(text or "").split())
    record = {
        "ts": time.time() if ts is None else float(ts),
        "speaker": str(speaker or ""),
        "text": body,
        "final": bool(final),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    descriptor = os.open(target, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return record


def _parse_lines(raw: str) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            logger.debug("skipping malformed transcript line")
            continue
        if isinstance(value, dict):
            lines.append(value)
    return lines


def count_lines(path: str | Path) -> int:
    """Number of non-empty transcript lines (0 when the file is missing)."""
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return len([line for line in raw.splitlines() if line.strip()])


def read_lines(
    path: str | Path,
    *,
    since_line: int = 0,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Read ``[since_line, since_line + max_lines)`` of the transcript.

    Returns ``{"lines", "next_line", "total_lines", "path"}``.  ``next_line`` is
    the offset for the next incremental call.  Line numbers count every
    non-empty physical line; malformed lines inside the window are skipped but
    still consume an offset, so repeated calls stay aligned.
    """
    target = Path(path)
    start = max(0, int(since_line))
    limit = max(1, int(max_lines))
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raw = ""
    raw_lines = [line.strip() for line in raw.splitlines() if line.strip()]
    total_raw = len(raw_lines)
    selected: list[dict[str, Any]] = []
    for line in raw_lines[start : start + limit]:
        try:
            value = json.loads(line)
        except ValueError:
            logger.debug("skipping malformed transcript line")
            continue
        if isinstance(value, dict):
            selected.append(value)
    return {
        "lines": selected,
        "next_line": min(start + limit, total_raw),
        "total_lines": total_raw,
        "path": str(target),
    }


__all__ = ["append_line", "count_lines", "read_lines"]
