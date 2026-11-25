"""Atlas stage pipeline: sequential handoff, retry/timeout and reverse rollback.

This package is independent of the chat transports (including the Teams chat
adapter): it only orchestrates ``StageSpec`` handlers over a shared context, so
any feature that needs a recoverable multi-step run can reuse it.
"""

from __future__ import annotations

from atlas.team.pipeline.models import (
    TERMINAL_STATUSES,
    PipelineRun,
    PipelineSpec,
    PipelineStatus,
    StageHandler,
    StageResult,
    StageRollback,
    StageSpec,
    new_run_id,
)
from atlas.team.pipeline.pipeline import TeamsPipeline
from atlas.team.pipeline.runtime import PipelineRuntime
from atlas.team.pipeline.store import PipelineRunStore

__all__ = [
    "PipelineRun",
    "PipelineRunStore",
    "PipelineRuntime",
    "PipelineSpec",
    "PipelineStatus",
    "StageHandler",
    "StageResult",
    "StageRollback",
    "StageSpec",
    "TERMINAL_STATUSES",
    "TeamsPipeline",
    "new_run_id",
]
