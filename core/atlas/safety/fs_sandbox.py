"""Sandbox-enforcing filesystem fence.

Ported from DSH ``packages/fs/fs-sandbox`` (master ``2e39e704``): the policy
fence over a model-controlled path, plus the containment mechanics from
``src/containment.ts`` (``isMissing``, ``comparablePath``, ``isLexicallyUnder``,
``statIfPresent``, ``sameIdentity``, ``isPathUnder``).

The threat model is the same as DSH's: this is containment of an untrusted
**path**, not a kernel boundary over untrusted code.  The target path is
canonicalized immediately before the syscall so a concurrently swapped symlink
cannot redirect a check here into a write there.  Kernel-grade isolation of
untrusted code stays the shell sandbox's job (see ``shell_sandbox``).

Deliberate differences from DSH, all in Atlas' favour:

* Path spelling decides the comparison dialect.  Atlas can hold POSIX paths for
  a remote SSH workspace while running on Windows; host-``os.path`` semantics
  would silently mangle them.
* Windows paths additionally go through an explicit reparse-point resolver
  (:func:`resolve_reparse_points`).  ``os.path.realpath`` already follows NTFS
  junctions on current CPython, but this module does not depend on that
  implementation detail: a directory junction whose target leaves the writable
  roots is resolved component-by-component and denied even when the lexical
  spelling says "inside".
* Denials carry a structured payload (``FsSandboxDenied.as_payload``) with the
  blocked canonical path, the mode and the effective writable roots, so the
  approval/diagnostic layers do not have to re-parse a message.
"""

from __future__ import annotations

import errno
import ntpath
import os
import posixpath
import re
import stat as stat_module
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from atlas.safety.sandbox_policy import (
    SANDBOX_MODES,
    SandboxExecutionPolicy,
)

__all__ = [
    "FS_SANDBOX_DENIED",
    "FsSandboxError",
    "FsSandboxDenied",
    "FsPatchError",
    "FsTarget",
    "FsWriteOutcome",
    "FsEditOutcome",
    "FsDeleteOutcome",
    "FsMoveOutcome",
    "FsMkdirOutcome",
    "FsPatchOutcome",
    "PatchHunk",
    "parse_unified_diff",
    "apply_unified_diff",
    "is_missing",
    "comparable_path",
    "is_lexically_under",
    "stat_if_present",
    "same_identity",
    "is_path_under",
    "path_style_is_windows",
    "canonicalize_path",
    "resolve_reparse_points",
    "writable_roots",
    "platform_temp_roots",
    "SandboxedFileSystem",
]

FS_SANDBOX_DENIED = "FS_SANDBOX_DENIED"

_MISSING_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
#: Reparse tags that behave like links.  Values from ``winnt.h``; ``os.lstat``
#: exposes the tag as ``st_reparse_tag`` on Windows since CPython 3.8.
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C
_REPARSE_LINK_TAGS = frozenset({IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK})
_EXTENDED_PREFIXES = ("\\\\?\\UNC\\", "\\\\?\\", "\\??\\")
_MAX_REPARSE_LINKS = 40


class FsSandboxError(RuntimeError):
    """A sandbox filesystem operation could not be performed."""

    code = "FS_SANDBOX_ERROR"


class FsSandboxDenied(FsSandboxError):  # noqa: N818 - DSH public code name, kept for parity
    """The policy fence refused a mutation.

    ``code`` mirrors DSH's ``FS_SANDBOX_DENIED`` so callers that already map the
    DSH marker keep working.
    """

    code = FS_SANDBOX_DENIED

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        mode: str,
        path: str,
        blocked_path: str | None = None,
        writable_roots_checked: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.mode = mode
        self.path = path
        self.blocked_path = blocked_path or path
        self.writable_roots_checked = tuple(writable_roots_checked)

    def as_payload(self) -> dict[str, Any]:
        """Structured denial for approval prompts, logs and agent retries."""
        return {
            "code": self.code,
            "operation": self.operation,
            "mode": self.mode,
            "path": self.path,
            "blocked_path": self.blocked_path,
            "writable_roots": list(self.writable_roots_checked),
            "message": str(self),
        }


@dataclass(frozen=True)
class FsTarget:
    """A canonicalized target: what the caller asked for, and where it lands.

    ``target_key`` is the physically resolved path (realpath on the host,
    reparse-resolved on Windows).  Mutations are delegated against the freshly
    resolved key so the checked identity is the mutated one.
    """

    display_path: str
    target_key: str
    windows: bool
    fenced: bool = True
    exists: bool = False


@dataclass(frozen=True)
class FsWriteOutcome:
    path: str
    bytes_written: int
    created: bool


@dataclass(frozen=True)
class FsEditOutcome:
    path: str
    replacements: int
    bytes_written: int


