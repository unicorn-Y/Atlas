"""Unified patch engine: Codex batch patches, unified diffs and atomic publication.

Ported contracts:

* ``packages/fs/fs-patch/src/parse.ts`` and ``apply.ts`` — the ``*** Begin Patch``
  grammar (Add / Update / Move / Delete, ``@@`` hunks, ``*** End of File``) and
  the whitespace-tolerant line matcher from OpenAI Codex rust-v0.158.0
  ``NormalizeToLf`` semantics.
* ``packages/fs/fs-local/src/fsio.ts`` — line-ending normalization/restoration
  and the temp-file + ``os.replace`` publication used for every mutation.
* Atlas' existing unified-diff parser/applier in
  :mod:`atlas.safety.fs_sandbox` is re-used (not re-implemented) so one
  ``@@``-hunk engine serves the legacy ``local_file action=patch`` contract and
  the new batch format alike.

Publication policy: the complete patch is parsed and *every* hunk is matched in
memory before the first byte is written.  A mismatch or a syntax error leaves
the filesystem byte-identical.  Once the commit phase starts, all staged files
publish in patch order and any failure rolls the already-committed files back
from the in-memory originals, so a multi-file patch behaves as one transaction.
``dry_run`` returns the proposed text and changes without touching disk.
"""

from __future__ import annotations

import os
import re
import stat as stat_module
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas import atomic_io
from atlas.fs.encoding_preserve import (
    DecodedFile,
    UndecodableTextError,
    decode_exact,
    encode_exact,
    restore_newlines,
)
from atlas.fs.observation_policy import (
    FileVersion,
    StaleObservationError,
    file_version,
)
from atlas.fs.workspace_path import assert_within_workspace
from atlas.safety.fs_sandbox import (
    apply_unified_diff,
    parse_unified_diff,
)

__all__ = [
    "ApplyHunksResult",
    "Hunk",
    "HunkApplyFailure",
    "MAX_PATCH_FILE_BYTES",
    "PatchCommitError",
    "PatchConflictError",
    "PatchMismatchError",
    "PatchOperation",
    "PatchParseError",
    "PatchReport",
    "apply_codex_patch",
    "apply_hunks",
    "apply_patch_input",
    "apply_unified_patch_file",
    "append_bytes",
    "atomic_write_file",
    "create_file_exclusive",
    "detect_line_endings",
    "detect_patch_format",
    "normalize_line_endings",
    "parse_patch",
    "restore_line_endings",
]

BEGIN = "*** Begin Patch"
END = "*** End Patch"
EOF_MARKER = "*** End of File"
MOVE = "*** Move to: "
ADD = "*** Add File: "
DELETE = "*** Delete File: "
UPDATE = "*** Update File: "

MAX_PATCH_FILE_BYTES = 8 * 1024 * 1024

#: Unicode ``White_Space`` (the set Rust/DSH parsers trim).  ``str.strip`` would
#: also remove the BOM, which the patch grammar does not treat as whitespace.
_WHITE_SPACE_CHARS = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_WHITE_SPACE = re.compile(r"[\u0009-\u000d\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]")


def _trim_end(value: str) -> str:
    end = len(value)
    while end > 0 and value[end - 1] in _WHITE_SPACE_CHARS:
        end -= 1
    return value[:end]


def _trim(value: str) -> str:
    start = 0
    while start < len(value) and value[start] in _WHITE_SPACE_CHARS:
        start += 1
    return _trim_end(value[start:])


def _trim_whitespace(value: str, leading: bool) -> str:
    """DSH ``trimWhitespace(value, leading)``: trailing always, leading if asked."""
    start = 0
    end = len(value)
    if leading:
        while start < end and value[start] in _WHITE_SPACE_CHARS:
            start += 1
    while end > start and value[end - 1] in _WHITE_SPACE_CHARS:
        end -= 1
    return value[start:end]


