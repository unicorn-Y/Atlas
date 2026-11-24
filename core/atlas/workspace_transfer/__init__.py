"""Authority-pinned workspace transfer target resolution."""

from atlas.workspace_transfer.targets import (
    ResolvedWorkspaceTarget,
    WorkspaceAuthority,
    assert_same_authority,
    resolve_target,
)

__all__ = [
    "ResolvedWorkspaceTarget",
    "WorkspaceAuthority",
    "assert_same_authority",
    "resolve_target",
]