@dataclass(frozen=True)
class FsDeleteOutcome:
    path: str
    existed: bool


@dataclass(frozen=True)
class FsMoveOutcome:
    source: str
    destination: str


@dataclass(frozen=True)
class FsMkdirOutcome:
    path: str
    created: bool


@dataclass(frozen=True)
class FsPatchOutcome:
    """A unified-diff patch applied atomically to one checked file."""

    path: str
    hunks_applied: int
    lines_added: int
    lines_removed: int
    bytes_written: int
    drifted_hunks: int = 0

    def as_payload(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "hunks_applied": self.hunks_applied,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
            "bytes_written": self.bytes_written,
            "drifted_hunks": self.drifted_hunks,
        }


class FsPatchError(FsSandboxError):
    """A unified diff cannot be applied without guessing.

    The original file is untouched: parsing, validation and the context/line
    matching all happen in memory before :meth:`SandboxedFileSystem.patch_text`
    publishes a single atomic replacement.
    """

    code = "FS_PATCH_REJECTED"

    def __init__(
        self,
        message: str,
        *,
        hunk_index: int | None = None,
        expected_start: int | None = None,
        found_start: int | None = None,
        reason: str = "context_mismatch",
    ) -> None:
        super().__init__(message)
        self.hunk_index = hunk_index
        self.expected_start = expected_start
        self.found_start = found_start
        self.reason = reason

    def as_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "hunk_index": self.hunk_index,
            "expected_start": self.expected_start,
            "found_start": self.found_start,
            "reason": self.reason,
            "message": str(self),
        }