_DASHES = re.compile(r"[\u2010-\u2015\u2212]")
_SINGLE_QUOTES = re.compile(r"[\u2018-\u201b]")
_DOUBLE_QUOTES = re.compile(r"[\u201c-\u201f]")
_WIDE_SPACES = re.compile(r"[\u00a0\u2002-\u200a\u202f\u205f\u3000]")


def _normalize_punctuation(value: str) -> str:
    return _WIDE_SPACES.sub(
        " ",
        _DOUBLE_QUOTES.sub(
            '"',
            _SINGLE_QUOTES.sub("'", _DASHES.sub("-", _trim_whitespace(value, True))),
        ),
    )


_MATCH_PASSES: tuple[Callable[[str], str], ...] = (
    lambda value: value,
    lambda value: _trim_whitespace(value, False),
    lambda value: _trim_whitespace(value, True),
    _normalize_punctuation,
)


# --- line endings (fs-local fsio.ts) ---------------------------------------


def normalize_line_endings(content: str) -> str:
    """Collapse CRLF to LF — the canonical in-memory form edits and diffs use."""
    return content.replace("\r\n", "\n")


def detect_line_endings(raw: str) -> str:
    """Detect the dominant style from the first 4 KiB of a decoded file."""
    sample = raw[:4096]
    crlf = sample.count("\r\n")
    lf = sample.count("\n") - crlf
    return "CRLF" if crlf > lf else "LF"


def restore_line_endings(content: str, style: str) -> str:
    """Convert LF-normalized content back to the file's original style."""
    if style == "LF":
        return content
    return normalize_line_endings(content).replace("\n", "\r\n")


# --- Codex patch grammar ---------------------------------------------------


class PatchParseError(ValueError):
    """Invalid ``*** Begin Patch`` syntax with a one-based input line."""

    def __init__(self, line_number: int, reason: str) -> None:
        super().__init__(f"Invalid patch at line {line_number}: {reason}")
        self.line_number = line_number
        self.reason = reason


class PatchMismatchError(RuntimeError):
    """A hunk could not be located; no file was changed."""

    code = "FS_PATCH_MISMATCH"

    def __init__(
        self,
        message: str,
        *,
        hunk_line: int | None = None,
        stage: str | None = None,
    ) -> None:
        super().__init__(message)
        self.hunk_line = hunk_line
        self.stage = stage

    def as_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "hunk_line": self.hunk_line,
            "stage": self.stage,
            "message": str(self),
        }


class PatchConflictError(RuntimeError):
    """A patch target conflicts with the current filesystem state."""

    code = "FS_ALREADY_EXISTS"


class PatchCommitError(RuntimeError):
    """The commit phase failed; already-published files were rolled back."""

    code = "FS_IO_ERROR"


@dataclass
class Hunk:
    """One contiguous update: context anchor plus removed/added lines."""

    line_number: int
    context: str | None = None
    old_lines: list[str] = field(default_factory=list)
    new_lines: list[str] = field(default_factory=list)
    is_end_of_file: bool = False


@dataclass
class PatchOperation:
    """Ordered file operation parsed from a Codex patch."""

    kind: str
    path: str
    line_number: int
    content: str = ""
    move_to: str | None = None
    hunks: list[Hunk] = field(default_factory=list)


@dataclass(frozen=True)
class HunkApplyFailure:
    """The first hunk whose anchor or old lines could not be located."""

    hunk_line_number: int
    stage: str
    search_start: int
    pattern: tuple[str, ...]


@dataclass(frozen=True)
class ApplyHunksResult:
    """Complete new text, or a structured match failure (never partial text)."""

    ok: bool
    after: str = ""
    failure: HunkApplyFailure | None = None


@dataclass(frozen=True)
class _InputLine:
    text: str
    number: int


