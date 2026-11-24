"""Wave 8 / W8-3: schedules and Jobs are one production system.

Evidence covered here (every test is ``@pytest.mark.unit``; no model, no
network, no real user data):

1. Goal judge / continuation inside the ScheduleEngine dispatch: fake clock +
   real spawned subprocesses for both the turn and the judge.
2. Cross-process advisory lock over ``schedules.json`` and ``jobs.json``:
   concurrent workers, timeout, exception release, reentrancy.
3. Jobs orphan recovery: PID + start_time + argv fingerprint verification,
   a real child tree is terminated only when confirmed, a reused-PID record is
   left alone.
4. ``/api/schedules`` and ``/api/goals`` end-to-end through the real router with
   an exploding legacy scheduler in ``services`` (proving it is never
   consulted), plus legacy ``schedules.toml`` readability and first-write
   migration.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.automation.file_lock import LockTimeoutError, advisory_lock
from atlas.automation.goal_judge import (
    GOAL_ACTION_PREFIX,
    GoalCycleRunner,
    GoalTurnNotReadyError,
    SessionSyncGoalApi,
    build_model_judge,
    goal_session_id,
)
from atlas.automation.schedule_engine import ScheduleEngine
from atlas.automation.schedule_store import ScheduleStore
from atlas.jobs.engine import LEDGER_VERSION, JobEngine, JobLedger, JobState
from atlas.jobs.orphan import (
    ProcessIdentity,
    command_fingerprint,
    process_start_time,
    verify_orphan,
)

_DTO_FIELDS = {
    "id", "name", "description", "trigger_type", "trigger_args", "action",
    "status", "tags", "created_at", "updated_at", "last_run_at", "next_run_at",
    "run_count", "runs",
}


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class ExplodingScheduler:
    """Any attribute access is a failed assertion: routes must not use it."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raise AssertionError(f"legacy AtlasScheduler was consulted for .{name}")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run_cli(argv: list[str], *, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)


# ---------------------------------------------------------------------------
# 1. Goal cycle: fake clock tick → real subprocess turn + real subprocess judge
# ---------------------------------------------------------------------------

_TURN_SCRIPT = """
import sys
counter, prompts, prompt = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    n = int(open(counter, encoding="utf-8").read().strip() or "0")
except Exception:
    n = 0
n += 1
open(counter, "w", encoding="utf-8").write(str(n))
with open(prompts, "a", encoding="utf-8") as fh:
    fh.write(prompt.replace("\\n", "\\\\n") + "\\n")
print(f"assistant-turn-{n}")
"""

_JUDGE_SCRIPT = """
import json, sys
counter, goal, response = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    n = int(open(counter, encoding="utf-8").read().strip() or "0")
except Exception:
    n = 0
n += 1
open(counter, "w", encoding="utf-8").write(str(n))
verdict = "continue" if n == 1 else "done"
print(json.dumps({"verdict": verdict, "reason": f"judged turn {n}"}))
"""


