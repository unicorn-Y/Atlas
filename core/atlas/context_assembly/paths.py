"""Workspace-root containment shared by instruction and file-reference loading.

Every path that reaches a prompt either comes from the workspace itself (the
instruction walk) or from a caller-supplied reference. Both go through
:func:`secure_join`, which rejects, in one place and with one error type:

* NUL bytes,
* absolute paths (including Windows drive-qualified paths),
* any ``..`` component (rejected even when it would normalize back inside the
  root, so the rendered path never has to be mentally re-normalized),
* symlink escapes: the joined path is resolved and must still be inside the
  resolved workspace root.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = [
    "PathEscapeError",
    "is_within",
    "normalize_root",
    "relative_display",
    "secure_join",
]


class PathEscapeError(ValueError):
    """A caller-supplied path escapes, or may escape, the workspace root."""


def normalize_root(root: str | os.PathLike[str]) -> Path:
    """Resolve a workspace root without requiring it to exist yet."""
    try:
        return Path(root).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid workspace root: {root!r}") from exc


def is_within(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """True when ``path`` is the root itself or lives below it.

    Comparison is on resolved paths. On Windows a case-only difference may read
    as outside the root; that is the safe direction (the path is rejected).
    """
    try:
        Path(path).resolve(strict=False).relative_to(Path(root).resolve(strict=False))
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def relative_display(root: str | os.PathLike[str], path: str | os.PathLike[str]) -> str:
    """Return a POSIX, root-relative display path (``"."`` for the root)."""
    root_path = normalize_root(root)
    target = Path(path)
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        resolved = target
    try:
        relative = resolved.relative_to(root_path)
    except ValueError:
        return resolved.as_posix()
    return relative.as_posix() or "."


def secure_join(root: str | os.PathLike[str], relative: str | os.PathLike[str]) -> Path:
    """Join ``relative`` onto ``root``, refusing every escape route.

    :raises PathEscapeError: NUL byte, absolute/drive path, ``..`` component,
        or a resolved target outside the resolved root.
    """
    root_path = normalize_root(root)
    text = os.fspath(relative)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if "\x00" in text:
        raise PathEscapeError("path contains a NUL byte")
    candidate = Path(text)
    if candidate.is_absolute() or candidate.drive or candidate.root:
        raise PathEscapeError(f"absolute paths are not allowed: {text!r}")
    if any(part == ".." for part in candidate.parts):
        raise PathEscapeError(f"parent directory references are not allowed: {text!r}")
    try:
        joined = (root_path / candidate).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PathEscapeError(f"path cannot be resolved: {text!r}") from exc
    try:
        joined.relative_to(root_path)
    except ValueError as exc:
        raise PathEscapeError(f"path escapes the workspace root: {text!r}") from exc
    return joined