def _patch_lines(patch: str) -> list[_InputLine]:
    """Split a patch into numbered lines, validating the Begin/End wrapper."""
    leading = patch[: len(patch) - len(patch.lstrip(_WHITE_SPACE_CHARS))]
    offset = leading.count("\n")
    trimmed = _trim(patch)
    lines = [
        _InputLine(text, offset + index + 1)
        for index, text in enumerate(re.split(r"\r?\n", trimmed))
    ]
    if not lines:
        raise PatchParseError(1, f"Expected '{BEGIN}'")
    if lines[0].text in {"<<EOF", "<<'EOF'", '<<"EOF"'} and lines[-1].text.endswith("EOF") and len(lines) >= 4:
        lines = lines[1:-1]
    if not lines:
        raise PatchParseError(1, f"Expected '{BEGIN}'")
    if _trim(lines[0].text) != BEGIN:
        raise PatchParseError(lines[0].number, f"Expected '{BEGIN}'")
    if _trim(lines[-1].text) != END:
        raise PatchParseError(lines[-1].number, f"Expected '{END}'")
    last = len(lines) - 1
    return [
        _InputLine(line.text.rstrip("\r") if index < last else line.text, line.number)
        for index, line in enumerate(lines)
    ]


def _empty_hunk(hunk: Hunk) -> bool:
    return not hunk.old_lines and not hunk.new_lines


def _ensure_update(operation: PatchOperation | None, line_number: int) -> None:
    if operation is None or operation.kind != "update":
        return
    if not operation.hunks:
        raise PatchParseError(
            operation.line_number, f"Update for '{operation.path}' requires at least one hunk",
        )
    if _empty_hunk(operation.hunks[-1]):
        raise PatchParseError(line_number, "Update hunk must contain context, added, or removed lines")


def _new_hunk(line_number: int) -> Hunk:
    return Hunk(line_number)


def _read_update(operation: PatchOperation, line: _InputLine) -> None:
    text = _trim_end(line.text)
    previous = operation.hunks[-1] if operation.hunks else None
    marker = text == "@@" or text.startswith("@@ ")
    if previous is not None and previous.is_end_of_file:
        if text == "":
            return
        if not marker:
            raise PatchParseError(line.number, "Expected '@@' after '*** End of File'")
    if previous is None and operation.move_to is None and text.startswith(MOVE):
        operation.move_to = text[len(MOVE):]
        return
    if marker:
        if previous is not None and _empty_hunk(previous):
            raise PatchParseError(line.number, "Update hunk must contain context, added, or removed lines")
        hunk = _new_hunk(line.number)
        if text.startswith("@@ "):
            hunk.context = text[3:]
        operation.hunks.append(hunk)
        return
    if text == EOF_MARKER:
        if previous is not None:
            if _empty_hunk(previous):
                raise PatchParseError(line.number, "Update hunk must contain context, added, or removed lines")
            previous.is_end_of_file = True
        return
    prefix = line.text[0] if line.text else ""
    if line.text != "" and prefix not in {" ", "+", "-"}:
        raise PatchParseError(
            line.number, "Expected a context (' '), added ('+'), removed ('-') line, or '@@'",
        )
    hunk = previous if previous is not None else _new_hunk(line.number)
    if previous is None:
        operation.hunks.append(hunk)
    content = line.text[1:] if line.text else ""
    if prefix == "+":
        hunk.new_lines.append(content)
    elif prefix == "-":
        hunk.old_lines.append(content)
    else:
        hunk.old_lines.append(content)
        hunk.new_lines.append(content)