@dataclass(frozen=True)
class PatchHunk:
    """One ``@@`` hunk: where it claims to land and the exact lines it expects."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    added_lines: int = 0
    removed_lines: int = 0
    context_before: int = 0
    context_after: int = 0
    section: str = ""


_HUNK_HEADER = re.compile(
    r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@(.*)$"
)


def _split_patch_lines(text: str) -> list[str]:
    if "\r\n" in text:
        text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def parse_unified_diff(patch: object) -> tuple[PatchHunk, ...]:
    """Parse the ``@@`` hunks of a unified diff, rejecting malformed input.

    File headers (``---``/``+++``/``Index:``/``diff ...``) are consumed and
    ignored: the caller already selected the target file, and trusting a header
    path over the caller's checked path would let a patch redirect a fenced
    write.  A patch with no hunk is rejected rather than silently applied.
    """
    if not isinstance(patch, str):
        raise FsPatchError("patch must be a string", reason="invalid_patch")
    lines = _split_patch_lines(patch)
    hunks: list[PatchHunk] = []
    index = 0
    section = ""
    while index < len(lines):
        line = lines[index]
        if line.startswith("@@"):
            match = _HUNK_HEADER.match(line)
            if match is None:
                raise FsPatchError(
                    f"malformed hunk header at patch line {index + 1}: {line!r}",
                    hunk_index=len(hunks),
                    reason="malformed_header",
                )
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            remainder = match.group(5).strip()
            if remainder:
                section = remainder
            index += 1
            old_body: list[str] = []
            new_body: list[str] = []
            context_before = 0
            context_after = 0
            added_lines = 0
            removed_lines = 0
            seen_change = False
            while index < len(lines) and not lines[index].startswith("@@"):
                body_line = lines[index]
                index += 1
                if body_line.startswith("---") and not hunks:
                    # A file header only ever appears before the first hunk.
                    break
                if body_line.startswith(("--- ", "+++ ", "diff --git ")) and hunks:
                    raise FsPatchError(
                        "patch spans more than one file; apply one file's patch per call",
                        hunk_index=len(hunks),
                        reason="multi_file_patch",
                    )
                if body_line.startswith("+++") and not hunks:
                    continue
                if body_line.startswith("diff "):
                    continue
                if body_line.startswith("\\"):
                    # "\ No newline at end of file": a marker, not content.
                    continue
                if body_line == "":
                    # Some producers drop the leading space on a blank context
                    # line; treat it as context only while counts still allow it.
                    body_line = " "
                marker, content = body_line[0], body_line[1:]
                if marker == " ":
                    old_body.append(content)
                    new_body.append(content)
                    if not seen_change:
                        context_before += 1
                    context_after += 1 if seen_change else 0
                elif marker == "-":
                    old_body.append(content)
                    removed_lines += 1
                    seen_change = True
                elif marker == "+":
                    new_body.append(content)
                    added_lines += 1
                    seen_change = True
                else:
                    raise FsPatchError(
                        f"unsupported patch line {index}: {body_line!r}",
                        hunk_index=len(hunks),
                        reason="malformed_body",
                    )
            if len(old_body) != old_count:
                raise FsPatchError(
                    f"hunk {len(hunks)} declares -{old_start},{old_count} but carries "
                    f"{len(old_body)} old line(s)",
                    hunk_index=len(hunks),
                    expected_start=old_start,
                    reason="count_mismatch",
                )
            if len(new_body) != new_count:
                raise FsPatchError(
                    f"hunk {len(hunks)} declares +{new_start},{new_count} but carries "
                    f"{len(new_body)} new line(s)",
                    hunk_index=len(hunks),
                    expected_start=old_start,
                    reason="count_mismatch",
                )
            hunks.append(PatchHunk(
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                old_lines=tuple(old_body),
                new_lines=tuple(new_body),
                added_lines=added_lines,
                removed_lines=removed_lines,
                context_before=context_before,
                context_after=context_after,
                section=section,
            ))
            continue
        index += 1
    if not hunks:
        raise FsPatchError(
            "patch contains no unified-diff hunks (expected '@@ -a,b +c,d @@')",
            reason="no_hunks",
        )
    return tuple(hunks)


def _find_hunk_position(
    lines: list[str], expected: int, block: tuple[str, ...], index: int
) -> tuple[int, bool]:
    """Locate *block* near *expected*; return ``(line_index, drifted)``.

    The claimed start is authoritative only when it actually matches.  When it
    does not, an exact, unique match elsewhere in the file is accepted as a
    line-number drift; two candidate matches are ambiguous and rejected, which
    is the only safe answer without a user decision.
    """
    if not block:
        return max(0, expected), False
    span = len(block)
    if 0 <= expected <= len(lines) - span and tuple(lines[expected:expected + span]) == block:
        return expected, False
    candidates = [
        offset for offset in range(0, max(0, len(lines) - span) + 1)
        if tuple(lines[offset:offset + span]) == block
    ]
    if not candidates:
        raise FsPatchError(
            f"hunk {index} context was not found in the file (expected near line "
            f"{expected + 1})",
            hunk_index=index,
            expected_start=expected + 1,
            reason="context_mismatch",
        )
    if len(candidates) > 1:
        raise FsPatchError(
            f"hunk {index} context matches {len(candidates)} places; refusing to guess "
            f"(lines {', '.join(str(item + 1) for item in candidates[:6])})",
            hunk_index=index,
            expected_start=expected + 1,
            reason="ambiguous_context",
        )
    return candidates[0], True


def apply_unified_diff(text: str, hunks: Sequence[PatchHunk]) -> tuple[str, int, int, int]:
    """Apply already-validated hunks to *text* in memory.

    Returns ``(updated_text, lines_added, lines_removed, drifted_hunks)``.  The
    caller publishes the result atomically; a rejection here has touched
    nothing.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    normalized = text.replace("\r\n", "\n")
    ends_with_newline = normalized.endswith("\n") or normalized == ""
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    cursor = 0
    output: list[str] = []
    drifted = 0
    for index, hunk in enumerate(hunks):
        expected = max(0, hunk.old_start - 1)
        position, moved = _find_hunk_position(lines, expected, hunk.old_lines, index)
        if moved:
            drifted += 1
        if position < cursor:
            raise FsPatchError(
                f"hunk {index} would apply before the previous hunk (overlapping hunks)",
                hunk_index=index,
                expected_start=hunk.old_start,
                found_start=position + 1,
                reason="overlapping_hunks",
            )
        output.extend(lines[cursor:position])
        output.extend(hunk.new_lines)
        cursor = position + len(hunk.old_lines)
    output.extend(lines[cursor:])
    added = sum(hunk.added_lines for hunk in hunks)
    removed = sum(hunk.removed_lines for hunk in hunks)
    body = "\n".join(output)
    if ends_with_newline and output:
        body += "\n"
    if newline == "\r\n":
        body = body.replace("\n", "\r\n")
    return body, added, removed, drifted


# --- containment primitives (DSH src/containment.ts) ------------------------


def is_missing(error: object) -> bool:
    """Whether *error* means "no such entry / not a directory".

    Accepts an exception, an errno integer or an ``OSError`` subclass instance,
    mirroring DSH's ``isMissing`` (ENOENT + ENOTDIR only).
    """
    if isinstance(error, int):
        return error in _MISSING_ERRNOS
    if isinstance(error, BaseException):
        return getattr(error, "errno", None) in _MISSING_ERRNOS
    return False


def comparable_path(path: str, case_sensitive: bool) -> str:
    """The spelling used for lexical comparison."""
    return path if case_sensitive else path.lower()


