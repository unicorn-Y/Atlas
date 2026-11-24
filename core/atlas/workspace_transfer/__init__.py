"""Authority-pinned workspace transfer target resolution."""

from atlas.workspace_transfer.targets import (
    ResolvedWorkspaceTarget,
    TransferConflict,
    TransferPlan,
    WorkspaceAuthority,
    assert_same_authority,
    plan_transfer,
    resolve_target,
)

__all__ = [
    "ResolvedWorkspaceTarget",
    "TransferConflict",
    "TransferPlan",
    "WorkspaceAuthority",
    "assert_same_authority",
    "plan_transfer",
    "resolve_target",
]