def parse_patch(patch: str) -> list[PatchOperation]:
    """Parse a complete Codex-style patch without reading or modifying files."""
    if not isinstance(patch, str):
        raise PatchParseError(1, "patch must be a string")
    lines = _patch_lines(patch)
    operations: list[PatchOperation] = []
    ended = False
    last_index = len(lines) - 1
    for index, line in enumerate(lines[1:], start=1):
        operation = operations[-1] if operations else None
        if operation is not None and operation.kind == "update" and index != last_index:
            header = _trim_end(line.text)
        else:
            header = _trim(line.text)
        if ended and index != last_index:
            if _trim(line.text) != "":
                raise PatchParseError(line.number, f"Unexpected content after '{END}'")
            continue
        if header == END:
            _ensure_update(operation, line.number)
            ended = True
        elif header.startswith(ADD):
            _ensure_update(operation, line.number)
            operations.append(PatchOperation("add", header[len(ADD):], line.number))
        elif header.startswith(DELETE):
            _ensure_update(operation, line.number)
            operations.append(PatchOperation("delete", header[len(DELETE):], line.number))
        elif header.startswith(UPDATE):
            _ensure_update(operation, line.number)
            operations.append(PatchOperation("update", header[len(UPDATE):], line.number))
        elif not operations and header.startswith("*** Environment ID:"):
            raise PatchParseError(
                line.number,
                "Environment ID headers are unsupported; the caller selects the filesystem provider",
            )
        elif operation is not None and operation.kind == "add" and line.text.startswith("+"):
            operation.content += line.text[1:] + "\n"
        elif operation is not None and operation.kind == "update":
            _read_update(operation, line)
        else:
            raise PatchParseError(
                line.number,
                "Expected an Add File, Delete File, or Update File header; added content must start with +",
            )
    return operations


def _seek_sequence(
    lines: Sequence[str], pattern: Sequence[str], start: int, at_eof: bool,
) -> int | None:
    """Locate *pattern* in *lines*; EOF anchors search the tail candidate only."""
    if not pattern:
        return start
    if len(pattern) > len(lines):
        return None
    last = len(lines) - len(pattern)
    first = last if at_eof else max(0, start)
    for normalize in _MATCH_PASSES:
        expected = [normalize(line) for line in pattern]
        for index in range(first, last + 1):
            if all(
                normalize(lines[index + offset]) == expected[offset]
                for offset in range(len(pattern))
            ):
                return index
    return None


def apply_hunks(before: str, hunks: Sequence[Hunk]) -> ApplyHunksResult:
    """Apply parsed hunks to LF-normalized text without I/O.

    All searches use the original text; a failure returns no partial text.
    Successful non-empty output ends in LF, including initially unterminated
    input.
    """
    original = before.split("\n")
    if original and original[-1] == "":
        original.pop()
    replacements: list[tuple[int, int, list[str]]] = []
    line_index = 0
    for hunk in hunks:
        if hunk.context is not None:
            pattern = [hunk.context]
            found = _seek_sequence(original, pattern, line_index, False)
            if found is None:
                return ApplyHunksResult(False, failure=HunkApplyFailure(
                    hunk.line_number, "context", line_index, tuple(pattern),
                ))
            line_index = found + 1
        if not hunk.old_lines:
            start = len(original) - 1 if original and original[-1] == "" else len(original)
            replacements.append((start, 0, list(hunk.new_lines)))
            continue
        pattern = list(hunk.old_lines)
        new_lines = list(hunk.new_lines)
        found = _seek_sequence(original, pattern, line_index, hunk.is_end_of_file)
        if found is None and pattern and pattern[-1] == "":
            pattern = pattern[:-1]
            if new_lines and new_lines[-1] == "":
                new_lines = new_lines[:-1]
            found = _seek_sequence(original, pattern, line_index, hunk.is_end_of_file)
        if found is None:
            return ApplyHunksResult(False, failure=HunkApplyFailure(
                hunk.line_number, "oldLines", line_index, tuple(hunk.old_lines),
            ))
        replacements.append((found, len(pattern), new_lines))
        line_index = found + len(pattern)

    replacements.sort(key=lambda item: item[0])
    lines = original
    for start, old_length, new_lines in reversed(replacements):
        lines = [*lines[:start], *new_lines, *lines[start + old_length:]]
    if not lines or lines[-1] != "":
        lines.append("")
    return ApplyHunksResult(True, after="\n".join(lines))


