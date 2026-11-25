"""PACK-19 — durable Ralph long tasks: state machine, budgets, disk, HTTP, tool.

Every case is the unit lane, and none of them fakes the object under test: the
controller, store, router, and tool are real, the filesystem is a real temp
directory, HTTP goes through a real FastAPI app and ``TestClient``, and only the
round runner is injected.  That runner is the controller's documented seam (it
never calls a model), so a deterministic driver is product behaviour, not a mock
of persistence or of the state machine.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.agent.ralph_loop import REPORT_SCHEMA
from atlas.api.ralph_router import router as ralph_router
from atlas.ralph import (
    ALL_STATUSES,
    RALPH_TOOL_ACTIONS,
    RALPH_TOOL_NAME,
    RALPH_TOOL_SPEC,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PAUSED_BUDGET,
    STATUS_RUNNING,
    RalphController,
    RalphRunnerUnavailableError,
    RalphStore,
    RalphStoreError,
    RalphTask,
    RalphTransitionError,
    RalphValidationError,
    RoundResult,
    delegation_runner,
    register_ralph_tool,
    set_controller,
    tool_ralph,
)
from atlas.ralph.state import (
    STOP_REASON_CANCEL,
    STOP_REASON_FAILURES,
    STOP_REASON_MANUAL,
    STOP_REASON_PROMISE,
    TRANSITION_MATRIX,
    check_transition,
    ensure_transition,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers: real controller, real store, deterministic runners
# ---------------------------------------------------------------------------

def _store(tmp_path: Path) -> RalphStore:
    return RalphStore(tmp_path / "ralph")


def _seed(
    store: RalphStore,
    status: str = STATUS_RUNNING,
    *,
    task_id: str = "ralph-seed",
    max_iterations: int = 5,
    max_tokens: int | None = None,
    max_duration_seconds: float | None = None,
    iteration: int = 0,
    failure_threshold: int = 3,
    completion_promise: str = "",
) -> RalphTask:
    """Persist a task directly in a chosen status (matrix setup only)."""
    task = RalphTask(
        id=task_id,
        objective="seeded objective",
        completion_promise=completion_promise,
        max_iterations=max_iterations,
        status=status,
        max_tokens=max_tokens,
        max_duration_seconds=max_duration_seconds,
        iteration=iteration,
        failure_threshold=failure_threshold,
    )
    store.save(task)
    return task


def _continuing_runner(tokens: int = 100, duration: float = 0.2):
    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        return RoundResult(
            tokens_used=tokens,
            duration_seconds=duration,
            summary=f"round {iteration} done",
        )

    return runner


def _completing_runner(hit_at: int, tokens: int = 100, duration: float = 0.1):
    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        hit = iteration >= hit_at
        return RoundResult(
            tokens_used=tokens,
            duration_seconds=duration,
            promise_hit=hit,
            summary="finished" if hit else f"round {iteration} done",
        )

    return runner


def _raising_runner(message: str = "provider exploded"):
    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        raise ValueError(message)

    return runner


@pytest.fixture(autouse=True)
def _isolate_process_controller():
    """Never let a controller installed by one test leak into another."""
    previous = set_controller(None)
    try:
        yield
    finally:
        set_controller(previous)


@pytest.fixture
def make_client(tmp_path: Path):
    """Build a real app over a real controller rooted in ``tmp_path``."""
    clients: list[TestClient] = []

    def factory(runner: Any = None, *, name: str = "state"):
        controller = RalphController(RalphStore(tmp_path / name), runner=runner)
        set_controller(controller)
        app = FastAPI()
        app.include_router(ralph_router)
        client = TestClient(app)
        clients.append(client)
        return client, controller

    yield factory
    for client in clients:
        client.close()


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

#: Independent statement of the contract; the table below and this one must
#: agree, otherwise either the code or the documented matrix drifted.
EXPECTED_TRANSITIONS: dict[str, dict[str, set[str]]] = {
    "tick": {
        STATUS_RUNNING: {STATUS_RUNNING, STATUS_COMPLETED, STATUS_FAILED, STATUS_PAUSED_BUDGET},
    },
    "pause": {
        STATUS_RUNNING: {STATUS_PAUSED},
        STATUS_PAUSED: {STATUS_PAUSED},
    },
    "resume": {
        STATUS_PAUSED: {STATUS_RUNNING},
        STATUS_PAUSED_BUDGET: {STATUS_RUNNING},
    },
    "cancel": {
        STATUS_RUNNING: {STATUS_CANCELLED},
        STATUS_PAUSED: {STATUS_CANCELLED},
        STATUS_PAUSED_BUDGET: {STATUS_CANCELLED},
        STATUS_CANCELLED: {STATUS_CANCELLED},
    },
    "complete": {
        STATUS_RUNNING: {STATUS_COMPLETED},
        STATUS_PAUSED: {STATUS_COMPLETED},
        STATUS_PAUSED_BUDGET: {STATUS_COMPLETED},
        STATUS_COMPLETED: {STATUS_COMPLETED},
    },
}


def test_transition_matrix_matches_documented_contract():
    assert set(TRANSITION_MATRIX) == set(EXPECTED_TRANSITIONS)
    for operation, rows in EXPECTED_TRANSITIONS.items():
        produced = {
            status: set(targets) for status, targets in TRANSITION_MATRIX[operation].items()
        }
        assert produced == rows
        for status, targets in rows.items():
            for target in targets:
                assert check_transition(operation, status, target)
            assert not check_transition(operation, status, "no-such-status")


def test_ensure_transition_names_operation_and_status():
    with pytest.raises(RalphTransitionError) as info:
        ensure_transition("resume", STATUS_COMPLETED, STATUS_RUNNING)
    assert info.value.code == "RALPH_INVALID_TRANSITION"
    assert "resume" in str(info.value)
    assert STATUS_COMPLETED in str(info.value)


# (operation, status the task is seeded in, expected resulting status or None=error)
_MATRIX_CASES: list[tuple[str, str, str | None]] = [
    ("tick", STATUS_RUNNING, STATUS_COMPLETED),
    ("tick", STATUS_PAUSED, None),
    ("tick", STATUS_PAUSED_BUDGET, None),
    ("tick", STATUS_COMPLETED, None),
    ("tick", STATUS_CANCELLED, None),
    ("tick", STATUS_FAILED, None),
    ("pause", STATUS_RUNNING, STATUS_PAUSED),
    ("pause", STATUS_PAUSED, STATUS_PAUSED),
    ("pause", STATUS_PAUSED_BUDGET, None),
    ("pause", STATUS_COMPLETED, None),
    ("pause", STATUS_CANCELLED, None),
    ("pause", STATUS_FAILED, None),
    ("resume", STATUS_RUNNING, None),
    ("resume", STATUS_PAUSED, STATUS_RUNNING),
    ("resume", STATUS_PAUSED_BUDGET, STATUS_RUNNING),
    ("resume", STATUS_COMPLETED, None),
    ("resume", STATUS_CANCELLED, None),
    ("resume", STATUS_FAILED, None),
    ("cancel", STATUS_RUNNING, STATUS_CANCELLED),
    ("cancel", STATUS_PAUSED, STATUS_CANCELLED),
    ("cancel", STATUS_PAUSED_BUDGET, STATUS_CANCELLED),
    ("cancel", STATUS_COMPLETED, None),
    ("cancel", STATUS_CANCELLED, STATUS_CANCELLED),
    ("cancel", STATUS_FAILED, None),
    ("complete", STATUS_RUNNING, STATUS_COMPLETED),
    ("complete", STATUS_PAUSED, STATUS_COMPLETED),
    ("complete", STATUS_PAUSED_BUDGET, STATUS_COMPLETED),
    ("complete", STATUS_COMPLETED, STATUS_COMPLETED),
    ("complete", STATUS_CANCELLED, None),
    ("complete", STATUS_FAILED, None),
]


def test_matrix_cases_cover_every_operation_and_status():
    assert len(_MATRIX_CASES) == 30
    covered = {(operation, status) for operation, status, _ in _MATRIX_CASES}
    assert covered == {
        (operation, status) for operation in EXPECTED_TRANSITIONS for status in ALL_STATUSES
    }


@pytest.mark.parametrize("operation,start_status,expected", _MATRIX_CASES)
async def test_operation_matrix(tmp_path: Path, operation, start_status, expected):
    store = _store(tmp_path)
    seeded = _seed(
        store,
        start_status,
        max_iterations=5,
        iteration=5 if start_status == STATUS_PAUSED_BUDGET else 0,
    )
    controller = RalphController(store, runner=_completing_runner(hit_at=1))

    async def call() -> RalphTask:
        if operation == "tick":
            return await controller.tick(seeded.id)
        if operation == "pause":
            return await controller.pause(seeded.id)
        if operation == "resume":
            return await controller.resume(seeded.id, additional_iterations=1)
        if operation == "cancel":
            return await controller.cancel(seeded.id, reason="matrix")
        return await controller.complete(seeded.id)

    if expected is None:
        with pytest.raises(RalphTransitionError) as info:
            await call()
        assert info.value.code == "RALPH_INVALID_TRANSITION"
        assert controller.status(seeded.id).status == start_status
    else:
        task = await call()
        assert task.status == expected
        assert controller.status(seeded.id).status == expected


# ---------------------------------------------------------------------------
# Definition, persistence, recovery
# ---------------------------------------------------------------------------

def test_create_persists_definition_and_normalizes_zero_budgets(tmp_path: Path):
    store = _store(tmp_path)
    controller = RalphController(store)
    task = controller.create(
        "  ship the durable pack  ",
        completion_promise="<promise>DONE</promise>",
        max_iterations=7,
        max_tokens=0,
        max_duration_seconds=0.0,
        metadata={"pack": "PACK-19"},
    )
    assert task.objective == "ship the durable pack"
    assert task.status == STATUS_RUNNING
    assert task.max_iterations == 7
    assert task.max_tokens is None
    assert task.max_duration_seconds is None
    assert task.iteration == 0

    path = store.path_for(task.id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["objective"] == "ship the durable pack"
    assert payload["completion_promise"] == "<promise>DONE</promise>"
    assert payload["max_iterations"] == 7
    assert payload["max_tokens"] is None
    assert payload["metadata"] == {"pack": "PACK-19"}
    assert "budget_remaining" not in payload  # derived, never persisted
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_task_round_trips_through_dict_and_rejects_bad_state():
    original = RalphTask(
        id="ralph-round-trip",
        objective="round trip",
        completion_promise="DONE",
        max_iterations=3,
        max_tokens=100,
        max_duration_seconds=1.5,
        metadata={"a": 1},
    )
    clone = RalphTask.from_dict(original.to_dict())
    assert clone.to_dict() == original.to_dict()
    assert clone.max_tokens == 100
    assert clone.max_duration_seconds == 1.5

    base = {
        "version": 1,
        "id": "ralph-bad",
        "objective": "o",
        "status": STATUS_RUNNING,
        "max_iterations": 3,
        "max_tokens": 0,
        "max_duration_seconds": 0,
    }
    minimal = RalphTask.from_dict(base)
    assert minimal.status == STATUS_RUNNING
    assert minimal.max_tokens is None and minimal.max_duration_seconds is None

    with pytest.raises(ValueError):
        RalphTask.from_dict({**base, "status": "bogus"})
    with pytest.raises(ValueError):
        RalphTask.from_dict({**base, "version": 99})


def test_budget_remaining_reports_unlimited_dimensions():
    task = RalphTask(id="ralph-budget", objective="o", max_iterations=4, max_tokens=10)
    assert task.budget_remaining() == {
        "iterations": 4,
        "tokens": 10,
        "duration_seconds": None,
    }


def test_status_and_list_return_detached_copies(tmp_path: Path):
    controller = RalphController(_store(tmp_path))
    created = controller.create("copy me", max_iterations=3)
    created.iteration = 99
    assert controller.status(created.id).iteration == 0
    listed = controller.list()
    listed[0].iteration = 42
    assert controller.status(created.id).iteration == 0


def test_duplicate_and_unsafe_task_ids_are_rejected(tmp_path: Path):
    controller = RalphController(_store(tmp_path))
    controller.create("first", task_id="ralph-fixed", max_iterations=2)
    with pytest.raises(RalphValidationError, match="already exists"):
        controller.create("second", task_id="ralph-fixed", max_iterations=2)
    with pytest.raises(RalphValidationError):
        controller.create("third", task_id="../escape", max_iterations=2)
    assert not (tmp_path / "ralph" / "escape.json").exists()


def test_active_task_limit_is_enforced(tmp_path: Path):
    controller = RalphController(_store(tmp_path), max_tasks=1)
    controller.create("one", max_iterations=2)
    with pytest.raises(RalphValidationError, match="non-terminal"):
        controller.create("two", max_iterations=2)


def test_corrupt_task_file_is_reported_and_skipped(tmp_path: Path):
    store = _store(tmp_path)
    controller = RalphController(store)
    good = controller.create("good", max_iterations=2)
    broken = store.tasks_dir / "ralph-broken.json"
    broken.write_text("{not json", encoding="utf-8")

    with pytest.raises(RalphStoreError) as info:
        store.load("ralph-broken")
    assert "ralph-broken" in str(info.value)
    assert store.load("ralph-absent") is None

    reloaded = RalphController(store)
    assert [task.id for task in reloaded.list()] == [good.id]


def test_atomic_save_keeps_previous_state_when_replace_fails(tmp_path: Path, monkeypatch):
    store = _store(tmp_path)
    controller = RalphController(store)
    created = controller.create("atomic", max_iterations=3)
    path = store.path_for(created.id)
    before = path.read_text(encoding="utf-8")

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("replace refused")

    monkeypatch.setattr("atlas.atomic_io.atomic_replace", refuse)
    created.iteration = 2
    with pytest.raises(RuntimeError, match="replace refused"):
        store.save(created)

    assert path.read_text(encoding="utf-8") == before
    assert json.loads(before)["iteration"] == 0
    leftovers = [item.name for item in path.parent.iterdir() if item.name != path.name]
    assert leftovers == []


async def test_every_round_leaves_complete_valid_json_on_disk(tmp_path: Path):
    store = _store(tmp_path)
    controller = RalphController(store, runner=_continuing_runner(tokens=1, duration=0.0))
    created = controller.create("json", max_iterations=5)
    path = store.path_for(created.id)
    for expected in range(1, 6):
        await controller.tick(created.id)
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert payload["iteration"] == expected
        assert len(payload["reports"]) == expected


# ---------------------------------------------------------------------------
# Budgets, recovery, resume
# ---------------------------------------------------------------------------

async def test_budget_pause_recover_from_disk_resume_and_complete(tmp_path: Path):
    root = tmp_path / "state"
    store = RalphStore(root)
    controller = RalphController(store, runner=_continuing_runner(tokens=100, duration=0.2))
    first = await controller.start(
        "finish the durable pack",
        completion_promise="<promise>DONE</promise>",
        max_iterations=10,
        max_tokens=300,
    )
    assert first.status == STATUS_PAUSED_BUDGET
    assert first.iteration == 3
    assert first.tokens_used == 300
    assert first.stop_reason == "budget:tokens"
    path = store.path_for(first.id)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == STATUS_PAUSED_BUDGET

    # Discard the controller entirely; a new instance must recover from disk.
    recovered = RalphController(
        RalphStore(root), runner=_completing_runner(hit_at=4, tokens=100, duration=0.1))
    restored = recovered.status(first.id)
    assert restored.status == STATUS_PAUSED_BUDGET
    assert restored.iteration == 3
    assert restored.tokens_used == 300
    assert restored.created_at == first.created_at
    assert restored.max_iterations == 10

    resumed = await recovered.resume(first.id, additional_tokens=200, reason="operator top-up")
    assert resumed.status == STATUS_RUNNING
    assert resumed.max_tokens == 500
    assert resumed.resume_count == 1
    assert resumed.stop_reason == ""

    done = await recovered.run_to_rest(first.id)
    assert done.status == STATUS_COMPLETED
    assert done.iteration == 4
    assert done.tokens_used == 400
    assert done.stop_reason == STOP_REASON_PROMISE
    assert done.budget_remaining()["tokens"] == 100
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == STATUS_COMPLETED

    # A third instance sees the completed task, not a reset one.
    third = RalphController(RalphStore(root))
    assert third.status(first.id).status == STATUS_COMPLETED
    assert third.status(first.id).iteration == 4


async def test_iteration_limit_pauses_budget(tmp_path: Path):
    controller = RalphController(
        _store(tmp_path), runner=_continuing_runner(tokens=0, duration=0.0))
    task = await controller.start("bounded iterations", max_iterations=2)
    assert task.status == STATUS_PAUSED_BUDGET
    assert task.iteration == 2
    assert task.stop_reason == "budget:iterations"
    assert task.max_tokens is None
    assert task.budget_remaining() == {
        "iterations": 0,
        "tokens": None,
        "duration_seconds": None,
    }


async def test_duration_budget_pauses_budget(tmp_path: Path):
    controller = RalphController(
        _store(tmp_path), runner=_continuing_runner(tokens=1, duration=0.6))
    task = await controller.start("timed", max_iterations=10, max_duration_seconds=1.0)
    assert task.status == STATUS_PAUSED_BUDGET
    assert task.iteration == 2
    assert task.duration_seconds == pytest.approx(1.2)
    assert task.stop_reason == "budget:duration"


async def test_wall_clock_duration_is_measured_when_runner_omits_it(tmp_path: Path):
    ticks = iter([10.0, 10.4, 20.0, 20.1])

    def runner(task: RalphTask, iteration: int) -> RoundResult:  # sync runner on purpose
        return RoundResult(tokens_used=5, summary=f"sync round {iteration}")

    controller = RalphController(_store(tmp_path), runner=runner, clock=lambda: next(ticks))
    task = await controller.start("clocked", max_iterations=5, max_duration_seconds=0.5)
    assert task.iteration == 2
    assert task.duration_seconds == pytest.approx(0.5)
    assert task.status == STATUS_PAUSED_BUDGET
    assert task.stop_reason == "budget:duration"


async def test_zero_budgets_mean_unlimited(tmp_path: Path):
    controller = RalphController(
        _store(tmp_path), runner=_completing_runner(hit_at=6, tokens=100, duration=0.05))
    task = await controller.start(
        "unlimited tokens and time",
        max_iterations=10,
        max_tokens=0,
        max_duration_seconds=0.0,
    )
    assert task.status == STATUS_COMPLETED
    assert task.iteration == 6
    assert task.max_tokens is None
    assert task.max_duration_seconds is None


async def test_resume_rejects_budget_additions_without_a_ceiling(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_continuing_runner())
    created = controller.create("unlimited", max_iterations=5)
    paused = await controller.pause(created.id)
    assert paused.status == STATUS_PAUSED
    with pytest.raises(RalphValidationError, match="no token budget"):
        await controller.resume(created.id, additional_tokens=50)


async def test_pause_resume_preserves_iteration(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_completing_runner(hit_at=5))
    created = controller.create("pause me", max_iterations=10)
    ran = await controller.run_to_rest(created.id, max_rounds=2)
    assert ran.iteration == 2
    assert ran.status == STATUS_RUNNING

    paused = await controller.pause(created.id, reason="operator hold")
    assert paused.status == STATUS_PAUSED
    assert paused.stop_reason == "user_pause"
    assert paused.stop_detail == "operator hold"
    assert (await controller.pause(created.id)).status == STATUS_PAUSED
    with pytest.raises(RalphTransitionError):
        await controller.tick(created.id)

    resumed = await controller.resume(created.id)
    assert resumed.status == STATUS_RUNNING
    assert resumed.iteration == 2
    assert resumed.stop_reason == ""
    assert resumed.stop_detail == ""

    done = await controller.run_to_rest(created.id)
    assert done.status == STATUS_COMPLETED
    assert done.iteration == 5


async def test_run_to_rest_respects_round_bound(tmp_path: Path):
    controller = RalphController(
        _store(tmp_path), runner=_continuing_runner(tokens=0, duration=0.0))
    created = controller.create("bounded run", max_iterations=10)
    task = await controller.run_to_rest(created.id, max_rounds=3)
    assert task.iteration == 3
    assert task.status == STATUS_RUNNING
    assert (await controller.run_to_rest(created.id, max_rounds=0)).iteration == 3


async def test_reports_history_is_bounded_and_progress_tracks_last_summary(tmp_path: Path):
    controller = RalphController(
        _store(tmp_path),
        runner=_continuing_runner(tokens=0, duration=0.0),
        max_reports_kept=2,
    )
    task = await controller.start("reports", max_iterations=5)
    assert task.iteration == 5
    assert len(task.reports) == 2
    assert task.reports[-1]["iteration"] == 5
    assert task.progress == "round 5 done"
    assert task.reports[-1]["promise_hit"] is False


async def test_completion_promise_in_summary_completes_even_without_runner_flag(
    tmp_path: Path,
):
    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        return RoundResult(tokens_used=1, summary="work done. <promise>SHIPPED</promise>")

    controller = RalphController(_store(tmp_path), runner=runner)
    task = await controller.start(
        "promise text", completion_promise="<promise>SHIPPED</promise>", max_iterations=5)
    assert task.status == STATUS_COMPLETED
    assert task.iteration == 1
    assert task.stop_reason == STOP_REASON_PROMISE


# ---------------------------------------------------------------------------
# Failure circuit breaker and cancellation
# ---------------------------------------------------------------------------

async def test_consecutive_failures_trip_circuit_breaker(tmp_path: Path):
    outcomes = iter([
        RoundResult(failure="boom 1"),
        RoundResult(failure="boom 2"),
        RoundResult(summary="recovered"),
        RoundResult(failure="boom 3"),
        RoundResult(failure="boom 4"),
        RoundResult(failure="boom 5"),
    ])

    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        return next(outcomes)

    controller = RalphController(
        _store(tmp_path), runner=runner, failure_threshold=3)
    created = controller.create("flaky", max_iterations=20)

    current = None
    for _ in range(5):
        current = await controller.tick(created.id)
    assert current is not None
    assert current.status == STATUS_RUNNING
    assert current.consecutive_failures == 2

    final = await controller.tick(created.id)
    assert final.status == STATUS_FAILED
    assert final.iteration == 6
    assert final.consecutive_failures == 3
    assert final.last_error == "boom 5"
    assert final.stop_reason == STOP_REASON_FAILURES

    with pytest.raises(RalphTransitionError):
        await controller.tick(created.id)
    assert controller.status(created.id).status == STATUS_FAILED


async def test_failure_threshold_is_configurable_per_task(tmp_path: Path):
    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        return RoundResult(failure="still broken")

    controller = RalphController(_store(tmp_path), runner=runner, failure_threshold=5)
    created = controller.create("fragile", max_iterations=10, failure_threshold=1)
    task = await controller.tick(created.id)
    assert task.status == STATUS_FAILED
    assert task.consecutive_failures == 1


async def test_cancel_branch_stops_task_for_good(tmp_path: Path):
    store = _store(tmp_path)
    controller = RalphController(store, runner=_continuing_runner(tokens=1, duration=0.0))
    created = controller.create("cancel me", max_iterations=10)
    ran = await controller.run_to_rest(created.id, max_rounds=2)
    assert ran.iteration == 2
    assert ran.status == STATUS_RUNNING

    cancelled = await controller.cancel(created.id, reason="operator changed mind")
    assert cancelled.status == STATUS_CANCELLED
    assert cancelled.stop_reason == STOP_REASON_CANCEL
    assert cancelled.stop_detail == "operator changed mind"

    again = await controller.cancel(created.id)
    assert again.status == STATUS_CANCELLED
    assert again.stop_detail == "operator changed mind"  # idempotent no-op keeps it

    with pytest.raises(RalphTransitionError):
        await controller.tick(created.id)
    with pytest.raises(RalphTransitionError):
        await controller.resume(created.id)
    with pytest.raises(RalphTransitionError):
        await controller.complete(created.id)

    on_disk = RalphStore(store.root).load(created.id)
    assert on_disk is not None
    assert on_disk.status == STATUS_CANCELLED
    assert on_disk.stop_detail == "operator changed mind"


async def test_manual_complete_records_progress_without_spending_rounds(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_continuing_runner())
    created = controller.create("manual", max_iterations=5)
    completed = await controller.complete(created.id, summary="shipped by hand")
    assert completed.status == STATUS_COMPLETED
    assert completed.stop_reason == STOP_REASON_MANUAL
    assert completed.progress == "shipped by hand"
    assert completed.iteration == 0
    assert (await controller.complete(created.id)).status == STATUS_COMPLETED


# ---------------------------------------------------------------------------
# Runner contract and concurrency
# ---------------------------------------------------------------------------

async def test_missing_runner_raises_clear_error_and_keeps_task(tmp_path: Path):
    controller = RalphController(_store(tmp_path))
    created = controller.create("no runner", max_iterations=2)
    with pytest.raises(RalphRunnerUnavailableError) as info:
        await controller.tick(created.id)
    assert info.value.code == "RALPH_RUNNER_UNAVAILABLE"
    assert "runner" in str(info.value).lower()
    assert controller.status(created.id).status == STATUS_RUNNING
    assert controller.status(created.id).iteration == 0


async def test_runner_returning_non_round_result_is_rejected(tmp_path: Path):
    async def runner(task: RalphTask, iteration: int) -> Any:
        return {"summary": "not a RoundResult"}

    controller = RalphController(_store(tmp_path), runner=runner)
    created = controller.create("bad runner", max_iterations=3)
    with pytest.raises(RalphValidationError, match="RoundResult"):
        await controller.tick(created.id)
    assert controller.status(created.id).iteration == 0


async def test_runner_exceptions_count_as_failed_rounds(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_raising_runner())
    created = controller.create("broken provider", max_iterations=10)
    task = await controller.run_to_rest(created.id)
    assert task.status == STATUS_FAILED
    assert task.iteration == 3
    assert task.consecutive_failures == 3
    assert task.last_error == "ValueError: provider exploded"
    assert task.stop_reason == STOP_REASON_FAILURES
    assert len(task.reports) == 3
    assert [report["error_type"] for report in task.reports] == ["ValueError"] * 3
    assert all(
        report["failure"] == "ValueError: provider exploded" for report in task.reports)
    assert all(report["tokens_used"] == 0 for report in task.reports)

    on_disk = RalphStore(controller.store.root).load(created.id)
    assert on_disk is not None
    assert on_disk.status == STATUS_FAILED
    assert on_disk.iteration == 3


async def test_runner_exception_then_success_completes(tmp_path: Path):
    calls = {"count": 0}

    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("transient provider error")
        return RoundResult(promise_hit=True, summary="recovered <promise>DONE</promise>")

    controller = RalphController(_store(tmp_path), runner=runner)
    created = controller.create(
        "flaky provider",
        completion_promise="<promise>DONE</promise>",
        max_iterations=10,
    )
    task = await controller.run_to_rest(created.id)
    assert task.status == STATUS_COMPLETED
    assert task.iteration == 2
    assert task.reports[0]["error_type"] == "RuntimeError"
    assert task.reports[0]["failure"] == "RuntimeError: transient provider error"
    assert task.consecutive_failures == 0
    assert task.last_error == ""
    assert task.stop_reason == STOP_REASON_PROMISE


async def test_cancelled_error_propagates_and_leaves_task_untouched(tmp_path: Path):
    store = _store(tmp_path)

    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        raise asyncio.CancelledError()

    controller = RalphController(store, runner=runner)
    created = controller.create("cancelled round", max_iterations=5)
    before = store.path_for(created.id).read_text(encoding="utf-8")

    with pytest.raises(asyncio.CancelledError):
        await controller.tick(created.id)

    task = controller.status(created.id)
    assert task.status == STATUS_RUNNING
    assert task.iteration == 0
    assert task.consecutive_failures == 0
    assert task.reports == []
    assert store.path_for(created.id).read_text(encoding="utf-8") == before


def test_round_result_rejects_negative_and_mistyped_values():
    with pytest.raises(ValueError):
        RoundResult(tokens_used=-1)
    with pytest.raises(ValueError):
        RoundResult(tokens_used=True)
    with pytest.raises(ValueError):
        RoundResult(duration_seconds=-0.1)
    with pytest.raises(ValueError):
        RoundResult(summary=None)  # type: ignore[arg-type]


async def test_two_concurrent_ticks_never_overlap(tmp_path: Path):
    store = _store(tmp_path)
    controller = RalphController(store)
    created = controller.create("concurrent", max_iterations=10)

    active = 0
    seen: list[int] = []

    async def runner(task: RalphTask, iteration: int) -> RoundResult:
        nonlocal active
        active += 1
        assert active == 1, "two rounds ran at the same time for one task"
        seen.append(iteration)
        await asyncio.sleep(0.01)
        active -= 1
        return RoundResult(tokens_used=1, duration_seconds=0.0, summary=f"round {iteration}")

    controller.set_runner(runner)
    first, second = await asyncio.gather(
        controller.tick(created.id), controller.tick(created.id))
    assert sorted(seen) == [1, 2]
    assert {first.iteration, second.iteration} == {1, 2}

    final = controller.status(created.id)
    assert final.iteration == 2
    assert final.tokens_used == 2
    assert [report["iteration"] for report in final.reports] == [1, 2]
    payload = json.loads(store.path_for(created.id).read_text(encoding="utf-8"))
    assert payload["iteration"] == 2


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------

async def test_tool_start_status_and_list_are_json_serializable(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_completing_runner(hit_at=3))
    started = await tool_ralph(
        {
            "action": "start",
            "objective": "tool pack",
            "completion_promise": "DONE",
            "max_iterations": 5,
        },
        controller=controller,
    )
    assert started["ok"] is True
    assert started["action"] == "start"
    assert started["task"]["status"] == STATUS_COMPLETED
    assert started["task"]["iteration"] == 3
    json.dumps(started)

    task_id = started["task"]["id"]
    status = await tool_ralph(
        {"action": "status", "task_id": task_id}, controller=controller)
    assert status["ok"] is True
    assert status["task"]["is_terminal"] is True
    assert status["task"]["budget_remaining"]["tokens"] is None

    listed = await tool_ralph({"action": "list"}, controller=controller)
    assert listed["count"] == 1
    assert listed["tasks"][0]["id"] == task_id
    json.dumps(listed)


async def test_tool_pause_resume_cancel_complete(tmp_path: Path):
    controller = RalphController(_store(tmp_path), runner=_completing_runner(hit_at=10))
    staged = await tool_ralph(
        {"action": "start", "objective": "staged", "max_iterations": 5, "run": False},
        controller=controller,
    )
    task_id = staged["task"]["id"]
    assert staged["task"]["status"] == STATUS_RUNNING
    assert staged["task"]["iteration"] == 0

    paused = await tool_ralph(
        {"action": "pause", "task_id": task_id, "reason": "hold"}, controller=controller)
    assert paused["task"]["status"] == STATUS_PAUSED
    assert paused["task"]["stop_detail"] == "hold"

    resumed = await tool_ralph(
        {"action": "resume", "task_id": task_id, "run": True}, controller=controller)
    assert resumed["task"]["status"] == STATUS_PAUSED_BUDGET
    assert resumed["task"]["iteration"] == 5
    assert resumed["task"]["resume_count"] == 1

    cancelled = await tool_ralph(
        {"action": "cancel", "task_id": task_id, "reason": "enough"},
        controller=controller,
    )
    assert cancelled["task"]["status"] == STATUS_CANCELLED
    assert cancelled["task"]["stop_detail"] == "enough"

    second = await tool_ralph(
        {"action": "start", "objective": "manual", "max_iterations": 5, "run": False},
        controller=controller,
    )
    completed = await tool_ralph(
        {
            "action": "complete",
            "task_id": second["task"]["id"],
            "summary": "shipped by hand",
        },
        controller=controller,
    )
    assert completed["task"]["status"] == STATUS_COMPLETED
    assert completed["task"]["progress"] == "shipped by hand"
    assert completed["task"]["stop_reason"] == STOP_REASON_MANUAL


async def test_tool_errors_are_structured(tmp_path: Path):
    controller = RalphController(_store(tmp_path))
    bad_action = await tool_ralph({"action": "explode"}, controller=controller)
    assert bad_action["ok"] is False
    assert bad_action["error"]["code"] == "RALPH_INVALID_TASK"
    assert "explode" in bad_action["error"]["message"]

    missing = await tool_ralph(
        {"action": "status", "task_id": "ralph-nope"}, controller=controller)
    assert missing["ok"] is False
    assert missing["error"]["code"] == "RALPH_TASK_NOT_FOUND"

    no_runner = await tool_ralph(
        {"action": "start", "objective": "no runner", "max_iterations": 2},
        controller=controller,
    )
    assert no_runner["ok"] is False
    assert no_runner["error"]["code"] == "RALPH_RUNNER_UNAVAILABLE"
    assert "runner" in no_runner["error"]["message"].lower()
    assert controller.list()[0].status == STATUS_RUNNING  # definition survived

    assert (await tool_ralph(None, controller=controller))["ok"] is False
    not_a_mapping = await tool_ralph(
        ["start"], controller=controller)  # type: ignore[arg-type]
    assert not_a_mapping["ok"] is False
    bad_filter = await tool_ralph(
        {"action": "list", "status": "bogus"}, controller=controller)
    assert bad_filter["ok"] is False


def test_tool_spec_and_registration_helper(tmp_path: Path):
    assert RALPH_TOOL_SPEC["type"] == "function"
    function = RALPH_TOOL_SPEC["function"]
    assert function["name"] == RALPH_TOOL_NAME == "ralph_task"
    assert function["parameters"]["required"] == ["action"]
    assert set(function["parameters"]["properties"]["action"]["enum"]) == set(
        RALPH_TOOL_ACTIONS)
    assert RALPH_TOOL_ACTIONS == (
        "start", "status", "list", "resume", "pause", "cancel", "complete")

    class FakeRegistry:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any], Any]] = []

        def register(self, name: str, spec: dict[str, Any], handler: Any) -> str:
            self.calls.append((name, spec, handler))
            return "registered"

    registry = FakeRegistry()
    controller = RalphController(_store(tmp_path), runner=_continuing_runner())
    assert register_ralph_tool(registry, controller=controller) == "registered"
    assert len(registry.calls) == 1
    name, spec, handler = registry.calls[0]
    assert name == RALPH_TOOL_NAME
    assert spec is RALPH_TOOL_SPEC
    result = asyncio.run(handler(
        {"action": "start", "objective": "registered", "max_iterations": 1, "run": False}))
    assert result["ok"] is True
    assert result["task"]["status"] == STATUS_RUNNING
    with pytest.raises(TypeError):
        register_ralph_tool(object(), controller=controller)


# ---------------------------------------------------------------------------
# HTTP surface (real router + real controller + real temp-dir store)
# ---------------------------------------------------------------------------

def test_http_full_lifecycle_with_disk_recovery(make_client):
    client, controller = make_client(_completing_runner(hit_at=4, tokens=100, duration=0.1))

    assert client.post("/api/ralph/tasks", json={"objective": ""}).status_code == 422

    created = client.post("/api/ralph/tasks", json={
        "objective": "ship the HTTP pack",
        "completion_promise": "<promise>DONE</promise>",
        "max_iterations": 10,
        "max_tokens": 200,
        "metadata": {"source": "router-test"},
    })
    assert created.status_code == 201, created.text
    body = created.json()
    task_id = body["id"]
    assert body["status"] == STATUS_PAUSED_BUDGET
    assert body["iteration"] == 2
    assert body["tokens_used"] == 200
    assert body["stop_reason"] == "budget:tokens"
    assert body["budget_remaining"] == {
        "iterations": 8, "tokens": 0, "duration_seconds": None}
    assert body["metadata"] == {"source": "router-test"}

    # The router wrote through the controller to the real store.
    on_disk = json.loads(controller.store.path_for(task_id).read_text(encoding="utf-8"))
    assert on_disk["status"] == STATUS_PAUSED_BUDGET
    assert on_disk["iteration"] == 2

    listed = client.get("/api/ralph/tasks")
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    fetched = client.get(f"/api/ralph/tasks/{task_id}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == task_id
    assert fetched.json()["completion_promise"] == "<promise>DONE</promise>"

    # Replace the controller instance with one that recovered from the same
    # directory; the client keeps talking to the same route and store root.
    recovered = RalphController(
        RalphStore(controller.store.root),
        runner=_completing_runner(hit_at=4, tokens=100, duration=0.1),
    )
    restored = recovered.status(task_id)
    assert restored.status == STATUS_PAUSED_BUDGET
    assert restored.iteration == 2
    assert restored.tokens_used == 200
    set_controller(recovered)

    resumed = client.post(
        f"/api/ralph/tasks/{task_id}/resume",
        json={"additional_tokens": 200, "reason": "top up"},
    )
    assert resumed.status_code == 200, resumed.text
    resumed_body = resumed.json()
    assert resumed_body["status"] == STATUS_COMPLETED
    assert resumed_body["iteration"] == 4
    assert resumed_body["tokens_used"] == 400
    assert resumed_body["max_tokens"] == 400
    assert resumed_body["resume_count"] == 1
    assert resumed_body["budget_remaining"]["tokens"] == 0
    assert resumed_body["stop_reason"] == STOP_REASON_PROMISE

    # Second task: staged, one bounded run, pause, resume (no runner), cancel.
    second = client.post("/api/ralph/tasks", json={
        "objective": "cancel me", "max_iterations": 3, "run": False})
    assert second.status_code == 201
    second_id = second.json()["id"]
    assert second.json()["status"] == STATUS_RUNNING
    assert second.json()["iteration"] == 0

    one_round = client.post(f"/api/ralph/tasks/{second_id}/run", json={"max_rounds": 1})
    assert one_round.status_code == 200
    assert one_round.json()["iteration"] == 1

    paused = client.post(f"/api/ralph/tasks/{second_id}/pause", json={"reason": "hold"})
    assert paused.status_code == 200
    assert paused.json()["status"] == STATUS_PAUSED
    assert paused.json()["stop_detail"] == "hold"
    no_op = client.post(f"/api/ralph/tasks/{second_id}/run")
    assert no_op.status_code == 200
    assert no_op.json()["status"] == STATUS_PAUSED

    running_again = client.post(
        f"/api/ralph/tasks/{second_id}/resume", json={"run": False})
    assert running_again.json()["status"] == STATUS_RUNNING

    cancelled = client.post(
        f"/api/ralph/tasks/{second_id}/cancel", json={"reason": "done with it"})
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == STATUS_CANCELLED
    assert cancelled.json()["stop_detail"] == "done with it"

    conflict = client.post(f"/api/ralph/tasks/{second_id}/pause")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "RALPH_INVALID_TRANSITION"

    missing = client.get("/api/ralph/tasks/ralph-missing")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "RALPH_TASK_NOT_FOUND"

    completed_list = client.get("/api/ralph/tasks", params={"status": "completed"})
    assert completed_list.json()["count"] == 1
    assert completed_list.json()["tasks"][0]["id"] == task_id
    assert client.get("/api/ralph/tasks", params={"status": "bogus"}).status_code == 400


def test_http_start_without_runner_is_503(make_client):
    client, _controller = make_client(None)
    response = client.post(
        "/api/ralph/tasks", json={"objective": "no runner", "max_iterations": 3})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "RALPH_RUNNER_UNAVAILABLE"

    listing = client.get("/api/ralph/tasks").json()
    assert listing["count"] == 1
    assert listing["tasks"][0]["status"] == STATUS_RUNNING
    assert listing["tasks"][0]["iteration"] == 0


def test_http_runner_exception_is_folded_not_500(make_client):
    client, _controller = make_client(_raising_runner("provider exploded"))
    created = client.post("/api/ralph/tasks", json={
        "objective": "broken provider", "max_iterations": 10})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == STATUS_FAILED
    assert body["iteration"] == 3
    assert body["stop_reason"] == STOP_REASON_FAILURES
    assert [report["error_type"] for report in body["reports"]] == ["ValueError"] * 3


def test_http_resume_requires_budget_when_paused_by_budget(make_client):
    client, _controller = make_client(_continuing_runner(tokens=50, duration=0.0))
    created = client.post("/api/ralph/tasks", json={
        "objective": "budget", "max_iterations": 10, "max_tokens": 50})
    assert created.json()["status"] == STATUS_PAUSED_BUDGET
    task_id = created.json()["id"]

    response = client.post(
        f"/api/ralph/tasks/{task_id}/resume", json={"run": False})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "RALPH_INVALID_TASK"
    assert "additional budget" in response.json()["detail"]["message"]

    cleared = client.post(
        f"/api/ralph/tasks/{task_id}/resume",
        json={"additional_iterations": 1, "run": False},
    )
    assert cleared.status_code == 400  # iterations were not the exhausted dimension
    assert "tokens" in cleared.json()["detail"]["message"]


# ---------------------------------------------------------------------------
# Delegation bridge: real delegate_task calls through a duck-typed recorder
# ---------------------------------------------------------------------------

class _FakeDelegation:
    """Duck-typed ``DelegationService``: records calls, replays child results."""

    def __init__(self, children: list[dict[str, Any]]) -> None:
        self._children = list(children)
        self.calls: list[dict[str, Any]] = []

    async def delegate_task(self, prompt, context, extra, **kwargs: Any):
        self.calls.append({
            "prompt": prompt, "context": context, "extra": extra, **kwargs,
        })
        if not self._children:
            raise AssertionError("fake delegation ran out of child results")
        return self._children.pop(0)


def _child_report(
    report: dict[str, Any],
    *,
    tokens: int = 7,
    duration_ms: int = 50,
) -> dict[str, Any]:
    return {
        "schema_valid": True,
        "result": json.dumps(report),
        "tokens": tokens,
        "duration_ms": duration_ms,
    }


async def test_delegation_bridge_passes_objective_and_previous_handoff(tmp_path: Path):
    reports = [
        {"status": "continue", "summary": "step one", "evidence": [],
         "nextSteps": ["do step two"], "blocker": ""},
        {"status": "complete", "summary": "all done", "evidence": ["proof"],
         "nextSteps": [], "blocker": ""},
    ]
    delegation = _FakeDelegation([_child_report(reports[0]), _child_report(reports[1])])
    controller = RalphController(
        _store(tmp_path),
        runner=delegation_runner(
            delegation, cwd="C:/workspace", child_options={"workspace_trusted": True}),
    )
    task = await controller.start("objective: ship PACK-19", max_iterations=4)
    assert task.status == STATUS_COMPLETED
    assert task.iteration == 2
    assert task.tokens_used == 14
    assert task.duration_seconds == pytest.approx(0.1)
    assert task.progress == "all done"
    assert task.last_handoff["status"] == "complete"

    assert len(delegation.calls) == 2
    first, second = delegation.calls
    assert "objective: ship PACK-19" in first["prompt"]
    assert "Ralph round: 1 of 4" in first["prompt"]
    assert "this is the first round" in first["prompt"]
    assert first["context"] is None and first["extra"] is None
    assert first["output_schema"] is REPORT_SCHEMA
    assert first["executor"] == "atlas"
    assert first["background"] is False
    assert first["cwd"] == "C:/workspace"
    assert first["atlas_options"] == {"workspace_trusted": True}
    assert first["event_metadata"]["kind"] == "ralph-task"
    assert first["event_metadata"]["round"] == 1

    # The second child sees the first child's structured handoff, not a dump.
    assert "step one" in second["prompt"]
    assert "do step two" in second["prompt"]


async def test_delegation_bridge_blocked_counts_towards_breaker(tmp_path: Path):
    blocked = {"status": "blocked", "summary": "stuck", "evidence": [],
               "nextSteps": [], "blocker": "needs credentials"}
    delegation = _FakeDelegation([_child_report(blocked) for _ in range(3)])
    controller = RalphController(_store(tmp_path), runner=delegation_runner(delegation))
    task = await controller.start("blocked objective", max_iterations=10)
    assert task.status == STATUS_FAILED
    assert task.iteration == 3
    assert task.consecutive_failures == 3
    assert task.last_error == "blocked: needs credentials"
    assert task.reports[0]["failure"] == "blocked: needs credentials"


async def test_delegation_bridge_malformed_child_report_is_a_failed_round(tmp_path: Path):
    delegation = _FakeDelegation([
        {"schema_valid": True, "result": "definitely not json"},
        {"schema_valid": True, "result": json.dumps({"status": "continue"})},
        {"schema_valid": False, "schema_errors": ["missing summary"]},
    ])
    controller = RalphController(
        _store(tmp_path), runner=delegation_runner(delegation), failure_threshold=5)
    created = controller.create("malformed", max_iterations=5)

    first = await controller.tick(created.id)
    assert first.status == STATUS_RUNNING
    assert first.consecutive_failures == 1
    assert first.last_error.startswith("invalid child report: ")

    second = await controller.tick(created.id)
    assert second.consecutive_failures == 2
    assert second.last_error.startswith("invalid child report: ")

    third = await controller.tick(created.id)
    assert third.consecutive_failures == 3
    assert "schema-valid" in third.last_error
    assert third.status == STATUS_RUNNING


async def test_delegation_bridge_delegate_exception_becomes_failure(tmp_path: Path):
    class ExplodingDelegation:
        async def delegate_task(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("delegate down")

    controller = RalphController(
        _store(tmp_path),
        runner=delegation_runner(ExplodingDelegation()),
        failure_threshold=2,
    )
    created = controller.create("explode", max_iterations=5)
    task = await controller.run_to_rest(created.id)
    assert task.status == STATUS_FAILED
    assert task.iteration == 2
    assert task.last_error == "RuntimeError: delegate down"


async def test_delegation_bridge_handoff_survives_controller_restart(tmp_path: Path):
    store = _store(tmp_path)
    continue_report = {"status": "continue", "summary": "step one", "evidence": [],
                       "nextSteps": ["do step two"], "blocker": ""}
    first_delegation = _FakeDelegation([_child_report(continue_report)])
    first_controller = RalphController(store, runner=delegation_runner(first_delegation))
    created = first_controller.create("handoff restart", max_iterations=5)
    first = await first_controller.tick(created.id)
    assert first.status == STATUS_RUNNING
    assert first.last_handoff["summary"] == "step one"

    complete_report = {"status": "complete", "summary": "done", "evidence": ["proof"],
                       "nextSteps": [], "blocker": ""}
    second_delegation = _FakeDelegation([_child_report(complete_report)])
    second_controller = RalphController(
        RalphStore(store.root), runner=delegation_runner(second_delegation))
    task = await second_controller.run_to_rest(created.id)
    assert task.status == STATUS_COMPLETED
    assert "step one" in second_delegation.calls[0]["prompt"]


async def test_delegation_bridge_uses_task_metadata_cwd(tmp_path: Path):
    report = {"status": "complete", "summary": "done", "evidence": ["proof"],
              "nextSteps": [], "blocker": ""}
    delegation = _FakeDelegation([_child_report(report)])
    controller = RalphController(_store(tmp_path), runner=delegation_runner(delegation))
    task = await controller.start(
        "metadata cwd", max_iterations=2, metadata={"cwd": "C:/task-workspace"})
    assert task.status == STATUS_COMPLETED
    assert delegation.calls[0]["cwd"] == "C:/task-workspace"