def path_style_is_windows(path: str) -> bool:
    """Infer the path dialect from the spelling itself.

    A drive/UNC prefix or a backslash separator means Windows.  A pure
    ``/``-separated spelling is POSIX even on a Windows host, because that is
    how remote SSH workspace paths arrive.
    """
    if not path:
        return os.name == "nt"
    if _WINDOWS_ABSOLUTE.match(path):
        return True
    if "\\" in path:
        return True
    return False


def _coerce_path_text(value: object) -> object:
    """Accept ``str`` and ``os.PathLike`` targets; leave everything else alone."""
    if isinstance(value, str) or value is None:
        return value
    if isinstance(value, os.PathLike):
        return os.fsdecode(os.fspath(value))
    return value


def _path_module(windows: bool):
    return ntpath if windows else posixpath


def _infer_windows(path: str, base: str | None = None) -> bool:
    """Path dialect for a spelling that may be relative.

    A relative spelling carries no dialect of its own, so it inherits the
    anchor's spelling and, failing that, the host convention.
    """
    if _WINDOWS_ABSOLUTE.match(path) or "\\" in path:
        return True
    if path.startswith("/"):
        return False
    if isinstance(base, str) and base:
        if _WINDOWS_ABSOLUTE.match(base) or "\\" in base:
            return True
        if base.startswith("/"):
            return False
    return os.name == "nt"


def is_lexically_under(
    path: str,
    root: str,
    case_sensitive: bool | None = None,
    *,
    windows: bool | None = None,
) -> bool:
    """Whether *path* equals *root* or lies textually beneath it.

    Purely lexical: no filesystem access, no symlink resolution.  Both
    spellings are normalized with their dialect's ``normpath`` first, so
    ``a/../b`` and ``a\\..\\b`` compare as ``b``.
    """
    if windows is None:
        windows = path_style_is_windows(path) or path_style_is_windows(root)
    if case_sensitive is None:
        # The spelling decides: a Windows path is case-insensitive, a POSIX
        # path is not — including when the POSIX path is inspected on Windows.
        case_sensitive = not windows
    mod = _path_module(windows)
    normalized_path = mod.normpath(path)
    normalized_root = mod.normpath(root)
    target = comparable_path(normalized_path, case_sensitive)
    base = comparable_path(normalized_root, case_sensitive)
    if target == base:
        return True
    separator = mod.sep
    prefix = base if base.endswith(separator) else base + separator
    return target.startswith(prefix)


def stat_if_present(path: str) -> os.stat_result | None:
    """``os.stat`` that returns ``None`` for a missing path.

    Follows links (identity is what containment compares).  Any other failure
    is re-raised as :class:`FsSandboxError` carrying the errno, like DSH's
    ``statIfPresent``.
    """
    try:
        return os.stat(path)
    except OSError as exc:
        if is_missing(exc):
            return None
        raise FsSandboxError(f"stat failed for {path!r}: {exc}") from exc


def same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    """Whether two stats describe the same filesystem object.

    On filesystems that do not report a real inode number (``st_ino == 0``,
    e.g. some FAT/network shares) identity is unknowable, so this returns
    ``False`` rather than a guess that could widen containment.
    """
    left_ino = getattr(left, "st_ino", 0) or 0
    right_ino = getattr(right, "st_ino", 0) or 0
    if not left_ino or not right_ino:
        return False
    return left.st_dev == right.st_dev and left_ino == right_ino


def is_path_under(
    path: str,
    root: str,
    case_sensitive: bool | None = None,
    *,
    windows: bool | None = None,
    physical: bool = True,
) -> bool:
    """Whether *path* is *root* or beneath it.

    Lexical containment is the fast path.  When the spellings differ, the
    target's existing ancestors are walked and compared by filesystem identity
    with the root — that is what recognizes Windows 8.3 aliases, case variants
    and junction targets without weakening containment to a text approximation.

    ``physical=False`` restricts the answer to the lexical check (used for
    remote POSIX paths, where local ``stat`` means nothing).
    """
    if is_lexically_under(path, root, case_sensitive, windows=windows):
        return True
    if not physical:
        return False
    if windows is None:
        windows = path_style_is_windows(path) or path_style_is_windows(root)
    mod = _path_module(windows)
    root_info = stat_if_present(root)
    if root_info is None:
        return False
    ancestor = mod.normpath(path)
    seen: set[str] = set()
    while True:
        if ancestor in seen:
            return False
        seen.add(ancestor)
        ancestor_info = stat_if_present(ancestor)
        if ancestor_info is not None and same_identity(ancestor_info, root_info):
            return True
        parent = mod.dirname(ancestor)
        if parent == ancestor:
            return False
        ancestor = parent


# --- Windows reparse-point resolution (Atlas beyond-DSH point A) ------------