def detect_patch_format(patch: str) -> str:
    """``codex`` for a ``*** Begin Patch`` document, else ``unified``."""
    for line in patch.splitlines():
        if line.strip() == "":
            continue
        return "codex" if _trim(line) == BEGIN else "unified"
    return "unified"


# --- atomic publication primitives -----------------------------------------


def _existing_mode(path: Path) -> int | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return stat_module.S_IMODE(info.st_mode)


def atomic_write_file(
    path: str | os.PathLike[str],
    payload: bytes | str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    create_parents: bool = False,
) -> int:
    """Atomically replace *path* with *payload* (temp + fsync + ``os.replace``).

    An existing file keeps its permission bits; a new POSIX file gets ``0o644``.
    Windows replaces through ``ReplaceFileW`` retry semantics in
    :mod:`atlas.atomic_io`.
    """
    target = Path(path)
    data = payload.encode(encoding) if isinstance(payload, str) else payload
    effective = mode if mode is not None else _existing_mode(target)
    if effective is None:
        effective = 0o644 if os.name != "nt" else None
    atomic_io.atomic_write_bytes(
        target, data, mode=effective, create_parents=create_parents,
    )
    return len(data)


def create_file_exclusive(
    path: str | os.PathLike[str],
    payload: bytes | str,
    *,
    encoding: str = "utf-8",
    create_parents: bool = False,
) -> int:
    """Create *path* only if it is still absent (``O_EXCL``), then fsync.

    A concurrent creator wins: the caller's create is refused with
    :class:`FileExistsError` instead of silently replacing their file.
    """
    target = Path(path)
    data = payload.encode(encoding) if isinstance(payload, str) else payload
    if create_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return len(data)


def append_bytes(
    path: str | os.PathLike[str],
    payload: bytes,
    *,
    expected: FileVersion | Mapping[str, Any] | None = None,
) -> int:
    """Append *payload*, refusing a recorded observation that no longer matches."""
    target = Path(path)
    if expected is not None:
        current = file_version(target)
        if current != FileVersion.from_value(expected):
            raise StaleObservationError(f"File changed since this session observed it: {target}")
    with target.open("ab") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    return target.stat().st_size


# --- Codex batch execution -------------------------------------------------


@dataclass
class PatchChange:
    """One path's before/after text; ``None`` means created or removed."""

    path: str
    before: str | None
    after: str | None


@dataclass
class PatchOperationOutcome:
    """One operation's result, including the changed text for diff surfaces."""

    index: int
    kind: str
    path: str
    patch_line: int
    status: str = "completed"
    destination: str | None = None
    changes: list[PatchChange] = field(default_factory=list)
    code: str | None = None
    message: str | None = None


@dataclass
class PatchReport:
    """The complete outcome of one patch application."""

    phase: str
    operations: list[PatchOperationOutcome] = field(default_factory=list)
    affected_paths: list[str] = field(default_factory=list)
    cancelled: bool = False
    dry_run: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "cancelled": self.cancelled,
            "dry_run": self.dry_run,
            "format": "codex",
            "affected_paths": list(self.affected_paths),
            "operations": [
                {
                    "index": item.index,
                    "kind": item.kind,
                    "path": item.path,
                    "patch_line": item.patch_line,
                    "status": item.status,
                    "destination": item.destination,
                    "changes": [
                        {"path": change.path, "before": change.before, "after": change.after}
                        for change in item.changes
                    ],
                    "code": item.code,
                    "message": item.message,
                }
                for item in self.operations
            ],
        }


@dataclass
class _PreparedOperation:
    """Validated operation: resolved targets and the text it would publish."""

    operation: PatchOperation
    index: int
    source: Path
    destination: Path | None
    before: str | None
    after: str | None
    before_bytes: bytes | None
    after_bytes: bytes | None
    mode: int | None

    @property
    def kind_is_delete(self) -> bool:
        return self.operation.kind == "delete"


