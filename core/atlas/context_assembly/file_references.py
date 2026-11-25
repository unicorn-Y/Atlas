"""File references: paths plus optional 1-based line ranges, rendered bounded.

A reference is resolved strictly inside the workspace root (absolute paths,
``..`` components, NUL bytes, and symlink escapes are refused), read under a
per-file byte cap, and rejected when it is missing, not a regular file, binary
(NUL byte), or not valid UTF-8. Rejections are reported as ``dropped`` entries
with stable reason codes instead of raising: a run must not fail because one
reference in a prompt was stale.

Byte accounting is the bytes read from the source file (capped), not the bytes
of the rendered gutter text, so a caller can reason about I/O cost separately
from prompt size.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from atlas.context_assembly.paths import (
    PathEscapeError,
    is_within,
    normalize_root,
    relative_display,
    secure_join,
)

__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_LINES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "FILE_REFERENCES_INTRO",
    "FileReference",
    "FileReferenceBlock",
    "FileReferenceDrop",
    "FileReferenceLimits",
    "FileReferenceSet",
    "resolve_file_references",
]

DEFAULT_MAX_FILES = 8
DEFAULT_MAX_FILE_BYTES = 16_384
DEFAULT_MAX_LINES = 400
DEFAULT_MAX_TOTAL_BYTES = 65_536

#: Bytes inspected for a NUL byte before a file is called binary.
_BINARY_PROBE_BYTES = 8_192

FILE_REFERENCES_INTRO = "Referenced files (paths are relative to the workspace root):"


@dataclass(frozen=True, slots=True)
class FileReference:
    """One requested file, optionally narrowed to an inclusive line range.

    ``start_line`` alone selects a single line. Both are 1-based. ``end_line``
    may exceed the file length and is clamped; a ``start_line`` beyond the last
    line is rejected with reason ``range-out-of-bounds``.
    """

    path: str
    start_line: int | None = None
    end_line: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip():
            raise ValueError("file reference path must be a non-empty string")
        if self.start_line is None:
            if self.end_line is not None:
                raise ValueError("end_line requires start_line")
            return
        if isinstance(self.start_line, bool) or not isinstance(self.start_line, int):
            raise ValueError("start_line must be an int")
        if self.start_line < 1:
            raise ValueError("start_line is 1-based and must be at least 1")
        if self.end_line is None:
            return
        if isinstance(self.end_line, bool) or not isinstance(self.end_line, int):
            raise ValueError("end_line must be an int")
        if self.end_line < self.start_line:
            raise ValueError("end_line must not precede start_line")

    def describe(self) -> str:
        """Stable identifier used in drop records."""
        if self.start_line is None:
            return self.path
        if self.end_line is None:
            return f"{self.path}:{self.start_line}"
        return f"{self.path}:{self.start_line}-{self.end_line}"


@dataclass(frozen=True, slots=True)
class FileReferenceLimits:
    """Per-load caps; every cap is a hard limit, never a suggestion."""

    max_files: int = DEFAULT_MAX_FILES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_lines: int = DEFAULT_MAX_LINES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES

    def __post_init__(self) -> None:
        for label, value in (
            ("max_files", self.max_files),
            ("max_file_bytes", self.max_file_bytes),
            ("max_lines", self.max_lines),
            ("max_total_bytes", self.max_total_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative int")
        if self.max_file_bytes < 1:
            raise ValueError("max_file_bytes must be at least 1")
        if self.max_lines < 1:
            raise ValueError("max_lines must be at least 1")


@dataclass(frozen=True, slots=True)
class FileReferenceBlock:
    """One rendered file reference."""

    display_path: str
    start_line: int
    end_line: int
    total_lines: int
    text: str
    bytes_read: int
    notes: tuple[str, ...] = ()

    @property
    def truncated(self) -> bool:
        """True when a byte, line, or EOF cap shortened the requested output."""
        return bool(self.notes)


@dataclass(frozen=True, slots=True)
class FileReferenceDrop:
    """A reference that was refused or skipped, with a stable reason code."""

    reference: str
    reason: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class FileReferenceSet:
    """Rendered blocks in request order plus bounded accounting."""

    blocks: tuple[FileReferenceBlock, ...] = ()
    drops: tuple[FileReferenceDrop, ...] = ()
    bytes_used: int = 0
    text: str = ""


def _read_bounded(path: Path, max_bytes: int) -> tuple[bytes | None, bool]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
    except (OSError, RuntimeError):
        return None, False
    if len(raw) > max_bytes:
        return raw[:max_bytes], True
    return raw, False


def _decode(raw: bytes, byte_truncated: bool) -> tuple[str | None, str]:
    """Decode UTF-8 text, or report why the bytes are not text.

    A byte-capped read can cut through a multi-byte code point, so a capped
    read falls back to replacement decoding instead of rejecting the file.
    """
    if b"\x00" in raw[:_BINARY_PROBE_BYTES]:
        return None, "binary"
    try:
        return raw.decode("utf-8-sig"), ""
    except UnicodeDecodeError:
        if byte_truncated:
            return raw.decode("utf-8-sig", errors="replace"), ""
        return None, "not-utf8"


def _normalize_references(references: object) -> tuple[FileReference, ...]:
    if references is None:
        return ()
    if isinstance(references, (FileReference, str)):
        references = (references,)
    try:
        items = list(iter(references))  # type: ignore[arg-type]
    except TypeError as exc:
        raise TypeError("references must be a FileReference, path string, or iterable") from exc
    normalized: list[FileReference] = []
    seen: set[tuple[str, int | None, int | None]] = set()
    for item in items:
        reference = FileReference(path=item) if isinstance(item, str) else item
        if not isinstance(reference, FileReference):
            raise TypeError("references must contain FileReference or str items")
        key = (reference.path, reference.start_line, reference.end_line)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(reference)
    return tuple(normalized)


def _gutter(lines: list[str], first_line: int) -> str:
    width = max(4, len(str(first_line + len(lines) - 1)) if lines else 1)
    return "\n".join(
        f"{number:>{width}} | {line}"
        for number, line in enumerate(lines, start=first_line)
    )


def _render_block(block: FileReferenceBlock) -> str:
    if block.total_lines == 0:
        header = f"### {block.display_path} (empty file)"
        return f"{header}\n(empty)"
    header = (
        f"### {block.display_path}:{block.start_line}-{block.end_line} "
        f"(of {block.total_lines} lines)"
    )
    rendered = f"{header}\n{block.text}"
    if block.notes:
        rendered = f"{rendered}\n...[" + "; ".join(block.notes) + "]"
    return rendered


def resolve_file_references(
    workspace_root: str | os.PathLike[str],
    references: object,
    *,
    limits: FileReferenceLimits | None = None,
) -> FileReferenceSet:
    """Resolve and render references; never raises for bad reference data.

    ``references`` is any iterable of :class:`FileReference` or plain path
    strings. Duplicate requests (same path and range) render once, in first
    appearance order.
    """
    resolved_limits = limits if limits is not None else FileReferenceLimits()
    root = normalize_root(workspace_root)
    blocks: list[FileReferenceBlock] = []
    drops: list[FileReferenceDrop] = []
    bytes_used = 0

    for reference in _normalize_references(references):
        key = reference.describe()
        if len(blocks) >= resolved_limits.max_files:
            drops.append(FileReferenceDrop(reference=key, reason="max-files"))
            continue
        try:
            target = secure_join(root, reference.path)
        except PathEscapeError as exc:
            drops.append(FileReferenceDrop(reference=key, reason="outside-root", detail=str(exc)))
            continue
        if not is_within(target, root):
            drops.append(FileReferenceDrop(reference=key, reason="outside-root"))
            continue
        try:
            if not target.exists():
                drops.append(FileReferenceDrop(reference=key, reason="missing"))
                continue
            if not target.is_file():
                drops.append(FileReferenceDrop(reference=key, reason="not-a-file"))
                continue
        except OSError:
            drops.append(FileReferenceDrop(reference=key, reason="unreadable"))
            continue

        raw, byte_truncated = _read_bounded(target, resolved_limits.max_file_bytes)
        if raw is None:
            drops.append(FileReferenceDrop(reference=key, reason="unreadable"))
            continue
        text_source, decode_error = _decode(raw, byte_truncated)
        if text_source is None:
            drops.append(FileReferenceDrop(reference=key, reason=decode_error))
            continue
        if bytes_used + len(raw) > resolved_limits.max_total_bytes:
            drops.append(FileReferenceDrop(reference=key, reason="budget"))
            continue

        lines = text_source.splitlines()
        total_lines = len(lines)
        notes: list[str] = []
        if byte_truncated:
            notes.append(f"truncated at {resolved_limits.max_file_bytes} bytes")
        if reference.start_line is None:
            start_line = 1
            selected = lines[: resolved_limits.max_lines]
            end_line = len(selected)
            if len(selected) < total_lines:
                notes.append(f"limited to {resolved_limits.max_lines} lines")
        else:
            start_line = reference.start_line
            if start_line > total_lines:
                drops.append(FileReferenceDrop(reference=key, reason="range-out-of-bounds"))
                continue
            requested_end = reference.end_line if reference.end_line is not None else start_line
            clamped_end = min(requested_end, total_lines)
            if clamped_end < requested_end:
                notes.append(f"range clamped to {total_lines} lines")
            selected = lines[start_line - 1:clamped_end]
            if len(selected) > resolved_limits.max_lines:
                selected = selected[: resolved_limits.max_lines]
                notes.append(f"limited to {resolved_limits.max_lines} lines")
            end_line = start_line + len(selected) - 1
        display = relative_display(root, target)
        blocks.append(FileReferenceBlock(
            display_path=display,
            start_line=start_line if total_lines else 0,
            end_line=end_line if total_lines else 0,
            total_lines=total_lines,
            text=_gutter(selected, start_line) if selected else "",
            bytes_read=len(raw),
            notes=tuple(notes),
        ))
        bytes_used += len(raw)

    text = _render_set(blocks) if blocks else ""
    return FileReferenceSet(
        blocks=tuple(blocks),
        drops=tuple(drops),
        bytes_used=bytes_used,
        text=text,
    )


def _render_set(blocks: list[FileReferenceBlock]) -> str:
    parts = [FILE_REFERENCES_INTRO]
    parts.extend(_render_block(block) for block in blocks)
    return "\n\n".join(parts)
