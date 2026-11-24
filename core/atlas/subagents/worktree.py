"""Isolated per-child working directories with an injected base.

A child that may write files gets its own directory. Binding is deliberately
cautious: the binding records which repository it belongs to, only ever removes
a directory it created *itself* and only when that directory is a strict
descendant of the injected base. The repository root is therefore unreachable
by construction, not by a later check the caller could skip.

The base is injected (``ATLAS_SUBAGENT_WORKTREE_BASE`` or an explicit path) so
tests use ``tmp_path`` and deployments use a temp root instead of the user's
repository. ``atlas.agent.subagent_worktree`` remains the git-worktree owner;
this class is the provider-seam abstraction that a handle can release without
importing git.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from atlas.subagents.errors import WorktreeBindingError

__all__ = ["WorktreeBinding", "default_worktree_base"]

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
_BASE_ENV = "ATLAS_SUBAGENT_WORKTREE_BASE"
MAX_NAME = 64


def default_worktree_base() -> Path:
    """Process-wide default base: a temp directory, never the repository."""
    override = os.environ.get(_BASE_ENV, "")
    if override.strip():
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / "atlas-subagent-worktrees"


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - unresolvable paths fail closed below
        return path.absolute()


def _inside(base: Path, path: Path) -> bool:
    """Whether ``path`` is a strict descendant of ``base`` (never equal)."""
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return _resolved(path) != _resolved(base)


class WorktreeBinding:
    """One child's isolated directory and the rule that releases it.

    ``repo`` is recorded for provenance only: it is never written to or
    removed. ``release()`` deletes only a binding this process created and only
    inside ``base``; anything else is forgotten and reported as not removed.
    Both ``release()`` and ``forget()`` are idempotent.
    """

    def __init__(self, *, repo: str, path: str, base: str, created: bool) -> None:
        if not str(repo or "").strip():
            raise WorktreeBindingError("worktree binding requires a repository root")
        if not str(path or "").strip():
            raise WorktreeBindingError("worktree binding requires a path")
        if not str(base or "").strip():
            raise WorktreeBindingError("worktree binding requires a base directory")
        path_obj, base_obj = Path(path), Path(base)
        if _resolved(path_obj) == _resolved(Path(repo)):
            raise WorktreeBindingError(
                "worktree binding must not point at the repository root",
                code="worktree_is_repository",
            )
        if created and not _inside(base_obj, path_obj):
            raise WorktreeBindingError(
                "a created worktree must live inside the injected base",
                code="worktree_outside_base",
            )
        self._repo = str(repo)
        self._path = str(path_obj)
        self._base = str(base_obj)
        self._created = bool(created)
        self._bound = True
        self._release_count = 0

    # -- construction --

    @classmethod
    def create(
        cls, *, repo: str, name: str, base: str | Path | None = None,
    ) -> WorktreeBinding:
        """Create ``<base>/<name>`` for ``repo`` and return its binding."""
        safe = _UNSAFE.sub("-", str(name or "").strip()).strip("-")[:MAX_NAME]
        if not safe:
            raise WorktreeBindingError("worktree name is required", code="worktree_name_invalid")
        base_dir = Path(base) if base is not None else default_worktree_base()
        path = base_dir / safe
        if path.exists():
            path = base_dir / f"{safe}-{uuid.uuid4().hex[:8]}"
        base_dir.mkdir(parents=True, exist_ok=True)
        path.mkdir(parents=True, exist_ok=False)
        return cls(repo=str(repo), path=str(path), base=str(base_dir), created=True)

    @classmethod
    def adopt(cls, *, repo: str, path: str, base: str | Path) -> WorktreeBinding:
        """Bind an existing directory without taking deletion authority."""
        return cls(repo=str(repo), path=str(path), base=str(base), created=False)

    # -- state --

    @property
    def bound(self) -> bool:
        """Whether this binding still holds a directory."""
        return self._bound

    @property
    def path(self) -> str:
        return self._path

    @property
    def repo(self) -> str:
        return self._repo

    @property
    def created(self) -> bool:
        """Whether this process created the directory (and may remove it)."""
        return self._created

    @property
    def release_count(self) -> int:
        """How many times ``release()`` actually removed a directory."""
        return self._release_count

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self._path,
            "repo": self._repo,
            "base": self._base,
            "created": self._created,
            "bound": self._bound,
        }

    # -- teardown --

    def release(self) -> bool:
        """Remove the directory when this binding created it inside its base.

        Returns ``True`` only when a directory was actually deleted. A binding
        that adopted a path, or whose path drifted outside the base, is
        forgotten without touching the filesystem.
        """
        if not self._bound:
            return False
        removable = (
            self._created
            and _inside(Path(self._base), Path(self._path))
            and _resolved(Path(self._path)) != _resolved(Path(self._repo))
        )
        self._bound = False
        if not removable:
            return False
        shutil.rmtree(self._path, ignore_errors=True)
        self._release_count += 1
        return True

    def forget(self) -> dict[str, Any]:
        """Drop the binding without deleting anything; returns what was held."""
        snapshot = self.as_dict()
        self._bound = False
        return snapshot

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"WorktreeBinding(path={self._path!r}, created={self._created}, bound={self._bound})"