@pytest.mark.unit
def test_timed_goal_cycle_continues_through_real_subprocesses(tmp_path) -> None:
    """Fake clock fires the row; the judge loop runs real child processes."""
    from atlas.engine.session_sync import goal_events, goal_state, set_goal

    home = tmp_path / "engine"
    work = tmp_path / "work"
    counter = work / "turns.txt"
    prompts = work / "prompts.txt"
    judge_counter = work / "judge.txt"
    turn_script = _write(work / "turn.py", _TURN_SCRIPT)
    judge_script = _write(work / "judge.py", _JUDGE_SCRIPT)

    async def turn_runner(request) -> str:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(turn_script),
            str(counter), str(prompts), request.prompt,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate()
        assert process.returncode == 0, err.decode("utf-8", "replace")
        return out.decode("utf-8").strip()

    def judge(goal: str, response: str, state: Any) -> tuple[str, str]:
        result = _run_cli(
            [sys.executable, "-I", str(judge_script), str(judge_counter), goal, response],
            timeout=30.0,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        return str(data["verdict"]), str(data["reason"])

    plain: list[dict[str, Any]] = []

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        plain.append(payload)
        return {"text": "plain", "session_id": payload.get("session_id", "")}

    clock = FakeClock(datetime(2026, 11, 21, 6, 0, tzinfo=UTC))
    runner = GoalCycleRunner(
        turn_runner=turn_runner,
        judge=judge,
        goal_api=SessionSyncGoalApi(home),
    )
    engine = ScheduleEngine(
        ScheduleStore(tmp_path / "schedules.json"),
        dispatch=dispatch,
        goal_dispatch=runner,
        default_timezone="UTC",
        clock=clock,
    )
    engine.create(
        id="goal-row",
        name="Goal row",
        trigger_type="interval",
        trigger_args={"seconds": 60},
        action=f"{GOAL_ACTION_PREFIX}goal-row",
        tags=["goal"],
    )
    session = goal_session_id("goal-row")
    set_goal(home, session, "Produce the weekly status report.")

    first = asyncio.run(engine.tick())
    assert first["fired"] == [], "an interval row is not due at its creation instant"

    clock.advance(61)
    fired = asyncio.run(engine.tick())
    assert len(fired["fired"]) == 1 and fired["failed"] == [], fired

    assert counter.read_text(encoding="utf-8") == "2", "two real turns ran"
    assert judge_counter.read_text(encoding="utf-8") == "2", "two real judge calls ran"
    history = engine.history("goal-row")
    assert history["total"] == 1
    assert history["records"][0]["status"] == "ok"
    assert history["records"][0]["session_id"] == session

    prompts_seen = prompts.read_text(encoding="utf-8").splitlines()
    assert len(prompts_seen) == 2
    assert prompts_seen[0] == "Produce the weekly status report."
    assert prompts_seen[1] != prompts_seen[0], "the second turn uses the continuation prompt"

    state = goal_state(home, session)
    assert state is not None
    assert state["status"] == "done"
    assert state["turns_used"] == 2
    assert state["last_reason"] == "judged turn 2"

    events = [item["event"] for item in goal_events(home, session)]
    assert events[0] == "goal.triggered"
    assert events.count("goal.evaluated") == 2

    assert plain == [], "a goal row must never go through the plain turn dispatch"

    # The row cadence keeps firing, but a done goal is skipped without a turn.
    clock.advance(61)
    skipped = asyncio.run(engine.tick())
    assert skipped["failed"] == []
    assert counter.read_text(encoding="utf-8") == "2"
    assert engine.history("goal-row")["total"] == 2

    # run_goal_cycle is the API the old run_drive call path delegates to: it
    # drives the goal directly and does not add a schedule history entry.
    set_goal(home, session, "Second objective for the same row.")
    direct = asyncio.run(engine.run_goal_cycle("goal-row", trigger="manual"))
    assert direct["task_id"] == "goal-row"
    assert direct["verdict"] == "done"  # the scripted judge answers done from call 3 on
    assert direct["turns"] == 1
    assert engine.history("goal-row")["total"] == 2, "direct cycles leave schedule state alone"


@pytest.mark.unit
def test_model_goal_judge_adapter_uses_a_fake_model_manager() -> None:
    """The production judge adapter is exercisable without any network call."""

    class FakeResult:
        text = '{"verdict": "done", "reason": "all requested work is present"}'

    class FakeRouter:
        def __init__(self) -> None:
            self.calls = 0

        async def complete_for(self, model, purpose, messages, max_tokens=None):
            self.calls += 1
            assert purpose == "goal_judge"
            assert any("GOAL:" in item["content"] for item in messages)
            return FakeResult()

    class FakeManager:
        model_router = FakeRouter()
        current_model = "fake-model"

    class FakeGoalState:
        def has_contract(self) -> bool:
            return False

    assert build_model_judge(None) is None
    judge = build_model_judge(FakeManager())
    assert judge is not None
    assert judge("ship the report", "the report is shipped", FakeGoalState()) == (
        "done",
        "all requested work is present",
    )
    assert FakeManager.model_router.calls == 1


@pytest.mark.unit
def test_goal_turn_unavailable_defers_without_pausing(tmp_path) -> None:
    """A turn seam that is not ready yet must not pause the user's goal."""
    from atlas.engine.session_sync import goal_state, set_goal

    home = tmp_path / "engine"
    session = goal_session_id("deferred-goal")
    set_goal(home, session, "Wait for the orchestrator to come up.")

    async def runner(request) -> str:  # pragma: no cover - always raises
        raise GoalTurnNotReadyError("orchestrator is not ready")

    cycle = GoalCycleRunner(
        turn_runner=runner,
        judge=lambda goal, response, state: ("continue", ""),
        goal_api=SessionSyncGoalApi(home),
    )
    result = asyncio.run(cycle.run(task_id="deferred-goal", trigger="timed"))
    assert result["ok"] is False
    assert result["verdict"] == "turn_unavailable"
    state = goal_state(home, session)
    assert state is not None and state["status"] == "active", (
        "a not-ready turn is retried by the engine backoff, never a goal pause"
    )


# ---------------------------------------------------------------------------
# 2. Cross-process advisory lock
# ---------------------------------------------------------------------------

_LOCK_WORKER = """
import sys, time
from atlas.automation.file_lock import advisory_lock, LockTimeoutError
from atlas.automation.schedule_store import (
    ScheduleStore,
    normalize_schedule_record,
)
from atlas.jobs.engine import JobLedger

mode, target = sys.argv[1], sys.argv[2]
prefix = sys.argv[3] if len(sys.argv) > 3 else "w"
count = int(sys.argv[4]) if len(sys.argv) > 4 else 0

if mode == "store":
    store = ScheduleStore(target)
    for index in range(count):
        task_id = f"{prefix}-{index}"
        def commit(state, task_id=task_id):
            state["tasks"][task_id] = normalize_schedule_record(
                {
                    "id": task_id, "name": task_id, "trigger_type": "interval",
                    "trigger_args": {"seconds": 60}, "action": "agent:noop",
                    "status": "paused",
                },
                task_id=task_id,
            )
        store.mutate(commit)
        time.sleep(0.002)
    print("done")
elif mode == "jobs":
    ledger = JobLedger(target)
    for index in range(count):
        def append(records, index=index):
            records.append({
                "id": f"{prefix}-{index}", "kind": "fake", "label": "",
                "state": "succeeded", "submitted_at": 0.0,
                "version": 1,
            })
        ledger.mutate(append)
        time.sleep(0.002)
    print("done")
elif mode == "hold":
    with advisory_lock(target, timeout=10):
        print("held", flush=True)
        time.sleep(float(sys.argv[3]))
elif mode == "wait":
    started = time.monotonic()
    try:
        with advisory_lock(target, timeout=float(sys.argv[3])):
            print(f"acquired {time.monotonic() - started:.3f}")
    except LockTimeoutError:
        print(f"timeout {time.monotonic() - started:.3f}")
else:
    raise SystemExit(f"unknown mode {mode}")
"""


@pytest.mark.unit
def test_advisory_lock_is_cross_process_and_loses_no_state(tmp_path) -> None:
    from atlas.automation.file_lock import (
        DEFAULT_LOCK_TIMEOUT_SECONDS as SHARED_LOCK_TIMEOUT,
    )
    from atlas.jobs.engine import DEFAULT_LOCK_TIMEOUT_SECONDS as JOB_LOCK_TIMEOUT

    assert JOB_LOCK_TIMEOUT == SHARED_LOCK_TIMEOUT, (
        "atlas.jobs keeps its default locally to stay import-light; it must not drift"
    )
    worker = _write(tmp_path / "lock_worker.py", _LOCK_WORKER)

    # -- schedules.json: 4 processes × 10 read-modify-write cycles -----------
    state_path = tmp_path / "schedules.json"
    processes = [
        subprocess.Popen(
            [sys.executable, "-I", str(worker), "store", str(state_path), f"w{index}", "10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace",
        )
        for index in range(4)
    ]
    for process in processes:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, err
        assert "done" in out
    snapshot = ScheduleStore(state_path).snapshot()
    assert len(snapshot["tasks"]) == 40, (
        "every concurrent read-modify-write survived; a lost update would drop ids"
    )

    # -- jobs.json: 4 processes × 5 locked appends ---------------------------
    jobs_root = tmp_path / "jobs"
    processes = [
        subprocess.Popen(
            [sys.executable, "-I", str(worker), "jobs", str(jobs_root), f"j{index}", "5"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace",
        )
        for index in range(4)
    ]
    for process in processes:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, err
        assert "done" in out
    assert len(JobLedger(jobs_root).load()) == 20

    # -- timeout while a different process holds the lock --------------------
    target = tmp_path / "contended.json"
    holder = subprocess.Popen(
        [sys.executable, "-I", str(worker), "hold", str(target), "3.0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace",
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "held"
    started = time.monotonic()
    waiter = _run_cli([sys.executable, "-I", str(worker), "wait", str(target), "0.5"])
    elapsed = time.monotonic() - started
    holder.communicate(timeout=30)
    assert waiter.returncode == 0, waiter.stderr
    assert waiter.stdout.startswith("timeout"), waiter.stdout
    assert 0.35 <= elapsed < 3.0, f"timeout honoured, got {elapsed:.2f}s"

    after = _run_cli([sys.executable, "-I", str(worker), "wait", str(target), "2.0"])
    assert after.stdout.startswith("acquired"), after.stdout

    # -- exception release + same-thread reentrancy -------------------------
    with pytest.raises(RuntimeError):
        with advisory_lock(target, timeout=1.0):
            raise RuntimeError("boom")
    with advisory_lock(target, timeout=1.0):
        with advisory_lock(target, timeout=1.0):
            pass
    # Another thread must not slip in while this thread holds the lock.
    outcome: list[str] = []

    def contender() -> None:
        try:
            with advisory_lock(target, timeout=0.2):
                outcome.append("acquired")
        except LockTimeoutError:
            outcome.append("timeout")

    with advisory_lock(target, timeout=1.0):
        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(timeout=30)
    assert outcome == ["timeout"], outcome


# ---------------------------------------------------------------------------
# 3. Jobs orphan PID fingerprint verification and safe termination
# ---------------------------------------------------------------------------


def _running_record(
    job_id: str,
    *,
    pid: int | None,
    start_time: float | None,
    fingerprint: str,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "kind": "sleeper",
        "label": "orphan probe",
        "state": "running",
        "submitted_at": time.time() - 30,
        "started_at": time.time() - 30,
        "pid": pid,
        "pid_start_time": start_time,
        "command_fingerprint": fingerprint,
        "stdout": "",
        "stderr": "",
        "version": LEDGER_VERSION,
    }


def _write_ledger(root: Path, records: list[dict[str, Any]]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "jobs.json").write_text(
        json.dumps({"version": LEDGER_VERSION, "saved_at": time.time(), "jobs": records}),
        encoding="utf-8",
    )


@pytest.mark.unit
def test_orphan_pid_fingerprint_verdicts() -> None:
    argv = ["C:\\Python311\\python.exe", "job_script.py", "arg-1"]
    fingerprint = command_fingerprint(argv)
    live = ProcessIdentity(pid=4242, start_time=1000.0, cmdline=tuple(argv))
    inspector = lambda pid: live  # noqa: E731 - tiny fake

    confirmed = verify_orphan(
        {"pid": 4242, "pid_start_time": 1000.0, "command_fingerprint": fingerprint},
        inspector=inspector,
    )
    assert confirmed.decision == "confirmed" and confirmed.killable

    same = command_fingerprint(["python.exe", "job_script.py", "arg-1"])
    assert same == command_fingerprint(argv), "argv[0] directory spelling is ignored"

    reused = verify_orphan(
        {"pid": 4242, "pid_start_time": 500.0, "command_fingerprint": fingerprint},
        inspector=inspector,
    )
    assert reused.decision == "identity_mismatch" and not reused.killable

    changed = verify_orphan(
        {
            "pid": 4242,
            "pid_start_time": 1000.0,
            "command_fingerprint": command_fingerprint(["other.exe"]),
        },
        inspector=inspector,
    )
    assert changed.decision == "command_mismatch" and not changed.killable

    legacy = verify_orphan({"pid": 4242}, inspector=inspector)
    assert legacy.decision == "unverifiable" and not legacy.killable

    dead = verify_orphan({"pid": 4242}, inspector=lambda pid: None)
    assert dead.decision == "already_dead" and not dead.killable

    absent = verify_orphan({}, inspector=inspector)
    assert absent.decision == "no_process"

    self_guard = verify_orphan({"pid": 77, "pid_start_time": 1.0}, current_pid=77)
    assert self_guard.decision == "unverifiable"


async def _spawn_sleeper(
    work: Path, name: str
) -> tuple[asyncio.subprocess.Process, tuple[str, ...], Path]:
    script = _write(
        work / f"{name}.py",
        "import sys, time\n"
        "open(sys.argv[1], 'w', encoding='utf-8').write('ready')\n"
        "time.sleep(60)\n",
    )
    marker = work / f"{name}.ready"
    argv = (sys.executable, "-I", str(script), str(marker))
    process = await asyncio.create_subprocess_exec(*argv)
    deadline = time.monotonic() + 15
    while not marker.exists():
        if time.monotonic() >= deadline:
            process.kill()
            raise AssertionError(f"child {name} did not start")
        await asyncio.sleep(0.02)
    return process, argv, marker


@pytest.mark.unit
async def test_job_engine_kills_only_a_fingerprint_verified_child(tmp_path) -> None:
    work = tmp_path / "work"

    # -- confirmed identity: the real child tree is terminated ---------------
    process, argv, _marker = await _spawn_sleeper(work, "verified")
    start_time = await asyncio.to_thread(process_start_time, process.pid)
    assert start_time is not None, "psutil must report the child creation time"
    root = tmp_path / "jobs-verified"
    _write_ledger(root, [
        _running_record(
            "job-killed",
            pid=process.pid,
            start_time=start_time,
            fingerprint=command_fingerprint(argv),
        )
    ])
    engine = JobEngine(root)
    await engine.start()
    recovered = engine.get("job-killed")
    assert recovered is not None
    assert recovered.state == JobState.INTERRUPTED
    assert "interrupted" in (recovered.error or "")
    await asyncio.wait_for(process.wait(), timeout=20)
    assert process.returncode is not None, "the verified orphan must be gone"
    record = next(
        item for item in JobLedger(root).load() if item.get("id") == "job-killed"
    )
    assert record["orphan_recovery"]["decision"] == "killed"
    await engine.shutdown()

    # -- reused PID (wrong start_time): never signal the live process -------
    survivor, argv2, _ = await _spawn_sleeper(work, "survivor")
    recorded_start = await asyncio.to_thread(process_start_time, survivor.pid)
    assert recorded_start is not None
    root2 = tmp_path / "jobs-mismatch"
    _write_ledger(root2, [
        _running_record(
            "job-kept",
            pid=survivor.pid,
            start_time=recorded_start - 3600.0,
            fingerprint=command_fingerprint(argv2),
        )
    ])
    engine2 = JobEngine(root2)
    await engine2.start()
    kept = engine2.get("job-kept")
    assert kept is not None and kept.state == JobState.INTERRUPTED
    assert survivor.returncode is None, "a fingerprint mismatch must not kill the process"
    record2 = next(
        item for item in JobLedger(root2).load() if item.get("id") == "job-kept"
    )
    assert record2["orphan_recovery"]["decision"] == "identity_mismatch"
    survivor.kill()
    await survivor.wait()
    await engine2.shutdown()


# ---------------------------------------------------------------------------
# 4. HTTP end-to-end: /api/schedules + /api/goals on the engine only
# ---------------------------------------------------------------------------


def _http_client(tmp_path, monkeypatch, *, engine: ScheduleEngine, legacy_toml: Path | None = None):
    import atlas.api.schedules_router as schedules_router_module
    import atlas.api.scheduling_router as scheduling_router

    if legacy_toml is not None:
        monkeypatch.setattr(
            schedules_router_module, "default_legacy_schedules_path", lambda: legacy_toml
        )
    else:
        monkeypatch.setattr(
            schedules_router_module,
            "default_legacy_schedules_path",
            lambda: tmp_path / "absent-schedules.toml",
        )
    services = AppServices()
    services.schedule_engine = engine
    services.scheduler = ExplodingScheduler()
    app = FastAPI()
    app.state.services = services
    app.include_router(scheduling_router.router)
    return TestClient(app), services


@pytest.mark.unit
def test_schedules_and_goals_end_to_end_without_the_legacy_scheduler(tmp_path, monkeypatch) -> None:
    import atlas.config as atlas_config

    monkeypatch.setattr(atlas_config, "DATA_ROOT", tmp_path / "data")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    clock = FakeClock(datetime(2026, 11, 21, 6, 0, tzinfo=UTC))
    plain: list[dict[str, Any]] = []

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        plain.append(payload)
        return {"text": "ok", "session_id": payload.get("session_id", "")}

    prompts: list[str] = []
    verdicts = iter([("continue", "one more step"), ("done", "goal complete")])

    async def turn_runner(request) -> str:
        prompts.append(request.prompt)
        return f"assistant-{len(prompts)}"

    def judge(goal: str, response: str, state: Any) -> tuple[str, str]:
        return next(verdicts)

    engine = ScheduleEngine(
        ScheduleStore(tmp_path / "schedules.json"),
        dispatch=dispatch,
        goal_dispatch=GoalCycleRunner(
            turn_runner=turn_runner,
            judge=judge,
            goal_api=SessionSyncGoalApi(tmp_path / "data/engine"),
        ),
        clock=clock,
    )
    client, services = _http_client(tmp_path, monkeypatch, engine=engine)
    try:
        created = client.post(
            "/api/schedules",
            json={
                "id": "http-task",
                "name": "HTTP task",
                "trigger_type": "interval",
                "trigger_args": {"seconds": 120},
                "action": "agent:from http",
                "tags": ["http"],
            },
        )
        assert created.status_code == 200, created.text
        assert set(created.json()) == _DTO_FIELDS

        listing = client.get("/api/schedules")
        assert listing.status_code == 200
        assert listing.json()["count"] == 1

        run = client.post("/api/schedules/http-task/run")
        assert run.status_code == 200, run.text
        assert len(plain) == 1
        assert plain[0]["message"] == "from http"
        assert engine.history("http-task")["records"][0]["status"] == "ok"

        goal = client.post(
            "/api/goals",
            json={
                "id": "weekly",
                "name": "Weekly review",
                "goal": "Review this week and list priorities.",
                "trigger_type": "interval",
                "trigger_args": {"hours": 1},
            },
        )
        assert goal.status_code == 201, goal.text
        assert goal.json()["goal"] == "Review this week and list priorities."
        assert goal.json()["goal_status"] == "active"

        goals = client.get("/api/goals")
        assert goals.status_code == 200
        assert [item["id"] for item in goals.json()["goals"]] == ["weekly"]

        run_goal = client.post("/api/goals/weekly/run")
        assert run_goal.status_code == 200, run_goal.text
        assert len(prompts) == 2, "execute → judge → continue ran two turns"
        assert len(plain) == 1, "the goal row never used the plain turn dispatch"

        detail = client.get("/api/goals/weekly")
        assert detail.status_code == 200
        assert detail.json()["goal_status"] == "done"
        assert detail.json()["goal_progress"]["turns_used"] == 2

        # The exploding legacy scheduler in AppServices was never touched; if it
        # had been, every request above would have failed with AssertionError.
        assert services.scheduler is not None
    finally:
        client.close()


_LEGACY_TOML = """
[tasks.legacy-report]
name = "Legacy report"
description = "imported from the old scheduler"
trigger_type = "cron"
action = "agent:legacy hello"
status = "active"
created_at = "2026-11-01T00:00:00+00:00"
updated_at = "2026-11-01T00:00:00+00:00"
last_run_at = ""
next_run_at = ""
run_count = 0
tags = ["legacy"]
trigger_args_json = "{\\"minute\\": \\"*/15\\", \\"hour\\": \\"*\\"}"
"""


@pytest.mark.unit
def test_legacy_toml_rows_are_readable_and_migrate_on_first_write(tmp_path, monkeypatch) -> None:
    import atlas.config as atlas_config

    monkeypatch.setattr(atlas_config, "DATA_ROOT", tmp_path / "data")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    legacy_toml = _write(tmp_path / "schedules.toml", _LEGACY_TOML)

    clock = FakeClock(datetime(2026, 11, 21, 6, 5, tzinfo=UTC))
    dispatched: list[dict[str, Any]] = []

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        dispatched.append(payload)
        return {"text": "ok"}

    engine = ScheduleEngine(
        ScheduleStore(tmp_path / "schedules.json"),
        dispatch=dispatch,
        clock=clock,
    )
    client, _services = _http_client(
        tmp_path, monkeypatch, engine=engine, legacy_toml=legacy_toml
    )
    try:
        listing = client.get("/api/schedules")
        assert listing.status_code == 200
        tasks = listing.json()["tasks"]
        assert [task["id"] for task in tasks] == ["legacy-report"]
        assert tasks[0]["status"] == "active"
        assert set(tasks[0]) == _DTO_FIELDS
        assert engine.get("legacy-report") is None, "listing is read-only for the legacy file"

        run = client.post("/api/schedules/legacy-report/run")
        assert run.status_code == 200, run.text
        assert engine.get("legacy-report") is not None
        assert len(dispatched) == 1
        assert dispatched[0]["message"] == "legacy hello"
        assert engine.history("legacy-report")["records"][0]["status"] == "ok"

        paused_text = legacy_toml.read_text(encoding="utf-8")
        assert 'status = "paused"' in paused_text, (
            "the legacy row is paused in its own file so a still-running legacy "
            "scheduler cannot double-fire the occurrence"
        )
        marker = tmp_path / "schedules.toml.migrated"
        assert marker.is_file()
        assert "legacy-report" in json.loads(marker.read_text(encoding="utf-8"))

        after = client.get("/api/schedules")
        assert [task["id"] for task in after.json()["tasks"]] == ["legacy-report"]
        assert after.json()["tasks"][0]["status"] == "active", (
            "the engine row keeps the recorded status; only the legacy file is paused"
        )

        deleted = client.delete("/api/schedules/legacy-report")
        assert deleted.status_code == 200
        assert engine.list() == []
        assert client.get("/api/schedules").json()["count"] == 0, (
            "the migrated marker stops the deleted row from resurrecting"
        )
    finally:
        client.close()


@pytest.mark.unit
def test_schedule_facade_never_resolves_services_scheduler() -> None:
    """A facade built from services ignores every legacy scheduler attribute."""
    from atlas.api.schedules_router import ScheduleFacade

    services = AppServices()
    services.schedule_engine = None
    services.scheduler = ExplodingScheduler()
    facade = ScheduleFacade.from_services(services)
    assert facade.engine is None
    assert facade.legacy is None, "legacy execution authority must not be auto-resolved"
    assert facade.merged_list() == []


_LEGACY_GOAL_TOML = """
[tasks.legacy-goal]
name = "Legacy goal"
description = "pre-C3R goal row"
trigger_type = "interval"
action = "goal"
goal = "Review this week and list priorities."
goal_status = "active"
status = "active"
created_at = "2026-11-01T00:00:00+00:00"
updated_at = "2026-11-01T00:00:00+00:00"
run_count = 0
trigger_args_json = "{\\"hours\\": 1}"
"""


@pytest.mark.unit
def test_legacy_goal_row_imports_its_objective_once(tmp_path, monkeypatch) -> None:
    """A pre-C3R goal row becomes an engine goal row with the same objective."""
    import atlas.config as atlas_config

    monkeypatch.setattr(atlas_config, "DATA_ROOT", tmp_path / "data")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    legacy_toml = _write(tmp_path / "schedules.toml", _LEGACY_GOAL_TOML)

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        return {"text": "ok"}

    clock = FakeClock(datetime(2026, 11, 21, 6, 5, tzinfo=UTC))
    engine = ScheduleEngine(
        ScheduleStore(tmp_path / "schedules.json"),
        dispatch=dispatch,
        clock=clock,
    )
    client, _services = _http_client(
        tmp_path, monkeypatch, engine=engine, legacy_toml=legacy_toml
    )
    try:
        goals = client.get("/api/goals")
        assert goals.status_code == 200, goals.text
        payload = goals.json()["goals"]
        assert [item["id"] for item in payload] == ["legacy-goal"]
        assert payload[0]["goal"] == "Review this week and list priorities."
        assert payload[0]["goal_status"] == "active"

        row = engine.get("legacy-goal")
        assert row is not None
        assert row["action"] == f"{GOAL_ACTION_PREFIX}legacy-goal", (
            "engine storage keeps the internal spelling; the HTTP view restores 'goal'"
        )
        assert payload[0]["action"] == "goal"
        assert engine.history("legacy-goal")["total"] == 0, "import must not execute the goal"

        # A second list read does not duplicate or re-import the row.
        again = client.get("/api/goals")
        assert [item["id"] for item in again.json()["goals"]] == ["legacy-goal"]
        assert engine.list().count(engine.get("legacy-goal")) == 1
    finally:
        client.close()
