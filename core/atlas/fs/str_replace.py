"""Structured literal replacement (DSH ``tool-str-replace-editor`` semantics).

One implementation serves both Atlas replacement surfaces:

* ``local_edit`` — a single file, exact ``old_string`` match, unique unless
  ``replace_all`` is set, guarded by the observation policy;
* ``local_edit_batch`` — up to 32 files validated before the first write and
  rolled back from the in-memory originals if a later commit fails.

Line endings and byte-level encoding are handled by
:mod:`atlas.fs.encoding_preserve`: matching runs on LF-normalised text, and the
published bytes restore the file's original codec, BOM and newline style, so an
``old_string`` written with LF matches a CRLF file without rewriting the file's
style and a UTF-16+BOM document stays byte-identical outside the edited region.
A missing or ambiguous match is a typed refusal (``ValueError`` with the same
wording the model saw before) and changes nothing.
"""

from __future__ import annotations

import os
import stat as stat_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.fs.encoding_preserve import (
    DecodedFile,
    UndecodableTextError,
    decode_exact,
    detect_bom,
    encode_exact,
    normalize_to_lf,
)
from atlas.fs.observation_policy import FileVersion, StaleObservationError, file_version
from atlas.fs.patch_engine import atomic_write_file
from atlas.fs.workspace_path import assert_within_workspace

__all__ = [
    "BatchEditOutcome",
    "MAX_BATCH_EDIT_BYTES",
    "MAX_BATCH_EDITS",
    "PendingEdit",
    "ReplaceOutcome",
    "count_occurrences",
    "edit_file",
    "edit_files_batch",
    "read_for_edit",
    "replace_literal",
]

MAX_BATCH_EDITS = 32
MAX_BATCH_EDIT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ReplaceOutcome:
    """Result of one literal replacement."""

    path: str
    replacements: int
    bytes_written: int
    before: str
    after: str
    version: FileVersion


@dataclass(frozen=True)
class PendingEdit:
    """One validated replacement requested by a batch caller."""

    path: Path
    old_string: str
    new_string: str
    replace_all: bool = False
    encoding: str = "utf-8"
    expected: FileVersion | Mapping[str, Any] | None = None


@dataclass(frozen=True)
class BatchEditOutcome:
    """Result of an all-or-nothing multi-file replacement."""

    paths: list[str]
    applied: int

    def as_payload(self) -> dict[str, Any]:
        return {
            "committed": True,
            "applied": self.applied,
            "paths": list(self.paths),
            "atomicity": "all-target-validation plus rollback-on-failure; replacements are sequential",
        }


def count_occurrences(content: str, needle: str) -> int:
    """Non-overlapping occurrence count (``str.count`` semantics)."""
    return content.count(needle)


@dataclass(frozen=True)
class _EditSnapshot:
    path: Path
    raw: bytes
    text: str
    line_endings: str
    mode: int | None
    decoded: DecodedFile


def read_for_edit(path: str | os.PathLike[str], encoding: str) -> _EditSnapshot:
    """Read a file once: raw bytes, LF-normalized text and original style.

    ``encoding`` is a hint used only when the file carries no BOM; a BOM always
    selects the file's own explicit-endian codec.  The snapshot proves that the
    decoded document re-encodes to the exact bytes read, so publication can keep
    every untouched byte.
    """
    target = Path(path)
    raw = target.read_bytes()
    try:
        decoded = decode_exact(raw, encoding=encoding)
    except UndecodableTextError as exc:
        has_bom = detect_bom(raw)[1] is not None
        if b"\x00" in raw and not has_bom and not _is_wide_codec(encoding):
            raise ValueError(f"cannot edit {str(target)!r}: binary file") from exc
        raise ValueError(f"cannot edit {str(target)!r}: {exc}") from exc
    if "\x00" in decoded.text and not decoded.encoding.startswith(("utf-16", "utf-32")):
        raise ValueError(f"cannot edit {str(target)!r}: binary file")
    mode = stat_module.S_IMODE(target.stat().st_mode)
    return _EditSnapshot(
        path=target,
        raw=raw,
        text=decoded.text,
        line_endings=decoded.newline_style,
        mode=mode,
        decoded=decoded,
    )


def _is_wide_codec(encoding: str) -> bool:
    """Whether the caller declared an explicit UTF-16/UTF-32 codec."""
    name = str(encoding or "").strip().lower()
    prefixes = (
        "utf-16", "utf-16le", "utf-16be", "utf-32", "utf-32le", "utf-32be", "utf_16", "utf_32",
    )
    return name.startswith(prefixes)


def _require_version(path: Path, expected: FileVersion | Mapping[str, Any] | None, *, phase: str) -> FileVersion:
    current = file_version(path)
    if expected is not None and current != FileVersion.from_value(expected):
        if phase == "commit":
            raise StaleObservationError(f"File changed before edit commit: {path}")
        raise StaleObservationError(f"File changed since this session observed it: {path}")
    return current


