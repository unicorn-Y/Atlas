"""Write guard for Atlas's own checkout.

A coding agent that can write files can also overwrite the source tree it is
running from. On Windows that is worse than a lost build: NTFS keeps loaded
modules locked, so replacing a ``.py``/``.pyd`` under the running process can
crash it outright, and a half-written engine module makes the next start
unexplainable. The rule therefore defaults to deny for the product's own source
paths, with two hard lines that no flag moves:

* anything inside ``.git`` is always refused — the repository's own metadata is
  never a legitimate tool target;
* the decision is taken on the *resolved* path, so ``core/../core/x.py`` and a
  symlink pointing back into the tree cannot smuggle a write in.

Writes anywhere else (user workspace, temp dirs, data dir) are unaffected: this
guard protects the artifact, not the operator's files.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

#: Paths, relative to the checkout root, that make up the shipped artifact.
DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".git", "core", "scripts", "frontend/src")
_GIT_METADATA = ".git"

__all__ = [
    "DEFAULT_PROTECTED_PATHS",
    "WriteDecision",
    "check_self_repo_write",
    "find_repo_root",
    "is_self_repo_path",
]


@dataclass(frozen=True)
class WriteDecision:
    """Whether a tool may write/delete ``path``, and the rule that decided it.

    ``rule`` is a stable machine token (``git-metadata``, ``self-repo-source-tree``,
    ``self-repo-override``, ``outside-repository``, ``no-repository``,
    ``repository-root``, ``unprotected-path``) so callers can log or gate on it
    without parsing prose.
    """

    allowed: bool
    reason: str
    path: str
    rule: str
    operation: str

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "path": self.path,
            "rule": self.rule,
            "operation": self.operation,
        }


def _resolve(path: Path) -> Path:
    """Absolute path with symlinks resolved, falling back to the lexical form."""
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        try:
            return Path(os.path.abspath(path.expanduser()))
        except (OSError, ValueError):
            return path


def _within(candidate: Path, parent: Path) -> bool:
    return candidate == parent or candidate.is_relative_to(parent)


def _fold(value: str) -> str:
    """Case-fold only where the filesystem is case-insensitive."""
    return value.casefold() if os.name == "nt" else value


def find_repo_root(start: Path) -> Path | None:
    """Nearest ancestor of ``start`` (inclusive) that contains a ``.git`` entry."""
    current = _resolve(Path(start))
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / _GIT_METADATA).exists():
            return candidate
    return None


def _relative_parts(path: Path, root: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return ()


def _protected_match(relative: PurePosixPath, protected: Sequence[str]) -> str | None:
    """The protected entry (as configured) that contains ``relative``, if any."""
    parts = relative.parts
    folded = tuple(_fold(part) for part in parts)
    for entry in protected:
        normalized = _fold(str(entry).strip().strip("/").replace("\\", "/"))
        if not normalized or normalized == ".":
            continue
        wanted = tuple(normalized.split("/"))
        if len(folded) >= len(wanted) and folded[: len(wanted)] == wanted:
            return str(entry)
    return None


def check_self_repo_write(
    path: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    allow_self_repo: bool = False,
    protected: Sequence[str] = DEFAULT_PROTECTED_PATHS,
    operation: str = "write",
) -> WriteDecision:
    """Decide whether ``operation`` may touch ``path`` inside Atlas's checkout.

    ``root`` defaults to the nearest ``.git`` ancestor of ``path`` (falling back to
    the current directory's checkout). ``allow_self_repo=True`` is the caller's
    explicit opt-in for source-tree writes and still does not open ``.git``.
    """
    resolved = _resolve(Path(path))
    root_path = (
        _resolve(Path(root))
        if root is not None
        else (find_repo_root(resolved) or find_repo_root(Path.cwd()))
    )
    if root_path is None:
        return WriteDecision(
            True,
            "no Atlas checkout detected above this path",
            str(resolved),
            "no-repository",
            operation,
        )
    if not _within(resolved, root_path):
        return WriteDecision(
            True,
            "path is outside the Atlas checkout",
            str(resolved),
            "outside-repository",
            operation,
        )
    if resolved == root_path:
        return WriteDecision(
            False,
            f"refusing to {operation} the checkout root itself: {root_path}",
            str(resolved),
            "repository-root",
            operation,
        )
    parts = _relative_parts(resolved, root_path)
    if any(_fold(part) == _fold(_GIT_METADATA) for part in parts):
        return WriteDecision(
            False,
            f"refusing to {operation} inside the Git metadata directory: {resolved}",
            str(resolved),
            "git-metadata",
            operation,
        )
    relative = PurePosixPath(*parts)
    hit = _protected_match(relative, protected)
    if hit is None:
        return WriteDecision(
            True, f"path is not part of the protected source tree: {relative}", str(resolved),
            "unprotected-path", operation,
        )
    if allow_self_repo:
        return WriteDecision(
            True,
            f"caller opted into source-tree {operation}: {relative} (matched {hit})",
            str(resolved),
            "self-repo-override",
            operation,
        )
    return WriteDecision(
        False,
        f"refusing to {operation} Atlas's own source tree: {relative} (matched {hit})",
        str(resolved),
        "self-repo-source-tree",
        operation,
    )


def is_self_repo_path(
    path: str | os.PathLike[str],
    *,
    root: str | os.PathLike[str] | None = None,
    protected: Sequence[str] = DEFAULT_PROTECTED_PATHS,
) -> bool:
    """True when ``path`` is a protected path inside the checkout (``.git`` included)."""
    decision = check_self_repo_write(path, root=root, protected=protected, allow_self_repo=True)
    return decision.rule in {"git-metadata", "self-repo-override", "repository-root"}
