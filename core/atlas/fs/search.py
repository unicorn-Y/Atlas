"""Bounded, ignore-aware text search (DSH ``tool-fs-search`` policy).

This is the one text-search implementation behind ``local_file action=search``
and the K-suite ``search_files`` tool alias.  It keeps the historical result
shape while adding the properties the old walk lacked:

* **bounded results** — ``max_results`` matches, with ``overflow`` reported
  instead of silently claiming a complete result;
* **bounded work** — a monotonic deadline, a scanned-file cap and a per-file
  byte cap (a giant log cannot occupy a whole tool call);
* **ignore rules** — VCS metadata and dependency trees (``.git``,
  ``node_modules``, ``__pycache__``…) are pruned during the walk, and binary
  files (NUL byte in the sample) are skipped and counted;
* **cooperative cancellation** — a caller-supplied predicate stops the walk
  between files and every 1024 visited lines.

A timeout with zero matches is an error (an incomplete search must not look
like a clean negative); a timeout or overflow with collected matches is a
partial result with explicit flags.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_IGNORED_DIRECTORIES",
    "MAX_FILE_BYTES",
    "MAX_RESULTS",
    "MAX_SCANNED_FILES",
    "SearchCancelledError",
    "search_files",
]

MAX_RESULTS = 2000
MAX_SCANNED_FILES = 50_000
MAX_FILE_BYTES = 4 * 1024 * 1024
_BINARY_SAMPLE_BYTES = 8192

#: Directory names pruned during traversal.  A root that *is* one of these is
#: still searched: the caller explicitly asked for it.
DEFAULT_IGNORED_DIRECTORIES = frozenset({
    ".git", ".hg", ".svn", ".bzr", ".jj", ".sl",
    "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", ".venv", "venv",
})


class SearchCancelledError(Exception):
    """Raised when a running Atlas search is cancelled by its owning run."""


def _iter_files(
    root: Path,
    ignored: frozenset[str],
    skipped: dict[str, int],
) -> Iterator[Path]:
    if root.is_file():
        yield root
        return

    def onerror(exc: OSError) -> None:
        skipped["unreadable_directories"] = skipped.get("unreadable_directories", 0) + 1

    for directory, dirnames, names in os.walk(root, onerror=onerror, followlinks=False):
        kept: list[str] = []
        for name in dirnames:
            if name in ignored:
                skipped["ignored_directories"] = skipped.get("ignored_directories", 0) + 1
                continue
            if (Path(directory) / name).is_symlink():
                skipped["ignored_directories"] = skipped.get("ignored_directories", 0) + 1
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in names:
            yield Path(directory) / name


def search_files(
    path: str | Path,
    query: str,
    *,
    timeout_seconds: float = 20.0,
    max_results: int = MAX_RESULTS,
    encoding: str = "utf-8",
    cancel_check: Callable[[], bool] | None = None,
    ignored_directories: frozenset[str] | None = None,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_scanned_files: int = MAX_SCANNED_FILES,
) -> dict[str, Any]:
    """Search text files for a literal query with bounded time, work and results.

    :param path: file or directory root to search.
    :param query: literal (case-sensitive) needle.
    :param timeout_seconds: wall-clock budget; ``0`` means "check once per file".
    :param max_results: hard cap on returned matches.
    :param encoding: text codec for candidate files (undecodable files are skipped).
    :param cancel_check: cooperative cancellation predicate.
    :param ignored_directories: directory names to prune (defaults to the VCS and
        dependency set exported as :data:`DEFAULT_IGNORED_DIRECTORIES`).
    :param max_file_bytes: files larger than this are skipped and counted.
    :param max_scanned_files: filesystem entries inspected before stopping.
    :returns: ``{"path", "matches", "partial", "timed_out", "overflow", …counters}``.
    :raises TimeoutError: the deadline passed before any match was found.
    :raises SearchCancelledError: ``cancel_check`` asked to stop.
    """
    root = Path(path)
    if timeout_seconds < 0 or max_results < 1:
        raise ValueError("timeout_seconds must be non-negative and max_results must be positive")
    if max_file_bytes < 1 or max_scanned_files < 1:
        raise ValueError("max_file_bytes and max_scanned_files must be positive")
    ignored = DEFAULT_IGNORED_DIRECTORIES if ignored_directories is None else ignored_directories
    deadline = time.monotonic() + timeout_seconds
    matches: list[dict[str, Any]] = []
    timed_out = False
    overflow = False
    file_limit = False
    visited_lines = 0
    files_scanned = 0
    skipped: dict[str, int] = {"binary": 0, "large": 0, "undecodable": 0}

    def check_cancelled() -> None:
        if cancel_check is not None and cancel_check():
            raise SearchCancelledError("File search cancelled.")

    for item in _iter_files(root, ignored, skipped):
        check_cancelled()
        if files_scanned >= max_scanned_files:
            file_limit = True
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        files_scanned += 1
        try:
            size = item.stat().st_size
        except OSError:
            skipped["unreadable_directories"] = skipped.get("unreadable_directories", 0) + 1
            continue
        if size > max_file_bytes:
            skipped["large"] = skipped.get("large", 0) + 1
            continue
        try:
            raw = item.read_bytes()
        except OSError:
            skipped["unreadable_directories"] = skipped.get("unreadable_directories", 0) + 1
            continue
        if b"\x00" in raw[:_BINARY_SAMPLE_BYTES]:
            skipped["binary"] += 1
            continue
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            skipped["undecodable"] += 1
            continue
        for number, line in enumerate(text.splitlines(), 1):
            visited_lines += 1
            if visited_lines % 1024 == 0:
                check_cancelled()
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
            if query in line:
                matches.append({"path": str(item), "line": number, "text": line})
                if len(matches) >= max_results:
                    overflow = True
                    break
        if timed_out or overflow:
            break
    if timed_out and not matches:
        raise TimeoutError(f"Search timed out after {timeout_seconds:g}s before finding matches.")
    return {
        "path": str(root),
        "matches": matches,
        # A large or undecodable file was skipped: the result cannot claim to be
        # a clean negative for the whole tree, unlike the deliberate ignore rules.
        "partial": bool(
            timed_out or overflow or file_limit
            or skipped["large"] or skipped["undecodable"]
        ),
        "timed_out": timed_out,
        "overflow": overflow,
        "file_limit": file_limit,
        "files_scanned": files_scanned,
        "lines_scanned": visited_lines,
        "skipped_binary": skipped["binary"],
        "skipped_large": skipped["large"],
        "skipped_undecodable": skipped["undecodable"],
        "skipped_ignored_directories": skipped.get("ignored_directories", 0),
    }
