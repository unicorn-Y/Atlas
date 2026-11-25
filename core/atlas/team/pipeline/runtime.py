"""Background runtime: register pipeline specs, start runs, query status, stop cleanly.

``PipelineRuntime.start`` returns a run id immediately and executes the
pipeline in an asyncio task; ``status`` answers from the in-memory map first and
falls back to the sqlite store (so a restarted process can still read past
runs).  ``stop`` cancels outstanding tasks and awaits them; a cancelled run is
recorded as ``failed`` with an explicit error rather than disappearing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from atlas.team.pipeline.models import (
    PipelineRun,
    PipelineSpec,
    PipelineStatus,
    new_run_id,
)
from atlas.team.pipeline.pipeline import TeamsPipeline
from atlas.team.pipeline.store import PipelineRunStore

logger = logging.getLogger(__name__)


class PipelineRuntime:
    """Owns the spec registry, the in-flight tasks and the run store."""

    def __init__(
        self,
        store: PipelineRunStore | None = None,
        *,
        max_attempts: int = 3,
        backoff_base: float = 0.05,
        backoff_cap: float = 2.0,
    ) -> None:
        self.store = store or PipelineRunStore(":memory:")
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._specs: dict[str, PipelineSpec] = {}
        self._runs: dict[str, PipelineRun] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._pipelines: dict[str, TeamsPipeline] = {}
        self._stopped = False

    # -- registry ------------------------------------------------------------

    def register(self, spec: PipelineSpec) -> None:
        if spec.id in self._specs:
            raise ValueError(f"pipeline spec {spec.id!r} is already registered")
        self._specs[spec.id] = spec

    def unregister(self, spec_id: str) -> bool:
        return self._specs.pop(spec_id, None) is not None

    def spec(self, spec_id: str) -> PipelineSpec | None:
        return self._specs.get(spec_id)

    @property
    def spec_ids(self) -> list[str]:
        return sorted(self._specs)

    # -- runs ----------------------------------------------------------------

    def start(
        self,
        spec_id: str,
        inputs: dict[str, Any] | Any,
        context: dict[str, Any] | None = None,
    ) -> str:
        """Schedule one run; returns its ``run_id`` (query with :meth:`status`)."""
        if self._stopped:
            raise RuntimeError("pipeline runtime is stopped")
        spec = self._specs.get(str(spec_id))
        if spec is None:
            raise KeyError(f"unknown pipeline spec: {spec_id}")
        run_id = new_run_id()
        pipeline = TeamsPipeline(
            spec,
            store=self.store,
            max_attempts=self.max_attempts,
            backoff_base=self.backoff_base,
            backoff_cap=self.backoff_cap,
        )
        self._pipelines[run_id] = pipeline
        task = asyncio.create_task(self._execute(run_id, pipeline, inputs, context))
        self._tasks[run_id] = task
        task.add_done_callback(lambda _task: self._tasks.pop(run_id, None))
        return run_id

    async def _execute(
        self,
        run_id: str,
        pipeline: TeamsPipeline,
        inputs: dict[str, Any] | Any,
        context: dict[str, Any] | None,
    ) -> PipelineRun:
        try:
            run = await pipeline.run(inputs, context, run_id=run_id)
        except asyncio.CancelledError:
            run = PipelineRun(
                run_id=run_id,
                spec_id=pipeline.spec.id,
                status=PipelineStatus.FAILED,
                error="pipeline runtime stopped before the run finished",
            )
            self._runs[run_id] = run
            try:
                self.store.update(run)
            except Exception:  # the store may already be closed during shutdown
                logger.warning(
                    "[pipeline] could not record cancelled run %s", run_id, exc_info=True
                )
            raise
        self._runs[run_id] = run
        self._pipelines.pop(run_id, None)
        return run

    def status(self, run_id: str) -> PipelineRun | None:
        run = self._runs.get(str(run_id))
        if run is not None:
            return run
        return self.store.get(str(run_id))

    def cancel(self, run_id: str) -> bool:
        """Ask one run to stop at its next stage boundary."""
        pipeline = self._pipelines.get(str(run_id))
        if pipeline is None:
            return False
        pipeline.cancel()
        return True

    async def wait(self, run_id: str, timeout: float | None = None) -> PipelineRun | None:
        """Await one run's completion (tests/CLI), then return its record."""
        task = self._tasks.get(str(run_id))
        if task is None:
            return self.status(run_id)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except TimeoutError:
            return self.status(run_id)
        except asyncio.CancelledError:
            return self.status(run_id)
        return self.status(run_id)

    def list_runs(self, spec_id: str = "", limit: int = 50) -> list[PipelineRun]:
        return self.store.list_runs(spec_id, limit)

    # -- lifecycle -----------------------------------------------------------

    async def stop(self) -> None:
        """Cancel + await every outstanding run; idempotent."""
        self._stopped = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._pipelines.clear()

    def close(self) -> None:
        self.store.close()


__all__ = ["PipelineRuntime"]
