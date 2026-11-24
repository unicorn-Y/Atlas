"""Controlled, safety-checked Git worktree management for Atlas.

This package is additive: :class:`atlas.task_artifacts.WorktreeService` keeps its
public API (it is imported directly by ``api/run_drive.py`` and
``engine/kernel/loop.py``), and :class:`WorktreeManager` delegates creation and
removal to that same service while adding the safety checks a model-facing or
workflow-facing caller needs:

* a pinned baseline (commit/branch/tag) resolved before creation;
* pool containment and symlink checks for every path that is removed;
* explicit refusal to remove the primary checkout or a dirty worktree;
* status / diff / merge-preflight queries that never modify the repository.
"""

from .errors import (
    WORKTREE_ERROR_CODES,
    WorktreeBranchUnmergedError,
    WorktreeCommandError,
    WorktreeDirtyError,
    WorktreeError,
    WorktreeNotFoundError,
    WorktreePathError,
)
from .service import WorktreeManager
from .types import (
    CleanupResult,
    MergePreflight,
    TreeChange,
    WorktreeDiff,
    WorktreeRecord,
    WorktreeStatus,
)

__all__ = [
    "WORKTREE_ERROR_CODES",
    "CleanupResult",
    "MergePreflight",
    "TreeChange",
    "WorktreeBranchUnmergedError",
    "WorktreeCommandError",
    "WorktreeDiff",
    "WorktreeDirtyError",
    "WorktreeError",
    "WorktreeManager",
    "WorktreeNotFoundError",
    "WorktreePathError",
    "WorktreeRecord",
    "WorktreeStatus",
]
