"""``.worktreeinclude``: the gitignored files a new worktree must still receive.

A worktree is created by ``git worktree add``, which materializes tracked files only.  Local
environment files (``.env``, a development certificate, a signed device token) are normally
ignored by ``.gitignore`` and therefore missing in every fresh checkout, so an agent that runs
inside one starts against a broken environment.  ``.worktreeinclude`` lists those paths, one
relative path per line; blank lines and lines starting with ``#`` are ignored.

Safety rules, all fail-closed:

* an entry is always interpreted relative to the source root.  Absolute paths, Windows drive
  letters, UNC paths and ``..`` components are rejected before any filesystem call;
* both endpoints are resolved and must remain inside their own root, so a symlink planted in
  the source tree cannot redirect the copy outside it, and a symlink inside the destination
  cannot redirect the write outside the checkout;
* a directory is symlinked so the worktree shares the live copy instead of duplicating it; where
  the platform cannot create a symlink (Windows without Developer Mode) a real copy is made;
* an entry whose destination already exists is skipped and never overwritten, and an entry that
  does not exist in the source is recorded as missing rather than raised.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "INCLUDE_FILE_NAME",
    "IncludeCopyResult",
    "copy_worktree_includes",
    "include_entries",
]

log = logging.getLogger(__name__)

INCLUDE_FILE_NAME = ".worktreeinclude"

_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class IncludeCopyResult:
    """What :func:`copy_worktree_includes` did with each listed entry.

    Entries are the relative strings exactly as written in ``.worktreeinclude``.  ``rejected``
    pairs an entry with the reason it was refused; ``missing`` records entries absent at the
    source (never an error: a developer may delete a local certificate).
    """

    copied: tuple[str, ...] = ()
    symlinked: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    rejected: tuple[tuple[str, str], ...] = ()

    @property
    def total(self) -> int:
        """Number of entries the caller asked about (including rejected and missing ones)."""
        return len(self.copied) + len(self.symlinked) + len(self.skipped) + len(self.missing) + len(
            self.rejected
        )


def include_entries(source_root: str | Path) -> tuple[str, ...]:
    """Non-blank, non-comment entries of ``<source_root>/.worktreeinclude``.

    Read as ``utf-8-sig``: a Notepad BOM would otherwise glue itself to the first entry and a
    non-UTF-8 locale would either raise or mojibake a valid list.  An absent file yields ``()``.
    """
    path = Path(source_root) / INCLUDE_FILE_NAME
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        return ()
    entries: list[str] = []
    for line in text.splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#"):
            entries.append(entry)
    return tuple(entries)


def _entry_rejection(entry: str) -> str | None:
    """Why *entry* may not be treated as a relative path under the source root, or None."""
    if not entry:
        return "empty entry"
    if "\x00" in entry:
        return "NUL byte in entry"
    if (
        Path(entry).is_absolute()
        or _WINDOWS_ABSOLUTE.match(entry)
        or entry.startswith(("/", "\\"))
    ):
        return "absolute path"
    parts = [part for part in entry.replace("\\", "/").split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return "parent-directory traversal"
    if not parts:
        return "entry resolves to the root itself"
    return None


def _within(candidate: Path, root: Path) -> bool:
    return candidate == root or candidate.is_relative_to(root)


def _symlink_directory(source: Path, destination: Path) -> bool:
    """Create *destination* as a symlink to *source*; on Windows fall back to a real copy.

    Returns True for a symlink, False for the copied fallback.  A non-Windows symlink failure
    propagates: silently duplicating a directory there would hide a filesystem problem.
    """
    try:
        os.symlink(source, destination, target_is_directory=True)
        return True
    except (OSError, NotImplementedError) as exc:
        if sys.platform != "win32":
            raise
        log.info("worktree include symlink failed (%s); copying %s instead", exc, source)
        shutil.copytree(source, destination, symlinks=True)
        return False


def copy_worktree_includes(
    source_root: str | Path,
    worktree_root: str | Path,
    names: tuple[str, ...] | list[str] | None = None,
) -> IncludeCopyResult:
    """Copy or link every ``.worktreeinclude`` entry into a freshly created worktree.

    *names* overrides the file contents (useful for callers that already parsed the list).
    Raises when the source or destination root is not a directory; per-entry problems are
    reported in the result instead of raised.
    """
    source = Path(source_root).expanduser().resolve()
    target = Path(worktree_root).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"source root is not a directory: {source}")
    if not target.is_dir():
        raise ValueError(f"worktree root is not a directory: {target}")
    entries = tuple(names) if names is not None else include_entries(source)
    copied: list[str] = []
    symlinked: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []
    rejected: list[tuple[str, str]] = []

    for entry in entries:
        rejection = _entry_rejection(entry)
        if rejection is not None:
            rejected.append((entry, rejection))
            continue
        source_path = source / entry
        destination = target / entry
        try:
            source_resolved = source_path.resolve(strict=False)
            destination_resolved = destination.resolve(strict=False)
        except (OSError, ValueError) as exc:
            rejected.append((entry, f"unresolvable path: {exc}"))
            continue
        if not _within(source_resolved, source):
            rejected.append((entry, "resolves outside the source root"))
            continue
        if not _within(destination_resolved, target):
            rejected.append((entry, "resolves outside the worktree root"))
            continue
        try:
            source_is_dir = source_resolved.is_dir()
            source_is_file = source_resolved.is_file()
        except OSError as exc:
            rejected.append((entry, f"unreadable source: {exc}"))
            continue
        if not source_is_dir and not source_is_file:
            missing.append(entry)
            continue
        if destination.exists() or destination.is_symlink():
            skipped.append(entry)
            continue
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source_is_file:
                shutil.copy2(source_resolved, destination)
                copied.append(entry)
            elif _symlink_directory(source_resolved, destination):
                symlinked.append(entry)
            else:
                copied.append(entry)
        except OSError as exc:
            log.warning("could not place worktree include %s: %s", entry, exc)
            rejected.append((entry, f"copy failed: {exc}"))

    return IncludeCopyResult(
        copied=tuple(copied),
        symlinked=tuple(symlinked),
        skipped=tuple(skipped),
        missing=tuple(missing),
        rejected=tuple(rejected),
    )
