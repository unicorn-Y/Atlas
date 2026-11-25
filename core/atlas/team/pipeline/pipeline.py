"""Sequential stage pipeline with retry, timeouts, cooperative cancel and rollback.

Execution contract:

- stages run in spec order; a stage receives the shared ``context`` dict and its
  output is merged into it before the next stage starts (dict outputs update
  the context, other values land under ``context[stage.name]``);
- a retryable stage is attempted up to ``max_attempts`` times with exponential
  backoff through the injected ``sleep_fn`` (tests pass a fake clock);
- ``timeout_s`` bounds each attempt with :func:`asyncio.wait_for`;
- any failure (or a ``cancel()`` request observed at a stage boundary) invokes
  the rollback of every *completed* stage in reverse order.  A rollback error is
  recorded and never stops the remaining rollbacks; the run ends ``rolled_back``
  with the original stage error preserved;
- when a :class:`~atlas.team.pipeline.store.PipelineRunStore` is attached, the
  run is created and updated on every transition for after-the-fact auditing.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from atlas.team.pipeline.models import (
    PipelineRun,
    PipelineSpec,
    PipelineStatus,
    StageHandler,
    StageResult,
    StageSpec,
    new_run_id,
)
from atlas.team.pipeline.store import PipelineRunStore

logger = logging.getLogger(__name__)

SleepFn = Callable[[float], Awaitable[None]]

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE = 0.05
DEFAULT_BACKOFF_CAP = 2.0


class TeamsPipeline:
    """Run one :class:`PipelineSpec` from start to finish."""

    def __init__(
        self,
        spec: PipelineSpec,
        *,
        store: PipelineRunStore | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_cap: float = DEFAULT_BACKOFF_CAP,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.spec = spec
        self.store = store
        self._sleep = sleep_fn
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_cap = max(self.backoff_base, float(backoff_cap))
        self._clock = clock
        self._cancel_requested = False
        self.last_run: PipelineRun | None = None

    # -- cancellation --------------------------------------------------------

    def cancel(self) -> None:
        """Ask the run to stop at the next stage boundary (cooperative)."""
        self._cancel_requested = True

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    # -- execution -----------------------------------------------------------

    async def run(
        self,
        inputs: dict[str, Any] | Any,
        context: dict[str, Any] | None = None,
        *,
        run_id: str = "",
    ) -> PipelineRun:
        """Execute all stages; returns the final run record (never raises stage errors)."""
        self._cancel_requested = False
        run = PipelineRun(
            run_id=run_id or new_run_id(),
            spec_id=self.spec.id,
            status=PipelineStatus.RUNNING,
            context=self._initial_context(inputs, context),
            created_at=self._clock(),
            updated_at=self._clock(),
        )
        self._persist_create(run)
        completed: list[StageSpec] = []
        for stage in self.spec.stages:
            if self._cancel_requested:
                run.error = f"Pipeline canceled before stage {stage.name!r}."
                return await self._rollback(run, completed)
            run.current_stage = stage.name
            run.touch()
            self._persist_update(run)
            result = await self._run_stage(stage, run.context)
            run.stage_results.append(result)
            run.touch()
            if not result.ok:
                run.error = result.error or f"stage {stage.name!r} failed"
                logger.warning(
                    "[pipeline] %s/%s failed at %r after %d attempt(s): %s",
                    self.spec.id, run.run_id, stage.name, result.attempts, run.error,
                )
                return await self._rollback(run, completed)
            completed.append(stage)
            self._merge_output(run.context, stage, result.output)
            self._persist_update(run)
        run.status = PipelineStatus.SUCCEEDED
        run.current_stage = ""
        run.touch()
        self._persist_update(run)
        self.last_run = run
        return run

    def _initial_context(
        self, inputs: dict[str, Any] | Any, context: dict[str, Any] | None
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        if isinstance(inputs, dict):
            merged.update(inputs)
        else:
            merged["inputs"] = inputs
        merged.update(dict(context or {}))
        return merged

    @staticmethod
    def _merge_output(context: dict[str, Any], stage: StageSpec, output: Any) -> None:
        if isinstance(output, dict):
            context.update(output)
        elif output is not None:
            context[stage.name] = output
        context.setdefault("completed_stages", [])
        if isinstance(context["completed_stages"], list):
            context["completed_stages"].append(stage.name)

    async def _run_stage(self, stage: StageSpec, context: dict[str, Any]) -> StageResult:
        started = self._clock()
        attempts_allowed = self.max_attempts if stage.retryable else 1
        last_error = ""
        for attempt in range(1, attempts_allowed + 1):
            try:
                value = await self._invoke(stage.handler, context, stage.timeout_s)
            except TimeoutError:
                last_error = f"stage {stage.name!r} timed out after {stage.timeout_s:g}s"
                logger.warning(
                    "[pipeline] %s (attempt %d/%d)",
                    last_error, attempt, attempts_allowed,
                )
            except Exception as exc:  # stage bug: record it, retry per policy, roll back later
                logger.exception(
                    "[pipeline] stage %r raised on attempt %d/%d",
                    stage.name, attempt, attempts_allowed,
                )
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                return StageResult(
                    name=stage.name,
                    ok=True,
                    output=value,
                    attempts=attempt,
                    started_at=started,
                    finished_at=self._clock(),
                )
            if attempt < attempts_allowed:
                await self._sleep(self._backoff(attempt))
        return StageResult(
            name=stage.name,
            ok=False,
            error=last_error,
            attempts=attempts_allowed,
            started_at=started,
            finished_at=self._clock(),
        )

    @staticmethod
    async def _invoke(
        handler: StageHandler, context: dict[str, Any], timeout_s: float
    ) -> Any:
        value = handler(context)
        awaitable = value if inspect.isawaitable(value) else None
        if timeout_s and timeout_s > 0:
            if awaitable is None:
                return value
            return await asyncio.wait_for(awaitable, timeout_s)
        return await awaitable if awaitable is not None else value

    def _backoff(self, attempt: int) -> float:
        return min(self.backoff_cap, self.backoff_base * (2 ** max(0, attempt - 1)))

    async def _rollback(self, run: PipelineRun, completed: list[StageSpec]) -> PipelineRun:
        run.status = PipelineStatus.ROLLED_BACK
        run.current_stage = ""
        for stage in reversed(completed):
            if stage.rollback is None:
                continue
            try:
                value = stage.rollback(run.context)
                if inspect.isawaitable(value):
                    if stage.timeout_s and stage.timeout_s > 0:
                        await asyncio.wait_for(value, stage.timeout_s)
                    else:
                        await value
            except Exception as exc:  # one rollback must not block the others
                message = f"rollback {stage.name!r} failed: {type(exc).__name__}: {exc}"
                logger.exception("[pipeline] %s", message)
                run.rollback_errors.append(message)
        run.touch()
        self._persist_update(run)
        self.last_run = run
        return run

    # -- persistence helpers -------------------------------------------------

    def _persist_create(self, run: PipelineRun) -> None:
        if self.store is None:
            return
        try:
            self.store.create(run)
        except Exception:  # persistence must not abort the work it is recording
            logger.exception("[pipeline] failed to persist created run %s", run.run_id)

    def _persist_update(self, run: PipelineRun) -> None:
        if self.store is None:
            return
        try:
            self.store.update(run)
        except Exception:
            logger.exception("[pipeline] failed to persist run %s", run.run_id)


__all__ = [
    "DEFAULT_BACKOFF_BASE",
    "DEFAULT_BACKOFF_CAP",
    "DEFAULT_MAX_ATTEMPTS",
    "SleepFn",
    "TeamsPipeline",
]