def replace_literal(
    content: str,
    old_string: str,
    new_string: str,
    *,
    replace_all: bool,
    display_path: str,
    batch: bool = False,
) -> tuple[str, int]:
    """Apply one literal replacement to LF-normalized *content*.

    :param batch: select the multi-file wording (``… in file: <path>; set
        replace_all``), preserving each caller's historical diagnostics.
    :raises ValueError: empty search text, no match, or an ambiguous match when
        ``replace_all`` is false.
    """
    old = normalize_to_lf(old_string)
    if old == "":
        raise ValueError("old_string must be a non-empty string; use write to create content")
    new = normalize_to_lf(new_string)
    matches = count_occurrences(content, old)
    if matches == 0:
        raise ValueError(
            f"old_string not found in file: {display_path}" if batch
            else "old_string not found in file (file may have changed)"
        )
    if matches > 1 and not replace_all:
        if batch:
            raise ValueError(
                f"old_string matches {matches} locations in {display_path}; set replace_all"
            )
        raise ValueError(
            f"old_string matches {matches} locations; add more context or set replace_all"
        )
    if replace_all:
        return content.replace(old, new), matches
    return content.replace(old, new, 1), 1


def edit_file(
    path: str | os.PathLike[str],
    old_string: str,
    new_string: str,
    *,
    replace_all: bool = False,
    encoding: str = "utf-8",
    expected: FileVersion | Mapping[str, Any] | None = None,
    workspace_root: str | os.PathLike[str] | None = None,
    display_path: str | None = None,
) -> ReplaceOutcome:
    """Replace text in one existing file under an optional version guard.

    :param expected: the token from the session's observation; a mismatch is a
        stale read and nothing is written.
    :param workspace_root: when given, the target must resolve inside it
        (symlink/junction escapes are refused before any read or write).
    """
    target = Path(path)
    if workspace_root is not None:
        target = Path(assert_within_workspace(workspace_root, target, operation="edit"))
    _require_version(target, expected, phase="prepare")
    snapshot = read_for_edit(target, encoding)
    updated_text, replacements = replace_literal(
        snapshot.text, old_string, new_string,
        replace_all=replace_all,
        display_path=display_path or str(target),
    )
    published = encode_exact(snapshot.decoded, updated_text)
    # Recheck immediately before publication so a concurrent writer between the
    # read and the rename becomes a stale refusal, not a silent overwrite.
    _require_version(target, expected, phase="commit")
    bytes_written = atomic_write_file(target, published, mode=snapshot.mode)
    return ReplaceOutcome(
        path=str(target),
        replacements=replacements,
        bytes_written=bytes_written,
        before=snapshot.text,
        after=updated_text,
        version=file_version(target),
    )


def edit_files_batch(
    edits: Sequence[PendingEdit],
    *,
    workspace_root: str | os.PathLike[str] | None = None,
    guard: Any = None,
) -> BatchEditOutcome:
    """Validate every edit, then replace the files as one rollback-capable batch.

    Every target is read and matched before the first byte is published, so a
    missing/ambiguous match in any file leaves all files untouched.  A failure
    during publication restores the already-replaced files from the bytes read
    during validation.
    """
    if not 1 <= len(edits) <= MAX_BATCH_EDITS:
        raise ValueError(f"edits must contain between 1 and {MAX_BATCH_EDITS} changes")
    staged: list[tuple[Path, bytes, bytes, str, int | None, FileVersion | None]] = []
    seen: set[Path] = set()
    for edit in edits:
        target = Path(edit.path)
        if workspace_root is not None:
            target = Path(assert_within_workspace(workspace_root, target, operation="edit"))
        if guard is not None:
            guard(target, "edit")
        if target in seen:
            raise ValueError(f"Duplicate edit target: {target}")
        seen.add(target)
        expected = None if edit.expected is None else FileVersion.from_value(edit.expected)
        current = _require_version(target, expected, phase="prepare")
        if not edit.old_string:
            raise ValueError("old_string must not be empty")
        original = target.read_bytes()
        if len(original) > MAX_BATCH_EDIT_BYTES:
            raise ValueError(
                f"Batch edit target exceeds {MAX_BATCH_EDIT_BYTES} bytes: {target}"
            )
        snapshot = read_for_edit(target, edit.encoding)
        updated_text, _replacements = replace_literal(
            snapshot.text, edit.old_string, edit.new_string,
            replace_all=edit.replace_all,
            display_path=str(target),
            batch=True,
        )
        published = encode_exact(snapshot.decoded, updated_text)
        staged.append((
            target, original, published,
            snapshot.line_endings, snapshot.mode, expected or current,
        ))

    replaced: list[tuple[Path, bytes, int | None]] = []
    try:
        for target, original, updated, _style, mode, expected in staged:
            _require_version(target, expected, phase="commit")
            atomic_write_file(target, updated, mode=mode)
            replaced.append((target, original, mode))
    except BaseException:
        for target, original, mode in reversed(replaced):
            try:
                atomic_write_file(target, original, mode=mode)
            except OSError:  # pragma: no cover - double fault while rolling back
                pass
        raise
    return BatchEditOutcome(
        paths=[str(item[0]) for item in staged],
        applied=len(staged),
    )
