"""Models for the Atlas stage pipeline (sequential handoff + rollback).

The pipeline package is deliberately independent of any chat transport: a
``PipelineSpec`` is a list of ``StageSpec`` objects, each with an async handler
and an optional async rollback.  A run carries the shared ``context`` that
stages append their outputs to (the handoff), the per-stage results and — when
something goes wrong — the failure plus every rollback failure, so the sqlite
store can keep a complete audit trail.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

StageHandler = Callable[[dict[str, Any]], Awaitable[Any]]
StageRollback = Callable[[dict[str, Any]], Awaitable[None] | None]


class PipelineStatus(StrEnum):
    """Lifecycle of one pipeline run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


TERMINAL_STATUSES = frozenset(
    {PipelineStatus.SUCCEEDED, PipelineStatus.FAILED, PipelineStatus.ROLLED_BACK}
)


def new_run_id() -> str:
    return "run-" + uuid.uuid4().hex[:16]


@dataclass(slots=True)
class StageSpec:
    """One pipeline stage: what to run, how to undo it, and its bounds."""

    name: str
    handler: StageHandler
    rollback: StageRollback | None = None
    retryable: bool = True
    timeout_s: float = 0.0

    def __post_init__(self) -> None:
        if not str(self.name or "").strip():
            raise ValueError("StageSpec.name is required")
        if not callable(self.handler):
            raise ValueError(f"StageSpec({self.name}).handler must be callable")
        if self.rollback is not None and not callable(self.rollback):
            raise ValueError(f"StageSpec({self.name}).rollback must be callable")
        self.timeout_s = max(0.0, float(self.timeout_s or 0.0))


@dataclass(slots=True)
class PipelineSpec:
    """An ordered pipeline definition."""

    id: str
    name: str
    stages: list[StageSpec] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not str(self.id or "").strip():
            raise ValueError("PipelineSpec.id is required")
        if not self.stages:
            raise ValueError(f"PipelineSpec({self.id}) needs at least one stage")
        names = [stage.name for stage in self.stages]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"PipelineSpec({self.id}) has duplicate stages: {duplicates}")

    @property
    def stage_names(self) -> list[str]:
        return [stage.name for stage in self.stages]


@dataclass(slots=True)
class StageResult:
    """Outcome of one stage execution (all attempts included)."""

    name: str
    ok: bool = False
    output: Any = None
    error: str = ""
    attempts: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0

    @property
    def duration_s(self) -> float:
        if not self.started_at or not self.finished_at:
            return 0.0
        return max(0.0, self.finished_at - self.started_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": bool(self.ok),
            "output": self.output,
            "error": self.error,
            "attempts": int(self.attempts),
            "started_at": float(self.started_at),
            "finished_at": float(self.finished_at),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> StageResult:
        return cls(
            name=str(payload.get("name") or ""),
            ok=bool(payload.get("ok", False)),
            output=payload.get("output"),
            error=str(payload.get("error") or ""),
            attempts=int(payload.get("attempts") or 0),
            started_at=float(payload.get("started_at") or 0.0),
            finished_at=float(payload.get("finished_at") or 0.0),
        )


@dataclass(slots=True)
class PipelineRun:
    """One execution of a :class:`PipelineSpec`."""

    run_id: str
    spec_id: str
    status: PipelineStatus = PipelineStatus.PENDING
    current_stage: str = ""
    stage_results: list[StageResult] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    rollback_errors: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def stage(self, name: str) -> StageResult | None:
        for result in reversed(self.stage_results):
            if result.name == name:
                return result
        return None

    def touch(self) -> None:
        self.updated_at = time.time()

    def to_dict(self, *, include_context: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "spec_id": self.spec_id,
            "status": self.status.value,
            "current_stage": self.current_stage,
            "stage_results": [result.to_dict() for result in self.stage_results],
            "error": self.error,
            "rollback_errors": list(self.rollback_errors),
            "created_at": float(self.created_at),
            "updated_at": float(self.updated_at),
        }
        if include_context:
            payload["context"] = dict(self.context)
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PipelineRun:
        status = str(payload.get("status") or PipelineStatus.PENDING.value)
        try:
            normalized = PipelineStatus(status)
        except ValueError:
            normalized = PipelineStatus.FAILED
        return cls(
            run_id=str(payload.get("run_id") or ""),
            spec_id=str(payload.get("spec_id") or ""),
            status=normalized,
            current_stage=str(payload.get("current_stage") or ""),
            stage_results=[
                StageResult.from_dict(item)
                for item in payload.get("stage_results") or []
                if isinstance(item, dict)
            ],
            context=dict(payload.get("context") or {}),
            error=str(payload.get("error") or ""),
            rollback_errors=[str(item) for item in payload.get("rollback_errors") or []],
            created_at=float(payload.get("created_at") or 0.0),
            updated_at=float(payload.get("updated_at") or 0.0),
        )


__all__ = [
    "PipelineRun",
    "PipelineSpec",
    "PipelineStatus",
    "StageHandler",
    "StageResult",
    "StageRollback",
    "StageSpec",
    "TERMINAL_STATUSES",
    "new_run_id",
]
