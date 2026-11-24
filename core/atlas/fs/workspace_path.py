"""Strict workspace path resolution shared by every Atlas filesystem tool.

Ported contract: DSH ``packages/util/workspace-path`` (path spelling helpers) and
``packages/fs/fs-sandbox/src/containment.ts`` (canonical containment), composed on
top of Atlas' existing, already hardened primitives in
:mod:`atlas.safety.fs_sandbox`.

The invariant this module owns is deliberately narrower than the sandbox fence:

* a **mutation** path must resolve (``realpath`` / NTFS reparse points) to a
  location that is the workspace root or lies beneath it;
* a symlink or junction whose target leaves the workspace is refused *after*
  physical resolution, so a lexically-inside spelling cannot redirect a write
  outside the root;
* the refusal is typed (:class:`WorkspaceEscapeError`) and carries the lexical
  spelling, the physical target and the resolved root for diagnostics.

Reads stay unfenced by policy (the sandbox fence governs mutation only), but
callers that need a strict boundary for reads use :func:`resolve_workspace_path`
the same way.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
from dataclasses import dataclass
from typing import Any

from atlas.safety.fs_sandbox import (
    canonicalize_path,
    is_path_under,
    path_style_is_windows,
)

__all__ = [
    "WorkspaceEscapeError",
    "WorkspacePath",
    "assert_within_workspace",
    "is_within_workspace",
    "resolve_workspace_path",
    "workspace_root",
]

FS_PATH_ESCAPE = "FS_PATH_ESCAPE"


class WorkspaceEscapeError(PermissionError):
    """A path resolved outside the workspace root it was required to stay in.

    Subclasses :class:`PermissionError` so existing callers that already map
    permission failures to a structured denial keep working unchanged.
    """

    code = FS_PATH_ESCAPE

    def __init__(
        self,
        message: str,
        *,
        operation: str,
        root: str,
        path: str,
        canonical_path: str,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.root = root
        self.path = path
        self.canonical_path = canonical_path

    def as_payload(self) -> dict[str, Any]:
        """Structured refusal for approvals, logs and tool diagnostics."""
        return {
            "code": self.code,
            "operation": self.operation,
            "root": self.root,
            "path": self.path,
            "canonical_path": self.canonical_path,
            "message": str(self),
        }


@dataclass(frozen=True)
class WorkspacePath:
    """One path resolved against a workspace root.

    ``display`` keeps the caller's absolute spelling (symlinks unresolved) and
    ``canonical`` is the physical target used for I/O and observation keys, so
    two aliases of one file collapse to the same observation identity.
    """

    root: str
    display: str
    canonical: str
    relative: str
    windows: bool
    exists: bool

    @property
    def path(self) -> str:
        """The canonical path string (the value every mutation writes through)."""
        return self.canonical


def workspace_root(root: str | os.PathLike[str]) -> str:
    """Canonical spelling of a workspace root (physical, ``~`` expanded)."""
    if root is None or str(root).strip() == "":
        raise ValueError("workspace root must be a non-empty path")
    expanded = os.path.expandvars(os.path.expanduser(str(root)))
    return canonicalize_path(expanded)


def _lexical_absolute(base: str, path: str) -> str:
    """Absolute spelling that keeps the caller's symlinks for display."""
    windows = path_style_is_windows(path) or path_style_is_windows(base)
    module = ntpath if windows else posixpath
    expanded = os.path.expandvars(os.path.expanduser(path))
    if not module.isabs(expanded):
        expanded = module.join(base, expanded)
    return module.normpath(expanded)


def _relative_display(root: str, canonical: str, windows: bool) -> str:
    module = ntpath if windows else posixpath
    try:
        relative = module.relpath(canonical, root)
    except ValueError:
        # Different drives (Windows) have no relative spelling.
        return canonical.replace("\\", "/")
    if relative == os.pardir or relative.startswith(os.pardir + os.sep) or relative.startswith("../"):
        return canonical.replace("\\", "/")
    return relative.replace("\\", "/")


def resolve_workspace_path(
    root: str | os.PathLike[str],
    path: str | os.PathLike[str],
    *,
    operation: str = "access",
    allow_root: bool = False,
) -> WorkspacePath:
    """Resolve *path* and require it to stay inside *root*.

    The check runs on the **physically resolved** spelling, so a symlink or
    NTFS junction inside the workspace whose target is outside is refused even
    though its lexical spelling looks contained.

    :param root: workspace root, absolute or expanded ``~`` spelling.
    :param path: absolute path, or a path relative to *root*.
    :param operation: verb used in the refusal message (``write``, ``patch``…).
    :param allow_root: permit the root directory itself (normally refused for
        mutations so a file tool cannot replace the workspace).
    :raises WorkspaceEscapeError: when the resolved target leaves the root.
    :raises ValueError: for empty roots/paths.
    """
    root_text = str(root or "")
    path_text = str(path or "")
    if path_text.strip() == "":
        raise ValueError("path must be a non-empty string")
    canonical_root = workspace_root(root_text)
    display = _lexical_absolute(canonical_root, path_text)
    canonical = canonicalize_path(path_text, base=canonical_root)
    windows = path_style_is_windows(canonical) or path_style_is_windows(canonical_root)
    case_sensitive = None
    if not is_path_under(canonical, canonical_root, case_sensitive):
        raise WorkspaceEscapeError(
            f"cannot {operation} {display!r}: path resolves outside the workspace root "
            f"{canonical_root!r} (resolved to {canonical!r})",
            operation=operation,
            root=canonical_root,
            path=display,
            canonical_path=canonical,
        )
    if canonical == canonical_root and not allow_root:
        raise WorkspaceEscapeError(
            f"cannot {operation} {display!r}: the workspace root itself is not a file target",
            operation=operation,
            root=canonical_root,
            path=display,
            canonical_path=canonical,
        )
    exists = False
    try:
        exists = os.path.exists(canonical)
    except OSError:
        exists = False
    return WorkspacePath(
        root=canonical_root,
        display=display,
        canonical=canonical,
        relative=_relative_display(canonical_root, canonical, windows),
        windows=windows,
        exists=exists,
    )


def assert_within_workspace(
    root: str | os.PathLike[str],
    path: str | os.PathLike[str],
    *,
    operation: str = "access",
    allow_root: bool = False,
) -> str:
    """Canonical path of *path*, or :class:`WorkspaceEscapeError`."""
    return resolve_workspace_path(
        root, path, operation=operation, allow_root=allow_root,
    ).canonical


def is_within_workspace(root: str | os.PathLike[str], path: str | os.PathLike[str]) -> bool:
    """Whether *path* physically resolves to *root* or beneath it."""
    try:
        canonical_root = workspace_root(root)
        canonical = canonicalize_path(str(path), base=canonical_root)
    except (OSError, ValueError):
        return False
    return is_path_under(canonical, canonical_root)