def _strip_extended_prefix(path: str) -> str:
    """Turn ``\\\\?\\D:\\x`` / ``\\\\?\\UNC\\server\\share`` into normal spellings."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[len("\\\\?\\UNC\\"):]
    for prefix in _EXTENDED_PREFIXES:
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _iter_windows_components(path: str) -> Iterable[str]:
    """Yield successive existing-or-not components: ``D:\\``, ``D:\\a``, ..."""
    drive, tail = ntpath.splitdrive(ntpath.normpath(path))
    current = drive + ntpath.sep if drive else ntpath.sep
    for part in tail.split(ntpath.sep):
        if part in {"", "."}:
            continue
        current = ntpath.join(current, part)
        yield current


def _read_link_target(link_path: str) -> str | None:
    """Best-effort target of a symlink or NTFS junction, as a normal path."""
    try:
        raw = os.readlink(link_path)
    except OSError:
        return None
    raw = _strip_extended_prefix(raw)
    if not raw:
        return None
    if ntpath.isabs(raw):
        return raw
    return ntpath.join(ntpath.dirname(link_path), raw)


def _first_reparse_component(path: str) -> tuple[str, str] | None:
    """First reparse point on the path, with its resolved target."""
    for component in _iter_windows_components(path):
        try:
            info = os.lstat(component)
        except OSError as exc:
            # A missing tail cannot contain further links.
            if is_missing(exc):
                return None
            raise FsSandboxError(f"lstat failed for {component!r}: {exc}") from exc
        tag = getattr(info, "st_reparse_tag", 0) or 0
        if tag in _REPARSE_LINK_TAGS or stat_module.S_ISLNK(info.st_mode):
            target = _read_link_target(component)
            if target is not None:
                return component, target
    return None


def resolve_reparse_points(
    path: str,
    *,
    max_links: int = _MAX_REPARSE_LINKS,
) -> str:
    """Resolve NTFS junctions and symlinks component by component.

    ``os.path.realpath`` already follows junctions on current CPython, but this
    is the explicit, testable pass the security property is stated against: no
    reparse point may remain unresolved in the returned path.  Links are
    followed one at a time with a hard budget, then ``realpath`` finishes the
    job (including normalizing case to the on-disk spelling).

    Non-Windows hosts, and non-Windows path spellings, fall through to plain
    lexical normalization: a POSIX remote path must not be mangled by a local
    Windows ``realpath``.
    """
    if os.name != "nt" or not path_style_is_windows(path):
        return _path_module(path_style_is_windows(path)).normpath(path)
    resolved = ntpath.normpath(path)
    for _ in range(max_links):
        hit = _first_reparse_component(resolved)
        if hit is None:
            break
        link_path, target = hit
        # Replace ONLY the link component: everything below it stays and lands
        # under the link's target.
        tail = resolved[len(link_path):].lstrip("\\/")
        resolved = ntpath.normpath(ntpath.join(target, tail) if tail else target)
    else:
        # Budget exhausted: fall back to the OS resolver, which detects loops.
        return os.path.realpath(resolved)
    resolved = os.path.realpath(resolved)
    # A junction may have been swapped in between the walk and realpath; walk
    # once more so the invariant "no reparse point remains" is actually true.
    for _ in range(max_links):
        hit = _first_reparse_component(resolved)
        if hit is None:
            return resolved
        link_path, target = hit
        tail = resolved[len(link_path):].lstrip("\\/")
        resolved = ntpath.normpath(ntpath.join(target, tail) if tail else target)
        resolved = os.path.realpath(resolved)
    return os.path.realpath(resolved)


def canonicalize_path(
    path: object,
    *,
    base: str | None = None,
    windows: bool | None = None,
    physical: bool = True,
) -> str:
    """Canonical spelling of *path* for containment decisions.

    Relative spellings are joined onto *base* (default: the process cwd), which
    is the same resolution DSH performs before fencing.  ``physical=False``
    keeps the result lexical — the only sound option for a path belonging to a
    remote execution world.
    """
    path = _coerce_path_text(path)
    if not isinstance(path, str) or not path or "\x00" in path:
        raise FsSandboxError("filesystem target must be a non-empty path without NUL bytes")
    if windows is None:
        windows = _infer_windows(path, base)
    mod = _path_module(windows)
    candidate = path
    if not mod.isabs(candidate):
        anchor = base if base is not None else os.getcwd()
        if not isinstance(anchor, str) or not mod.isabs(anchor):
            raise FsSandboxError(f"cannot resolve relative path {path!r} without an absolute base")
        candidate = mod.join(anchor, candidate)
    candidate = mod.normpath(candidate)
    if not physical:
        return candidate
    host_windows = os.name == "nt"
    if windows and not host_windows:
        # No local Windows filesystem to inspect; the remote side must resolve.
        return candidate
    if not windows and host_windows:
        # Remote POSIX path: local realpath would reinterpret separators.
        return candidate
    if windows:
        return resolve_reparse_points(candidate)
    return os.path.realpath(candidate)


# --- writable roots ---------------------------------------------------------


def platform_temp_roots() -> tuple[str, ...]:
    """Platform temporary areas that ``workspace-write`` also permits.

    DSH adds these from its shared ``writableRoots`` policy; Atlas mirrors that
    so build tools writing to ``%TEMP%`` keep working.  The entries are
    absolute already-existing directories, deduplicated by spelling.
    """
    candidates: list[str] = []
    try:
        candidates.append(tempfile.gettempdir())
    except (OSError, FileNotFoundError):
        pass
    for key in ("TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            candidates.append(value)
    roots: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        if not os.path.isabs(candidate):
            continue
        if not os.path.isdir(candidate):
            continue
        key = os.path.normcase(os.path.realpath(candidate))
        if key in seen:
            continue
        seen.add(key)
        roots.append(candidate)
    return tuple(roots)


def writable_roots(
    policy: SandboxExecutionPolicy,
    *,
    temp_roots: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Every root a ``workspace-write`` mutation may touch.

    The workspace root always comes first; explicit additional grants follow;
    platform temp areas are appended (unless *temp_roots* overrides them, which
    tests use to keep the grant set deterministic).  ``read-only`` and
    ``danger-full-access`` have no meaningful root set and return the declared
    workspace for rendering only.
    """
    if policy.mode not in SANDBOX_MODES:
        raise FsSandboxError(f"unknown sandbox mode: {policy.mode!r}")
    roots: list[str] = [policy.workspace_root]
    roots.extend(policy.additional_writable_roots or ())
    if policy.mode == "workspace-write":
        roots.extend(platform_temp_roots() if temp_roots is None else temp_roots)
    deduped: list[str] = []
    seen: set[str] = set()
    for root in roots:
        if not isinstance(root, str) or not root:
            continue
        case_sensitive = not path_style_is_windows(root)
        folded = comparable_path(root, case_sensitive=case_sensitive)
        if folded in seen:
            continue
        seen.add(folded)
        deduped.append(root)
    return tuple(deduped)


