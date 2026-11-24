"""Result contracts for the controlled worktree manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CleanupResult",
    "MergePreflight",
    "TreeChange",
    "WorktreeDiff",
    "WorktreeRecord",
    "WorktreeStatus",
]


@dataclass(frozen=True)
class WorktreeRecord:
    """An isolated checkout created from a pinned baseline."""

    path: str
    branch: str
    base_branch: str
    base_commit: str
    repository_root: str
    conversation_id: str
    base_dirty: bool = False


@dataclass(frozen=True)
class WorktreeStatus:
    """Current state of one managed worktree, relative to its baseline."""

    path: str
    branch: str
    base_branch: str
    head: str
    ahead: int
    behind: int
    dirty: bool
    changed_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    main: bool = False


@dataclass(frozen=True)
class TreeChange:
    """One file difference between a worktree and its baseline."""

    path: str
    status: str  # added | modified | deleted | renamed | typechanged | untracked
    added: int = 0
    deleted: int = 0
    binary: bool = False
    old_path: str | None = None


@dataclass(frozen=True)
class WorktreeDiff:
    """Structured diff summary of a worktree against its baseline."""

    path: str
    base: str
    branch: str
    files: list[TreeChange] = field(default_factory=list)
    total: int = 0
    added: int = 0
    deleted: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "base": self.base,
            "branch": self.branch,
            "total": self.total,
            "added": self.added,
            "deleted": self.deleted,
            "files": [
                {
                    "path": change.path,
                    "status": change.status,
                    "added": change.added,
                    "deleted": change.deleted,
                    "binary": change.binary,
                    **({"old_path": change.old_path} if change.old_path else {}),
                }
                for change in self.files
            ],
        }


@dataclass(frozen=True)
class MergePreflight:
    """Read-only answer to "what would merging this worktree do?"."""

    mergeable: bool
    branch: str
    base: str
    ahead: int
    behind: int
    conflicts: list[str] = field(default_factory=list)
    base_dirty: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class CleanupResult:
    """Outcome of a safety-checked worktree removal."""

    path: str
    removed: bool
    branch: str
    branch_deleted: bool
    reason: str | None = None
