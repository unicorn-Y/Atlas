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
from .git_hygiene import (
    CommitGraphResult,
    clear_stale_git_locks,
    clear_stale_tmp_packs,
    heal_shallow_history,
    prune_stale_shallow_grafts,
    refresh_commit_graph,
    repair_broken_shallow_boundaries,
)
from .includes import IncludeCopyResult, copy_worktree_includes, include_entries
from .pack_tidy import PackTidyResult, tidy_packs
from .pool_manager import (
    LockState,
    SweepResult,
    TreeVerdict,
    Verdict,
    archive_worktree,
    classify_worktree,
    prune_tier_hours,
    sweep_pool,
    worktree_lock_is_live,
)
from .registry import WorktreeRegistry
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
    "CommitGraphResult",
    "IncludeCopyResult",
    "LockState",
    "MergePreflight",
    "PackTidyResult",
    "SweepResult",
    "TreeChange",
    "TreeVerdict",
    "Verdict",
    "WorktreeBranchUnmergedError",
    "WorktreeCommandError",
    "WorktreeDiff",
    "WorktreeDirtyError",
    "WorktreeError",
    "WorktreeManager",
    "WorktreeNotFoundError",
    "WorktreePathError",
    "WorktreeRecord",
    "WorktreeRegistry",
    "WorktreeStatus",
    "archive_worktree",
    "classify_worktree",
    "clear_stale_git_locks",
    "clear_stale_tmp_packs",
    "copy_worktree_includes",
    "heal_shallow_history",
    "include_entries",
    "prune_stale_shallow_grafts",
    "prune_tier_hours",
    "refresh_commit_graph",
    "repair_broken_shallow_boundaries",
    "sweep_pool",
    "tidy_packs",
    "worktree_lock_is_live",
]