# --- the enforcing backend --------------------------------------------------


class SandboxedFileSystem:
    """Policy-fenced filesystem operations over a local execution world.

    Reads pass through untouched in every mode (the policy only governs
    mutation).  Mutations re-canonicalize immediately before delegating so the
    path that was checked is the path that is written.  The default mode is a
    capability fact only: callers may supply a per-call
    :class:`~atlas.safety.sandbox_policy.SandboxExecutionPolicy`.
    """

    def __init__(
        self,
        policy: SandboxExecutionPolicy | None = None,
        *,
        resolve_policy: Callable[[], SandboxExecutionPolicy] | None = None,
        base: str | None = None,
        case_sensitive: bool | None = None,
        temp_roots: Sequence[str] | None = None,
    ) -> None:
        self._policy = policy
        self._resolve_policy = resolve_policy
        self._base = base
        self._case_sensitive = case_sensitive
        self._temp_roots = temp_roots

    # -- policy plumbing --------------------------------------------------

    @property
    def sandbox_mode(self) -> str:
        return self._policy_for(None).mode

    def _policy_for(self, policy: SandboxExecutionPolicy | None) -> SandboxExecutionPolicy:
        if policy is not None:
            if policy.mode not in SANDBOX_MODES:
                raise FsSandboxError(f"unknown sandbox mode: {policy.mode!r}")
            return policy
        if self._resolve_policy is not None:
            return self._resolve_policy()
        if self._policy is not None:
            return self._policy
        raise FsSandboxError("no sandbox policy was supplied and none can be resolved")

    def _roots_for(self, policy: SandboxExecutionPolicy) -> tuple[str, ...]:
        return writable_roots(policy, temp_roots=self._temp_roots)

    def _case_sensitive_for(self, windows: bool) -> bool:
        if self._case_sensitive is not None:
            return self._case_sensitive
        return not windows

    # -- canonicalization + fence ----------------------------------------

    def canonical_target(
        self,
        path: object,
        *,
        base: str | None = None,
        physical: bool = True,
    ) -> FsTarget:
        """Canonicalize without applying the fence (used for reads and tests)."""
        anchor = base if base is not None else self._base
        path = _coerce_path_text(path)
        windows = _infer_windows(path, anchor) if isinstance(path, str) and path else None
        key = canonicalize_path(path, base=anchor, windows=windows, physical=physical)
        exists = False
        if physical and (windows is None or windows == (os.name == "nt")):
            try:
                exists = os.path.exists(key)
            except OSError:
                exists = False
        return FsTarget(
            display_path=str(path),
            target_key=key,
            windows=bool(path_style_is_windows(key)),
            fenced=True,
            exists=exists,
        )

    def check_target(
        self,
        path: object,
        policy: SandboxExecutionPolicy | None = None,
        *,
        operation: str = "write",
        base: str | None = None,
    ) -> FsTarget:
        """Apply the fence and return the canonical target to operate on.

        Raises :class:`FsSandboxDenied` when the mode or the containment rules
        refuse the mutation.
        """
        resolved_policy = self._policy_for(policy)
        mode = resolved_policy.mode
        coerced = _coerce_path_text(path)
        display = coerced if isinstance(coerced, str) else str(path)
        if mode == "danger-full-access":
            target = self.canonical_target(path, base=base)
            return FsTarget(
                display_path=target.display_path,
                target_key=target.target_key,
                windows=target.windows,
                fenced=False,
                exists=target.exists,
            )
        if mode == "read-only":
            raise FsSandboxDenied(
                f"cannot {operation} {display!r}: file access denied under read-only mode",
                operation=operation,
                mode=mode,
                path=display,
                writable_roots_checked=(),
            )
        fresh = self.canonical_target(path, base=base)
        roots = self._roots_for(resolved_policy)
        case_sensitive = self._case_sensitive_for(fresh.windows)
        # Identity comparison only means something when the path dialect is the
        # host's own; a remote POSIX spelling must not be stat'ed locally.
        physical_fallback = fresh.windows == (os.name == "nt")
        for root in roots:
            root_key = canonicalize_path(root, base=base, windows=fresh.windows)
            if is_path_under(
                fresh.target_key, root_key, case_sensitive, physical=physical_fallback
            ):
                return fresh
        raise FsSandboxDenied(
            f"cannot {operation} {display!r}: file access denied under "
            f"{mode} mode (resolved outside {len(roots)} writable root(s))",
            operation=operation,
            mode=mode,
            path=display,
            blocked_path=fresh.target_key,
            writable_roots_checked=roots,
        )

    # -- reads (never fenced) --------------------------------------------

    def stat(
        self, path: object, *, policy: SandboxExecutionPolicy | None = None
    ) -> os.stat_result | None:
        target = self.canonical_target(path)
        return stat_if_present(target.target_key)

    def read_bytes(self, path: object, *, policy: SandboxExecutionPolicy | None = None) -> bytes:
        target = self.canonical_target(path)
        with open(target.target_key, "rb") as handle:
            return handle.read()

    def read_text(
        self,
        path: object,
        *,
        encoding: str = "utf-8",
        errors: str = "strict",
        policy: SandboxExecutionPolicy | None = None,
    ) -> str:
        target = self.canonical_target(path)
        with open(target.target_key, encoding=encoding, errors=errors) as handle:
            return handle.read()

    # -- mutations --------------------------------------------------------

    def write_text(
        self,
        path: object,
        content: str,
        *,
        encoding: str = "utf-8",
        create_only: bool = False,
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsWriteOutcome:
        if not isinstance(content, str):
            raise FsSandboxError("write content must be a string")
        target = self.check_target(path, policy, operation="write", base=base)
        existed = os.path.exists(target.target_key)
        if create_only and existed:
            raise FileExistsError(f"refusing to overwrite existing file: {target.target_key}")
        payload = content.encode(encoding)
        self._atomic_publish(target.target_key, payload)
        return FsWriteOutcome(
            path=target.target_key,
            bytes_written=len(payload),
            created=not existed,
        )

    def write_bytes(
        self,
        path: object,
        content: bytes,
        *,
        create_only: bool = False,
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsWriteOutcome:
        if not isinstance(content, (bytes, bytearray)):
            raise FsSandboxError("write content must be bytes")
        target = self.check_target(path, policy, operation="write", base=base)
        existed = os.path.exists(target.target_key)
        if create_only and existed:
            raise FileExistsError(f"refusing to overwrite existing file: {target.target_key}")
        payload = bytes(content)
        self._atomic_publish(target.target_key, payload)
        return FsWriteOutcome(
            path=target.target_key,
            bytes_written=len(payload),
            created=not existed,
        )

    def edit_text(
        self,
        path: object,
        old: str,
        new: str,
        *,
        replace_all: bool = False,
        encoding: str = "utf-8",
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsEditOutcome:
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            raise FsSandboxError("edit requires a non-empty search string and a string replacement")
        target = self.check_target(path, policy, operation="edit", base=base)
        if not os.path.isfile(target.target_key):
            raise FileNotFoundError(f"edit target does not exist: {target.target_key}")
        with open(target.target_key, encoding=encoding, newline="") as handle:
            original = handle.read()
        count = original.count(old)
        if count == 0:
            raise FsSandboxError(f"edit target text not found in {target.target_key}")
        if count > 1 and not replace_all:
            raise FsSandboxError(
                f"edit target text is not unique in {target.target_key} ({count} matches); "
                "pass replace_all=True to replace every occurrence"
            )
        updated = original.replace(old, new) if replace_all else original.replace(old, new, 1)
        payload = updated.encode(encoding)
        self._atomic_publish(target.target_key, payload)
        return FsEditOutcome(
            path=target.target_key,
            replacements=count if replace_all else 1,
            bytes_written=len(payload),
        )

    def patch_text(
        self,
        path: object,
        patch: str,
        *,
        encoding: str = "utf-8",
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsPatchOutcome:
        """Apply unified-diff hunks to one checked file, atomically.

        The fence runs first, then the whole patch is parsed and matched in
        memory.  A hunk that cannot be located exactly (context mismatch,
        ambiguous match, overlapping hunks) raises :class:`FsPatchError` and
        publishes nothing, so the original file is byte-identical afterwards.
        A unique match at a different line number is accepted as line-number
        drift and reported in :attr:`FsPatchOutcome.drifted_hunks`.
        """
        target = self.check_target(path, policy, operation="patch", base=base)
        if not os.path.isfile(target.target_key):
            raise FileNotFoundError(f"patch target does not exist: {target.target_key}")
        with open(target.target_key, encoding=encoding, newline="") as handle:
            original = handle.read()
        hunks = parse_unified_diff(patch)
        updated, added, removed, drifted = apply_unified_diff(original, hunks)
        payload = updated.encode(encoding)
        self._atomic_publish(target.target_key, payload)
        return FsPatchOutcome(
            path=target.target_key,
            hunks_applied=len(hunks),
            lines_added=added,
            lines_removed=removed,
            bytes_written=len(payload),
            drifted_hunks=drifted,
        )

    def delete_file(
        self,
        path: object,
        *,
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsDeleteOutcome:
        target = self.check_target(path, policy, operation="delete", base=base)
        # Operate on the named directory entry: removing a symlink inside the
        # roots must unlink the link, not the file it points at.
        named_entry = canonicalize_path(
            target.display_path, base=base if base is not None else self._base,
            windows=target.windows, physical=False,
        )
        if os.path.isdir(named_entry) and not os.path.islink(named_entry):
            raise IsADirectoryError(f"delete_file refuses a directory: {named_entry}")
        try:
            os.unlink(named_entry)
        except FileNotFoundError:
            return FsDeleteOutcome(path=named_entry, existed=False)
        return FsDeleteOutcome(path=named_entry, existed=True)

    def move_file(
        self,
        source: object,
        destination: object,
        *,
        overwrite: bool = False,
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsMoveOutcome:
        checked_source = self.check_target(source, policy, operation="move-source", base=base)
        checked_destination = self.check_target(
            destination, policy, operation="move-destination", base=base
        )
        source_entry = canonicalize_path(
            checked_source.display_path,
            base=base if base is not None else self._base,
            windows=checked_source.windows,
            physical=False,
        )
        destination_entry = canonicalize_path(
            checked_destination.display_path,
            base=base if base is not None else self._base,
            windows=checked_destination.windows,
            physical=False,
        )
        if os.path.isdir(destination_entry) and not os.path.islink(destination_entry):
            raise IsADirectoryError(f"move destination is a directory: {destination_entry}")
        if overwrite:
            os.replace(source_entry, destination_entry)
        else:
            os.rename(source_entry, destination_entry)
        return FsMoveOutcome(source=source_entry, destination=destination_entry)

    def make_directory(
        self,
        path: object,
        *,
        parents: bool = True,
        exist_ok: bool = True,
        policy: SandboxExecutionPolicy | None = None,
        base: str | None = None,
    ) -> FsMkdirOutcome:
        target = self.check_target(path, policy, operation="mkdir", base=base)
        existed = os.path.isdir(target.target_key)
        if parents:
            os.makedirs(target.target_key, exist_ok=exist_ok)
        else:
            os.mkdir(target.target_key)
        return FsMkdirOutcome(path=target.target_key, created=not existed)

    @staticmethod
    def _atomic_publish(path: str, payload: bytes) -> None:
        """Write *payload* via a sibling temp file + ``os.replace``.

        Publication is what the fence must observe; a partial file must never
        appear at the checked path.
        """
        parent = os.path.dirname(path) or "."
        if not os.path.isdir(parent):
            raise FileNotFoundError(f"parent directory does not exist: {parent}")
        handle_fd, temp_path = tempfile.mkstemp(dir=parent, prefix=".atlas-fs-", suffix=".tmp")
        try:
            with os.fdopen(handle_fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
