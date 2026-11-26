"""HPACK-46 / E-14 — Atlas stage pipeline: handoff, retry, timeout, rollback.

The pipeline is transport-free, so these tests drive it directly with async
handlers and a fake sleep (no wall-clock waits beyond tiny timeouts).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from atlas.team.pipeline import (
    PipelineRunStore,
    PipelineRuntime,
    PipelineSpec,
    PipelineStatus,
    StageSpec,
    TeamsPipeline,
)

pytestmark = pytest.mark.unit


class _Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def _spec(*stages: StageSpec, spec_id: str = "spec-1") -> PipelineSpec:
    return PipelineSpec(id=spec_id, name="Test pipeline", stages=list(stages))


# ---------------------------------------------------------------------------
# Handoff
# ---------------------------------------------------------------------------


async def test_success_handoff_order() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def first(context: dict[str, Any]) -> dict[str, Any]:
        seen.append(("first", dict(context)))
        return {"first_output": "one"}

    async def second(context: dict[str, Any]) -> dict[str, Any]:
        seen.append(("second", dict(context)))
        return {"second_output": "two"}

    async def third(context: dict[str, Any]) -> Any:
        seen.append(("third", dict(context)))
        return "plain-value"

    pipeline = TeamsPipeline(_spec(
        StageSpec(name="first", handler=first),
        StageSpec(name="second", handler=second),
        StageSpec(name="third", handler=third),
    ))
    run = await pipeline.run({"input_key": "input-value"})

    assert run.status is PipelineStatus.SUCCEEDED
    assert run.error == ""
    assert [result.name for result in run.stage_results] == ["first", "second", "third"]
    assert [result.attempts for result in run.stage_results] == [1, 1, 1]
    assert seen[0][1] == {"input_key": "input-value"}
    assert seen[1][1]["first_output"] == "one"
    assert seen[2][1]["second_output"] == "two"
    assert run.context["first_output"] == "one"
    assert run.context["second_output"] == "two"
    assert run.context["third"] == "plain-value"
    assert run.context["completed_stages"] == ["first", "second", "third"]


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


async def test_failure_rolls_back_completed_stages_in_reverse() -> None:
    rolled: list[str] = []

    async def ok_a(context: dict[str, Any]) -> dict[str, str]:
        return {"a": "done"}

    async def ok_b(context: dict[str, Any]) -> dict[str, str]:
        return {"b": "done"}

    async def boom(context: dict[str, Any]) -> None:
        raise RuntimeError("stage c exploded")

    async def rollback_a(context: dict[str, Any]) -> None:
        rolled.append("a")

    async def rollback_b(context: dict[str, Any]) -> None:
        rolled.append("b")

    pipeline = TeamsPipeline(_spec(
        StageSpec(name="a", handler=ok_a, rollback=rollback_a),
        StageSpec(name="b", handler=ok_b, rollback=rollback_b),
        StageSpec(name="c", handler=boom, rollback=lambda ctx: rolled.append("c")),
    ))
    run = await pipeline.run({})

    assert run.status is PipelineStatus.ROLLED_BACK
    assert "stage c exploded" in run.error
    assert rolled == ["b", "a"]  # reverse completion order, failed stage excluded
    assert [result.ok for result in run.stage_results] == [True, True, False]
    assert run.stage_results[-1].attempts == 3  # retryable by default
    assert run.rollback_errors == []


async def test_rollback_failure_does_not_block_remaining_rollbacks() -> None:
    rolled: list[str] = []

    async def ok_a(context: dict[str, Any]) -> dict[str, str]:
        return {"a": 1}

    async def ok_b(context: dict[str, Any]) -> dict[str, str]:
        return {"b": 2}

    async def boom(context: dict[str, Any]) -> None:
        raise ValueError("nope")

    async def rollback_a(context: dict[str, Any]) -> None:
        rolled.append("a")

    async def rollback_b_broken(context: dict[str, Any]) -> None:
        rolled.append("b")
        raise RuntimeError("rollback b failed")

    pipeline = TeamsPipeline(_spec(
        StageSpec(name="a", handler=ok_a, rollback=rollback_a),
        StageSpec(name="b", handler=ok_b, rollback=rollback_b_broken),
        StageSpec(name="c", handler=boom, retryable=False),
    ))
    run = await pipeline.run({})

    assert run.status is PipelineStatus.ROLLED_BACK
    assert rolled == ["b", "a"]
    assert len(run.rollback_errors) == 1
    assert "rollback 'b' failed" in run.rollback_errors[0]
    assert "nope" in run.error


# ---------------------------------------------------------------------------
# Retry / timeout
# ---------------------------------------------------------------------------


async def test_retry_attempts_and_backoff() -> None:
    recorder = _Recorder()
    attempts: list[int] = []

    async def flaky(context: dict[str, Any]) -> dict[str, str]:
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise RuntimeError(f"attempt {len(attempts)} failed")
        return {"flaky": "ok"}

    pipeline = TeamsPipeline(
        _spec(StageSpec(name="flaky", handler=flaky)),
        sleep_fn=recorder.sleep,
        max_attempts=3,
        backoff_base=0.1,
        backoff_cap=10.0,
    )
    run = await pipeline.run({})

    assert run.status is PipelineStatus.SUCCEEDED
    assert run.stage_results[0].attempts == 3
    assert recorder.sleeps == [0.1, 0.2]

    non_retryable_calls: list[int] = []

    async def always_fails(context: dict[str, Any]) -> None:
        non_retryable_calls.append(1)
        raise RuntimeError("permanent")

    pipeline2 = TeamsPipeline(
        _spec(StageSpec(name="broken", handler=always_fails, retryable=False), spec_id="spec-2"),
        sleep_fn=recorder.sleep,
        max_attempts=5,
    )
    run2 = await pipeline2.run({})
    assert run2.status is PipelineStatus.ROLLED_BACK
    assert run2.stage_results[0].attempts == 1
    assert len(non_retryable_calls) == 1


async def test_stage_timeout_fails_the_run() -> None:
    started = []

    async def slow(context: dict[str, Any]) -> None:
        started.append(True)
        await asyncio.sleep(5.0)

    pipeline = TeamsPipeline(
        _spec(StageSpec(name="slow", handler=slow, retryable=False, timeout_s=0.05)),
        max_attempts=3,
    )
    run = await asyncio.wait_for(pipeline.run({}), timeout=5.0)

    assert run.status is PipelineStatus.ROLLED_BACK
    assert started == [True]
    assert "timed out after 0.05s" in run.error
    assert run.stage_results[0].attempts == 1


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


async def test_run_is_persisted_and_readable(tmp_path: Path) -> None:
    store = PipelineRunStore(tmp_path / "pipeline_runs.sqlite3")

    async def ok(context: dict[str, Any]) -> dict[str, str]:
        return {"persisted": "yes"}

    async def boom(context: dict[str, Any]) -> None:
        raise RuntimeError("audit me")

    success = await TeamsPipeline(
        _spec(StageSpec(name="ok", handler=ok), spec_id="spec-good"), store=store
    ).run({"where": "disk"})
    failure = await TeamsPipeline(
        _spec(StageSpec(name="boom", handler=boom, retryable=False), spec_id="spec-bad"),
        store=store,
    ).run({})

    assert success.status is PipelineStatus.SUCCEEDED
    assert failure.status is PipelineStatus.ROLLED_BACK
    store.close()

    reopened = PipelineRunStore(tmp_path / "pipeline_runs.sqlite3")
    try:
        loaded = reopened.get(success.run_id)
        assert loaded is not None
        assert loaded.status is PipelineStatus.SUCCEEDED
        assert loaded.context["persisted"] == "yes"
        assert loaded.stage_results[0].name == "ok"

        failed = reopened.get(failure.run_id)
        assert failed is not None
        assert "audit me" in failed.error

        runs = reopened.list_runs(spec_id="spec-good")
        assert [run.run_id for run in runs] == [success.run_id]
        assert [run.spec_id for run in reopened.failed_runs()] == ["spec-bad"]
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# Cancel + runtime
# ---------------------------------------------------------------------------


async def test_cancel_at_stage_boundary_rolls_back() -> None:
    recorder = _Recorder()
    rolled: list[str] = []
    second_ran: list[bool] = []
    pipeline_holder: dict[str, TeamsPipeline] = {}

    async def first(context: dict[str, Any]) -> dict[str, str]:
        pipeline_holder["pipeline"].cancel()
        return {"first": "done"}

    async def second(context: dict[str, Any]) -> None:
        second_ran.append(True)

    async def rollback_first(context: dict[str, Any]) -> None:
        rolled.append("first")

    pipeline = TeamsPipeline(
        _spec(
            StageSpec(name="first", handler=first, rollback=rollback_first),
            StageSpec(name="second", handler=second),
        ),
        sleep_fn=recorder.sleep,
    )
    pipeline_holder["pipeline"] = pipeline
    run = await pipeline.run({})

    assert run.status is PipelineStatus.ROLLED_BACK
    assert "canceled" in run.error
    assert rolled == ["first"]
    assert second_ran == []
    assert [result.name for result in run.stage_results] == ["first"]


async def test_runtime_start_status_wait_and_stop() -> None:
    async def step(context: dict[str, Any]) -> dict[str, str]:
        await asyncio.sleep(0)
        return {"runtime": "ok"}

    runtime = PipelineRuntime(
        store=PipelineRunStore(":memory:"), max_attempts=2, backoff_base=0.0
    )
    runtime.register(
        PipelineSpec(
            id="runtime-spec",
            name="Runtime pipeline",
            stages=[StageSpec(name="step", handler=step)],
        )
    )
    with pytest.raises(ValueError):
        runtime.register(
            PipelineSpec(
                id="runtime-spec",
                name="duplicate",
                stages=[StageSpec(name="step", handler=step)],
            )
        )

    run_id = runtime.start("runtime-spec", {"runtime_input": True})
    run = await runtime.wait(run_id, timeout=5.0)
    assert run is not None
    assert run.status is PipelineStatus.SUCCEEDED
    assert run.context["runtime"] == "ok"
    assert runtime.status(run_id) is not None
    assert runtime.store.get(run_id) is not None
    assert [item.run_id for item in runtime.list_runs("runtime-spec")] == [run_id]

    with pytest.raises(KeyError):
        runtime.start("missing-spec", {})

    await runtime.stop()
    await runtime.stop()  # idempotent
    with pytest.raises(RuntimeError):
        runtime.start("runtime-spec", {})


def test_spec_validation() -> None:
    async def handler(context: dict[str, Any]) -> None:
        return None

    with pytest.raises(ValueError):
        StageSpec(name="", handler=handler)
    with pytest.raises(ValueError):
        StageSpec(name="x", handler=handler, rollback="not-callable")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PipelineSpec(id="", name="x", stages=[StageSpec(name="a", handler=handler)])
    with pytest.raises(ValueError):
        PipelineSpec(id="p", name="x", stages=[])
    with pytest.raises(ValueError):
        PipelineSpec(
            id="p",
            name="x",
            stages=[StageSpec(name="a", handler=handler), StageSpec(name="a", handler=handler)],
        )