def _read_text_file(path: Path, encoding: str) -> tuple[DecodedFile, bytes]:
    """Decode a patch target for editing, keeping its codec/BOM/newline proof."""
    if not path.is_file():
        raise FileNotFoundError(f"patch target does not exist: {path}")
    size = path.stat().st_size
    if size > MAX_PATCH_FILE_BYTES:
        raise PatchConflictError(
            f"cannot patch {path!r}: {size} bytes exceeds the {MAX_PATCH_FILE_BYTES}-byte patch limit"
        )
    raw = path.read_bytes()
    try:
        return decode_exact(raw, encoding=encoding), raw
    except UndecodableTextError as exc:
        raise PatchConflictError(f"cannot patch {path!r}: not {encoding} text") from exc


def _raise_mismatch(path: Path, result: ApplyHunksResult) -> None:
    failure = result.failure
    assert failure is not None
    where = f"patch line {failure.hunk_line_number}"
    if failure.stage == "context":
        detail = "context anchor was not found"
    else:
        detail = "old lines were not found"
    raise PatchMismatchError(
        f"cannot patch {path!r}: {detail} ({where}, search started at line {failure.search_start + 1})",
        hunk_line=failure.hunk_line_number,
        stage=failure.stage,
    )


def _prepare_operation(
    operation: PatchOperation,
    index: int,
    root: Path,
    *,
    encoding: str,
    workspace_root: str | os.PathLike[str] | None,
    guard: Callable[[Path, str], None] | None,
    overwrite_add: bool,
    seen: set[str],
) -> _PreparedOperation:
    def resolve(raw: str, verb: str) -> Path:
        expanded = os.path.expandvars(os.path.expanduser(raw))
        candidate = Path(expanded) if os.path.isabs(expanded) else root / expanded
        if workspace_root is not None:
            candidate = Path(assert_within_workspace(workspace_root, candidate, operation=verb))
        else:
            candidate = candidate.resolve()
        if guard is not None:
            guard(candidate, verb)
        key = os.path.normcase(str(candidate))
        if key in seen:
            raise PatchConflictError(f"patch touches {candidate} more than once; combine its hunks")
        seen.add(key)
        return candidate

    source = resolve(operation.path, operation.kind if operation.kind != "add" else "write")
    destination = resolve(operation.move_to, "move-destination") if operation.move_to else None
    before: str | None = None
    after: str | None = None
    before_bytes: bytes | None = None
    after_bytes: bytes | None = None
    mode: int | None = None
    #: Codec/BOM/newline proof for the bytes published by this operation.
    decoded: DecodedFile | None = None

    if operation.kind == "add":
        if destination is not None:
            raise PatchConflictError(f"Add File cannot carry a move target: {operation.path}")
        if source.exists() and not overwrite_add:
            raise PatchConflictError(f"cannot add {source!r}: file already exists")
        if source.exists():
            mode = _existing_mode(source)
            decoded, before_bytes = _read_text_file(source, encoding)
            before = decoded.raw_text
        after = (
            restore_newlines(operation.content, decoded.newline)
            if decoded is not None
            else operation.content
        )
    elif operation.kind == "delete":
        decoded, before_bytes = _read_text_file(source, encoding)
        before = decoded.raw_text
        mode = _existing_mode(source)
        after = None
    elif operation.kind == "update":
        decoded, before_bytes = _read_text_file(source, encoding)
        before = decoded.raw_text
        mode = _existing_mode(source)
        updated = decoded.text
        if operation.hunks:
            result = apply_hunks(updated, operation.hunks)
            if not result.ok:
                _raise_mismatch(source, result)
            updated = result.after
        after = restore_newlines(updated, decoded.newline)
        if destination is not None:
            if destination.exists() and not overwrite_add:
                raise PatchConflictError(f"cannot move to {destination!r}: destination already exists")
            if destination.exists():
                _read_text_file(destination, encoding)
    else:
        raise PatchConflictError(f"unsupported patch operation: {operation.kind}")

    if after is not None:
        if decoded is not None:
            # Existing file (or a move): keep its exact codec, BOM and newlines.
            after_bytes = encode_exact(decoded, after)
        else:
            after_bytes = after.encode(encoding)
        if len(after_bytes) > MAX_PATCH_FILE_BYTES:
            raise PatchConflictError(
                f"cannot write {source!r}: result exceeds the {MAX_PATCH_FILE_BYTES}-byte patch limit"
            )
    return _PreparedOperation(
        operation=operation,
        index=index,
        source=source,
        destination=destination,
        before=before,
        after=after,
        before_bytes=before_bytes,
        after_bytes=after_bytes,
        mode=mode,
    )


