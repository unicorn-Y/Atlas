"""Machine-routable worktree failures."""

from __future__ import annotations

WORKTREE_ERROR_CODES = (
    "WORKTREE_INVALID_ARGUMENT",
    "WORKTREE_ALREADY_EXISTS",
    "WORKTREE_NOT_FOUND",
    "WORKTREE_PATH_UNSAFE",
    "WORKTREE_DIRTY",
    "WORKTREE_BRANCH_UNMERGED",
    "WORKTREE_PRIMARY_CHECKOUT",
    "WORKTREE_COMMAND_FAILED",
)


class WorktreeError(RuntimeError):
    """A worktree operation failed; ``code`` is stable and machine-routable."""

    code = "WORKTREE_ERROR"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class WorktreePathError(WorktreeError):
    """A requested path is outside the managed pool or escapes through a symlink."""

    code = "WORKTREE_PATH_UNSAFE"


class WorktreeDirtyError(WorktreeError):
    """The worktree has uncommitted or untracked changes and removal was not forced."""

    code = "WORKTREE_DIRTY"


class WorktreeBranchUnmergedError(WorktreeError):
    """Deleting the branch would drop commits that are not in the baseline."""

    code = "WORKTREE_BRANCH_UNMERGED"


class WorktreeNotFoundError(WorktreeError):
    """The path is not a registered worktree of the repository."""

    code = "WORKTREE_NOT_FOUND"


class WorktreeCommandError(WorktreeError):
    """A git command exited unsuccessfully."""

    code = "WORKTREE_COMMAND_FAILED"