def _stage_temp(target: Path, payload: bytes, mode: int | None) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".atlas-tmp", dir=str(target.parent),
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        effective = mode if mode is not None else (0o644 if os.name != "nt" else None)
        if effective is not None:
            try:
                os.chmod(temp, effective)
            except OSError:
                pass
        return temp
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _commit_prepared(prepared: Sequence[_PreparedOperation]) -> None:
    """Publish every staged operation in order; roll back on the first failure."""
    journal: list[tuple[str, Path, bytes | None, int | None]] = []
    temps: list[Path] = []
    try:
        staged: list[Path] = []
        for item in prepared:
            if item.after_bytes is not None:
                temp = _stage_temp(item.source if item.destination is None else item.destination,
                                   item.after_bytes, item.mode)
                temps.append(temp)
                staged.append(temp)
            else:
                staged.append(Path())
        for item, temp in zip(prepared, staged):
            if item.kind_is_delete:
                journal.append(("deleted", item.source, item.before_bytes, item.mode))
                os.unlink(item.source)
                continue
            if item.destination is None:
                journal.append((
                    "replaced" if item.before_bytes is not None else "created",
                    item.source, item.before_bytes, item.mode,
                ))
                atomic_io.atomic_replace(temp, item.source)
                continue
            journal.append(("created", item.destination, None, None))
            atomic_io.atomic_replace(temp, item.destination)
            journal.append(("deleted", item.source, item.before_bytes, item.mode))
            os.unlink(item.source)
    except BaseException as exc:
        rollback_errors: list[str] = []
        for action, path, original, mode in reversed(journal):
            try:
                if action == "deleted" and original is not None:
                    atomic_io.atomic_write_bytes(path, original, mode=mode)
                elif action == "created":
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                elif action == "replaced" and original is not None:
                    atomic_io.atomic_write_bytes(path, original, mode=mode)
            except OSError as rollback_exc:  # pragma: no cover - double fault
                rollback_errors.append(f"{path}: {rollback_exc}")
        suffix = f"; rollback also failed for {len(rollback_errors)} path(s)" if rollback_errors else ""
        raise PatchCommitError(
            f"patch commit failed after {len(journal)} change(s) and was rolled back: {exc}{suffix}"
        ) from exc
    finally:
        for temp in temps:
            try:
                temp.unlink()
            except OSError:
                pass


def apply_codex_patch(
    patch: str,
    *,
    root: str | os.PathLike[str],
    encoding: str = "utf-8",
    dry_run: bool = False,
    workspace_root: str | os.PathLike[str] | None = None,
    guard: Callable[[Path, str], None] | None = None,
    overwrite_add: bool = False,
) -> PatchReport:
    """Parse, validate and atomically apply one ``*** Begin Patch`` document.

    :param root: base directory for relative paths in the patch.
    :param dry_run: validate and return proposed changes without writing.
    :param workspace_root: when given, every target must resolve inside it.
    :param guard: per-target callback invoked during preflight (policy fence).
    :raises PatchParseError: invalid syntax (nothing read or written).
    :raises PatchMismatchError: a hunk did not match (nothing written).
    :raises PatchConflictError: a target file is missing/present unexpectedly.
    :raises PatchCommitError: the commit phase failed and was rolled back.
    """
    operations = parse_patch(patch)
    report = PatchReport(phase="commit", dry_run=dry_run)
    if not operations:
        return report
    root_path = Path(root).expanduser()
    if not root_path.is_absolute():
        root_path = root_path.resolve()
    seen: set[str] = set()
    prepared: list[_PreparedOperation] = []
    for index, operation in enumerate(operations):
        prepared.append(_prepare_operation(
            operation, index, root_path,
            encoding=encoding, workspace_root=workspace_root, guard=guard,
            overwrite_add=overwrite_add, seen=seen,
        ))
    for item in prepared:
        outcome = PatchOperationOutcome(
            index=item.index, kind=item.operation.kind, path=str(item.source),
            patch_line=item.operation.line_number,
            destination=str(item.destination) if item.destination is not None else None,
        )
        if item.operation.kind == "delete":
            outcome.changes.append(PatchChange(str(item.source), item.before, None))
        elif item.destination is not None:
            outcome.changes.append(PatchChange(str(item.source), item.before, None))
            outcome.changes.append(PatchChange(str(item.destination), None, item.after))
        else:
            outcome.changes.append(PatchChange(str(item.source), item.before, item.after))
        report.operations.append(outcome)
        report.affected_paths.append(str(item.destination or item.source))
    if dry_run:
        return report
    _commit_prepared(prepared)
    return report


def apply_unified_patch_file(
    path: str | os.PathLike[str],
    patch: str,
    *,
    encoding: str = "utf-8",
    dry_run: bool = False,
    guard: Callable[[Path, str], None] | None = None,
) -> dict[str, Any]:
    """Apply one file's unified-diff hunks atomically (legacy ``local_file`` contract)."""
    target = Path(path)
    if guard is not None:
        guard(target, "patch")
    if not target.is_file():
        raise FileNotFoundError(f"patch target does not exist: {target}")
    size = target.stat().st_size
    if size > MAX_PATCH_FILE_BYTES:
        raise PatchConflictError(
            f"cannot patch {target!r}: {size} bytes exceeds the {MAX_PATCH_FILE_BYTES}-byte patch limit"
        )
    raw = target.read_bytes()
    try:
        decoded = decode_exact(raw, encoding=encoding)
    except UndecodableTextError as exc:
        raise PatchConflictError(f"cannot patch {target!r}: not {encoding} text") from exc
    hunks = parse_unified_diff(patch)
    updated, added, removed, drifted = apply_unified_diff(decoded.text, hunks)
    payload = encode_exact(decoded, updated)
    if not dry_run:
        atomic_write_file(target, payload, mode=_existing_mode(target))
    return {
        "path": str(target),
        "hunks_applied": len(hunks),
        "lines_added": added,
        "lines_removed": removed,
        "bytes_written": len(payload),
        "drifted_hunks": drifted,
        "format": "unified",
        **(
            {"dry_run": True, "after": restore_newlines(updated, decoded.newline)}
            if dry_run
            else {}
        ),
    }


def apply_patch_input(
    path: str | os.PathLike[str],
    patch: str,
    *,
    encoding: str = "utf-8",
    root: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
    workspace_root: str | os.PathLike[str] | None = None,
    guard: Callable[[Path, str], None] | None = None,
) -> dict[str, Any]:
    """Dispatch a patch document by syntax and return the tool-facing payload.

    A ``*** Begin Patch`` document may touch several files and is applied as one
    transaction; a unified diff stays the single-file operation selected by
    *path*.
    """
    if detect_patch_format(patch) == "codex":
        base = Path(root) if root is not None else (
            Path(path) if Path(path).is_dir() else Path(path).parent
        )
        return apply_codex_patch(
            patch, root=base, encoding=encoding, dry_run=dry_run,
            workspace_root=workspace_root, guard=guard,
        ).as_payload()
    return apply_unified_patch_file(
        path, patch, encoding=encoding, dry_run=dry_run, guard=guard,
    )
