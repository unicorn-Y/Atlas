"""PACK-47: one scheduling authority, durable job rings, signed webhooks.

Covers the executable contracts added/retired in this pack:

* ``automation.scheduling_lifecycle`` — idempotent start/stop, one
  ``drive_schedule_engine`` driver, legacy scheduler retirement, job-engine
  ownership.
* ``jobs.engine`` — byte-capped rings with dropped accounting, canonical
  ``stop()`` alias, Windows ACL policy still enforced on the job path, and
  real-child orphan recovery on restart.
* ``automation.engine`` — script payloads never use
  ``asyncio.create_subprocess_shell``; string scripts use the platform shell as
  one argv element, argv lists run directly, timeout kills the tree.
* ``automation.triggers`` — webhook deliveries fan out to filtered, enabled
  ``trigger.kind="webhook"`` automations.
* ``atlas.webhooks`` + ``atlas.api.webhook_router`` — GitHub HMAC verification
  over raw bytes, persistent delivery-id dedup, exact HTTP statuses, and the
  narrow ``WebhookIngressMiddleware`` bypass for non-loopback deliveries.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import schedule_compat
from atlas.api import webhook_router as webhook_router_module
from atlas.api.webhook_router import (
    GITHUB_WEBHOOK_PATH,
    WebhookIngressMiddleware,
    router as webhook_router,
)
from atlas.automation.engine import AutomationEngine
from atlas.automation.scheduling_lifecycle import (
    SchedulingServicesHandle,
    retire_legacy_scheduler,
    start_scheduling_services,
    stop_scheduling_services,
)
from atlas.automation.store import AutomationStore, normalize_record
from atlas.automation.triggers import EventTriggerManager
from atlas.jobs.engine import BoundedOutput, JobEngine, JobEngineError, JobLedger, JobState
from atlas.jobs.orphan import command_fingerprint, process_start_time
from atlas.jobs.tools import build_job_engine_tool_handlers
from atlas.webhooks import (
    DeliveryStore,
    GitHubWebhookProvider,
    WebhookHttpError,
    WebhookProviderRegistry,
    verify_github_signature,
)
from atlas.webhooks.github import (
    GITHUB_DELIVERY_HEADER,
    GITHUB_EVENT_HEADER,
    GITHUB_SECRET_ENV,
    GITHUB_SIGNATURE_HEADER,
)

pytestmark = pytest.mark.unit

SECRET = "pack47-test-secret"
OTHER_SECRET = "ATLAS_WEBHOOK_GITHUB_SECRET"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


class FakeScheduleEngine:
    def __init__(self) -> None:
        self.ticks = 0

    async def tick(self) -> dict[str, Any]:
        self.ticks += 1
        return {"due": 0}


class FakeJobEngine:
    def __init__(self) -> None:
        self.started = False
        self.start_calls = 0
        self.stop_calls = 0
        self.stopped = False

    async def start(self) -> "FakeJobEngine":
        self.start_calls += 1
        self.started = True
        return self

    async def stop(self) -> None:
        self.stop_calls += 1
        self.started = False
        self.stopped = True


class FakeLegacyScheduler:
    """Duck-typed AtlasScheduler: stop/list_tasks/_started/_lease_token."""

    def __init__(self, *, started: bool = True) -> None:
        self._started = started
        self._lease_token = "token"
        self.stop_calls = 0

    def list_tasks(self) -> list[Any]:
        return []

    async def stop(self) -> None:
        self.stop_calls += 1
        self._started = False


class FakeStore:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = records

    def list(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self._records]


class FakeAutomationEngine:
    started = True

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.store = FakeStore(records)
        self.calls: list[dict[str, Any]] = []

    async def trigger_event(
        self, automation_id: str, *, source: str = "event",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append({
            "automation_id": automation_id,
            "source": source,
            "payload": dict(payload or {}),
        })
        return {"fired": True, "workflow_id": f"wf-{automation_id}"}


def _automation(automation_id: str, **fields: Any) -> dict[str, Any]:
    return normalize_record({"id": automation_id, "name": automation_id, **fields})


# ---------------------------------------------------------------------------
# 1. scheduling lifecycle: one driver, legacy retired
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduling_lifecycle_starts_one_driver_and_retires_legacy(
    tmp_path, monkeypatch,
) -> None:
    engine = FakeScheduleEngine()
    jobs = FakeJobEngine()
    legacy = FakeLegacyScheduler(started=True)
    services = SimpleNamespace(
        schedule_engine=engine, job_engine=jobs, scheduler=legacy,
    )
    import atlas.server as server_module

    monkeypatch.setattr(server_module, "scheduler", legacy, raising=False)

    handle = await start_scheduling_services(services, poll_interval_seconds=0.01)
    try:
        assert isinstance(handle, SchedulingServicesHandle)
        assert services.scheduling_services_handle is handle
        assert handle.driver_task is not None
        assert jobs.start_calls == 1 and jobs.started
        assert legacy.stop_calls == 1
        assert services.scheduler is None
        assert server_module.scheduler is None
        assert handle.retired_legacy == [{
            "source": "services.scheduler", "started": True, "stopped": True, "error": "",
        }]

        again = await start_scheduling_services(services, poll_interval_seconds=0.01)
        assert again is handle
        assert len([
            task for task in asyncio.all_tasks()
            if task.get_name() == "atlas-schedule-driver"
        ]) == 1

        await asyncio.sleep(0.08)
        assert engine.ticks >= 2, "the real drive_schedule_engine loop must poll"
        status = handle.status()
        assert status["started"] is True and status["active"] is True
        assert status["schedule_engine"] == "FakeScheduleEngine"
        assert status["job_engine_owned"] is True
    finally:
        final = await stop_scheduling_services(handle)
    assert final["active"] is False
    assert jobs.stop_calls == 1 and jobs.stopped
    assert services.scheduling_services_handle is None
    # Idempotent stop: no second job shutdown.
    await stop_scheduling_services(handle)
    assert jobs.stop_calls == 1


@pytest.mark.asyncio
async def test_scheduling_lifecycle_does_not_stop_an_already_stopped_legacy(
    monkeypatch,
) -> None:
    legacy = FakeLegacyScheduler(started=False)
    services = SimpleNamespace(scheduler=legacy)
    retired = await retire_legacy_scheduler(services)
    assert retired == [{
        "source": "services.scheduler", "started": False, "stopped": False, "error": "",
    }]
    assert legacy.stop_calls == 0
    assert services.scheduler is None


@pytest.mark.asyncio
async def test_scheduling_lifecycle_stop_without_a_schedule_engine() -> None:
    jobs = FakeJobEngine()
    services = SimpleNamespace(job_engine=jobs)
    handle = await start_scheduling_services(services)
    assert handle.driver_task is None
    assert jobs.started
    final = await stop_scheduling_services(handle)
    assert final["active"] is False
    assert jobs.stop_calls == 1


@pytest.mark.unit
def test_schedule_compat_never_resolves_the_process_global_scheduler(monkeypatch) -> None:
    """PACK-47 removed ``atlas.server.scheduler`` as a production write seam."""
    import atlas.server as server_module

    monkeypatch.setattr(server_module, "scheduler", FakeLegacyScheduler(), raising=False)
    services = SimpleNamespace(schedule_engine=None, scheduler=None)
    assert schedule_compat.list_tasks(services) == []
    status = schedule_compat.schedule_status(services)
    assert status["source"] == "unavailable" and status["scheduler_running"] is False


@pytest.mark.asyncio
async def test_schedule_compat_uses_engine_goal_rows_when_dispatch_is_wired(
    monkeypatch,
) -> None:
    class GoalEngine:
        has_goal_dispatch = True

        def __init__(self) -> None:
            self.created: list[dict[str, Any]] = []

        async def run_goal_cycle(self, task_id: str, *, trigger: str = "timed") -> None:
            return None

        def create(self, **kwargs: Any) -> dict[str, Any]:
            self.created.append(kwargs)
            return {"id": kwargs["id"], "action": kwargs["action"], "status": "active"}

    engine = GoalEngine()
    services = SimpleNamespace(schedule_engine=engine, scheduler=None)

    async def fake_record(task_id: str, goal: str, _engine: Any) -> None:
        return None

    monkeypatch.setattr(schedule_compat, "_record_goal_objective", fake_record)
    created = await schedule_compat.create_task(services, {
        "id": "goal-engine", "message": "work", "goal": "ship it",
        "trigger_type": "interval", "trigger_args": {"minutes": 5},
    })
    assert created["action"] == "goal"
    assert engine.created[0]["action"] == "agent:__atlas_goal__:goal-engine"


# ---------------------------------------------------------------------------
# 2. jobs: byte ring, stop alias, ACL evidence, restart recovery
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bounded_output_keeps_the_tail_and_accounts_for_dropped_bytes() -> None:
    ring = BoundedOutput(1024)
    ring.append(b"a" * 500)
    ring.append(b"b" * 800)
    assert ring.total_bytes == 1300
    assert ring.dropped_bytes == 276
    assert ring.retained_bytes == 1024
    assert ring.text == "a" * 224 + "b" * 800
    ring.append("")
    assert ring.total_bytes == 1300


@pytest.mark.asyncio
async def test_job_engine_ring_truncates_a_real_child(tmp_path) -> None:
    engine = JobEngine(tmp_path / "jobs", output_limit_bytes=1024)
    await engine.start()
    try:
        view = await engine.submit(
            "stream",
            command=[
                sys.executable, "-I", "-c",
                "import sys; sys.stdout.write('o'*5000); sys.stderr.write('e'*3000)",
            ],
        )
        done = await engine.wait(view.id, timeout=60)
        assert done.state is JobState.SUCCEEDED, done.error
        output = engine.output(view.id)
        assert output.stdout_bytes == 5000
        assert output.stderr_bytes == 3000
        assert output.stdout_dropped_bytes > 0
        assert output.stderr_dropped_bytes > 0
        assert len(output.stdout.encode("utf-8")) <= 1024
        assert len(output.stderr.encode("utf-8")) <= 1024
        assert output.stdout == "o" * 1024
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_job_engine_stop_is_the_canonical_idempotent_lifecycle(tmp_path) -> None:
    engine = JobEngine(tmp_path / "jobs")
    await engine.start()
    assert engine.started
    await engine.stop()
    await engine.shutdown()  # backward-compatible alias must not raise
    assert engine.started is False
    with pytest.raises(JobEngineError):
        await engine.submit("late", command=[sys.executable, "-I", "-c", "print(1)"])


def _write_running_ledger(root: Path, record: dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "saved_at": time.time(), "jobs": [{
        "id": "job-restart",
        "kind": "sleep",
        "label": "sleep",
        "state": "running",
        "submitted_at": time.time(),
        "started_at": time.time(),
        "finished_at": None,
        "exit_code": None,
        "cancel_requested": False,
        "max_runtime": None,
        "stdout": "",
        "stderr": "",
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "stdout_dropped_bytes": 0,
        "stderr_dropped_bytes": 0,
        "version": 1,
        **record,
    }]}
    (root / "jobs.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.asyncio
async def test_restart_recovery_kills_a_verified_leftover_child(tmp_path) -> None:
    script = "import time; time.sleep(60)"
    argv = (sys.executable, "-I", "-c", script)
    process = await asyncio.create_subprocess_exec(*argv)
    try:
        start_time = await asyncio.to_thread(process_start_time, process.pid)
        assert start_time is not None, "psutil must report the child creation time"
        root = tmp_path / "jobs"
        _write_running_ledger(root, {
            "pid": process.pid,
            "pid_start_time": start_time,
            "command_fingerprint": command_fingerprint(argv),
        })

        engine = JobEngine(root)
        await engine.start()
        try:
            recovered = engine.require("job-restart")
            assert recovered.state is JobState.INTERRUPTED
            assert "interrupted" in (recovered.error or "")
            await asyncio.wait_for(process.wait(), timeout=20)
            assert process.returncode is not None, "no child may survive recovery"
            record = next(
                item for item in JobLedger(root).load() if item.get("id") == "job-restart"
            )
            assert record["orphan_recovery"]["decision"] == "killed"
        finally:
            await engine.stop()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.unit
def test_job_tool_forwards_the_resolved_sandbox_policy(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    class View:
        def to_dict(self) -> dict[str, Any]:
            return {"id": "job-1"}

    class Engine:
        started = True

        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        async def submit(self, _kind: str, **kwargs: Any) -> View:
            self.kwargs = kwargs
            return View()

    engine = Engine()
    handlers = build_job_engine_tool_handlers(engine)
    envelope = asyncio.run(
        handlers["job_engine_start"](
            {
                "command": [sys.executable, "-I", "-c", "print(1)"],
                "_atlas_workspace": str(workspace),
                "_atlas_sandbox_mode": "workspace-write",
            },
        )
    )
    assert envelope["is_error"] is False
    policy = engine.kwargs["sandbox_policy"]
    assert policy is not None
    assert policy.mode == "workspace-write"
    assert Path(policy.workspace_root).resolve() == workspace.resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="write-restricted tokens are Windows-only")
@pytest.mark.asyncio
async def test_job_engine_enforces_the_windows_acl_boundary(tmp_path, monkeypatch) -> None:
    from atlas.safety.sandbox_policy import resolve_execution_policy
    from atlas.safety.sandbox_provider import acl_backend_available

    if not acl_backend_available():
        pytest.skip("host cannot build a write-restricted token")
    import atlas.safety.windows_acl_sandbox as sacl

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    private_temp = tmp_path / "private-temp"
    for directory in (workspace, outside, private_temp):
        directory.mkdir()
    sacl.ensure_caller_write_owner(str(workspace))
    monkeypatch.setenv("TMP", str(private_temp))
    monkeypatch.setenv("TEMP", str(private_temp))
    monkeypatch.setattr(tempfile, "tempdir", str(private_temp), raising=False)

    policy = resolve_execution_policy("workspace-write", str(workspace))
    engine = JobEngine(tmp_path / "jobs", output_limit_bytes=64 * 1024)
    await engine.start()
    try:
        granted = workspace / "granted.txt"
        allowed = await engine.submit(
            "acl",
            command=[
                sys.executable, "-I", "-c",
                f"import pathlib; pathlib.Path({str(granted)!r}).write_text('ok')",
            ],
            sandbox_policy=policy,
        )
        done = await engine.wait(allowed.id, timeout=120)
        assert done.state is JobState.SUCCEEDED, done.error
        assert granted.read_text(encoding="utf-8") == "ok"

        denied = outside / "denied.txt"
        blocked = await engine.submit(
            "acl",
            command=[
                sys.executable, "-I", "-c",
                f"import pathlib; pathlib.Path({str(denied)!r}).write_text('no')",
            ],
            sandbox_policy=policy,
        )
        blocked_done = await engine.wait(blocked.id, timeout=120)
        assert blocked_done.state is JobState.FAILED, (
            "the Windows ACL boundary must still refuse a write outside the workspace"
        )
        assert not denied.exists()
    finally:
        await engine.stop()


# ---------------------------------------------------------------------------
# 3. automation scripts: no create_subprocess_shell
# ---------------------------------------------------------------------------


def test_automation_engine_has_no_shell_subprocess_call() -> None:
    source = (
        Path(__file__).resolve().parents[1] / "atlas" / "automation" / "engine.py"
    ).read_text(encoding="utf-8")
    assert "await asyncio.create_subprocess_shell" not in source
    assert "create_subprocess_shell(" not in source
    assert "await asyncio.create_subprocess_exec" in source


@pytest.mark.asyncio
async def test_script_string_runs_without_the_asyncio_shell_api(
    tmp_path, monkeypatch,
) -> None:
    async def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("create_subprocess_shell must not be used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"))
    result = await engine._run_script({
        "kind": "script", "script": "echo atlas-pack47-ok", "timeout_seconds": 30,
    })
    assert result["exit_code"] == 0
    assert "atlas-pack47-ok" in result["stdout"]


@pytest.mark.asyncio
async def test_script_argv_list_uses_the_webhook_payload_as_environment(
    tmp_path, monkeypatch,
) -> None:
    async def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("create_subprocess_shell must not be used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"))
    payload = {"build": 81, "delivery": "d-1"}
    result = await engine._run_script(
        {
            "kind": "script",
            "script": [
                sys.executable, "-I", "-c",
                "import os; print(os.environ['ATLAS_WEBHOOK_PAYLOAD'])",
            ],
            "timeout_seconds": 30,
        },
        trigger_payload=payload,
    )
    assert json.loads(result["stdout"]) == payload


@pytest.mark.asyncio
async def test_empty_script_argv_falls_back_to_the_script_field(
    tmp_path, monkeypatch,
) -> None:
    """Store normalization fills ``script_argv=[]``; that must not shadow ``script``."""
    async def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("create_subprocess_shell must not be used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"))
    result = await engine._run_script({
        "kind": "script", "script": "echo fallback-ok", "script_argv": [],
        "timeout_seconds": 30,
    })
    assert result["exit_code"] == 0
    assert "fallback-ok" in result["stdout"]


@pytest.mark.asyncio
async def test_script_failure_and_timeout_keep_stable_outcomes(tmp_path) -> None:
    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"))
    with pytest.raises(RuntimeError, match="script exit 7"):
        await engine._run_script({
            "kind": "script",
            "script": [sys.executable, "-I", "-c", "raise SystemExit(7)"],
            "timeout_seconds": 30,
        })
    started = time.monotonic()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await engine._run_script({
            "kind": "script",
            "script": [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            "timeout_seconds": 0.3,
        })
    assert time.monotonic() - started < 15, "the timed-out process tree must be killed"


@pytest.mark.unit
def test_webhook_trigger_metadata_survives_store_normalization(tmp_path) -> None:
    store = AutomationStore(tmp_path / "automations.toml")
    record = normalize_record({
        "id": "filtered",
        "name": "filtered",
        "trigger": {
            "kind": "webhook", "webhook_provider": "github", "webhook_event": "push",
        },
        "payload": {"kind": "script", "script_argv": [sys.executable, "-I", "-c", "print(1)"]},
    })
    store.put(record)
    loaded = store.get("filtered")
    assert loaded["trigger"]["webhook_provider"] == "github"
    assert loaded["trigger"]["webhook_event"] == "push"
    assert loaded["payload"]["script_argv"] == [sys.executable, "-I", "-c", "print(1)"]


# ---------------------------------------------------------------------------
# 4. automation triggers: webhook fan-out with filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_trigger_webhook_events_fans_out_only_matching_enabled_rows() -> None:
    records = [
        _automation("any", trigger={"kind": "webhook"}),
        _automation("push", trigger={"kind": "webhook", "webhook_provider": "github",
                                     "webhook_event": "push"}),
        _automation("other-event", trigger={"kind": "webhook", "webhook_event": "release"}),
        _automation("other-provider", trigger={"kind": "webhook",
                                               "webhook_provider": "gitlab"}),
        _automation("disabled", trigger={"kind": "webhook"}, enabled=False),
        _automation("file", trigger={"kind": "event", "event_path": "/tmp"}),
    ]
    engine = FakeAutomationEngine(records)
    manager = EventTriggerManager(engine)
    payload = {
        "provider": "github", "event": "push", "delivery_id": "d-1",
        "received_at": 1.0, "payload": {"ref": "refs/heads/main"},
    }
    result = await manager.trigger_webhook_events(payload, provider="github", event="push")
    assert [row["automation_id"] for row in result["fired"]] == ["any", "push"]
    assert result["matched"] == 2
    assert {call["automation_id"] for call in engine.calls} == {"any", "push"}
    assert all(call["source"] == "webhook" for call in engine.calls)
    assert all(call["payload"] == payload for call in engine.calls)


# ---------------------------------------------------------------------------
# 5. webhook provider + store
# ---------------------------------------------------------------------------


def _headers(body: bytes, *, secret: str = SECRET, content_type: str = "application/json",
             delivery: str = "d-1", event: str = "push") -> dict[str, str]:
    signature = "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256,
    ).hexdigest()
    return {
        "content-type": content_type,
        GITHUB_SIGNATURE_HEADER: signature,
        GITHUB_DELIVERY_HEADER: delivery,
        GITHUB_EVENT_HEADER: event,
    }


def _provider(monkeypatch, *, secret: str = SECRET, max_bytes: int = 1024) -> GitHubWebhookProvider:
    monkeypatch.setenv(GITHUB_SECRET_ENV, secret)
    monkeypatch.delenv(OTHER_SECRET, raising=False)
    return GitHubWebhookProvider(max_body_bytes=max_bytes)


@pytest.mark.unit
def test_github_provider_verifies_raw_body_hmac(monkeypatch) -> None:
    provider = _provider(monkeypatch)
    body = json.dumps({"action": "opened"}, separators=(",", ":")).encode()
    delivery = provider.verify(_headers(body), body, received_at=123.0)
    assert delivery.provider == "github"
    assert delivery.delivery_id == "d-1"
    assert delivery.event == "push"
    assert delivery.payload == {"action": "opened"}
    assert delivery.received_at == 123.0
    assert delivery.to_trigger_payload()["payload"] == {"action": "opened"}
    assert verify_github_signature(SECRET, body, _headers(body)[GITHUB_SIGNATURE_HEADER])
    assert not verify_github_signature(OTHER_SECRET, body, _headers(body)[GITHUB_SIGNATURE_HEADER])


@pytest.mark.unit
def test_github_provider_status_contract(monkeypatch) -> None:
    provider = _provider(monkeypatch, max_bytes=64)
    body = b'{"ok": true}'
    assert provider.verify(_headers(body), body).event == "push"

    with pytest.raises(WebhookHttpError) as missing:
        provider.verify(_headers(body, delivery=""), body)
    assert missing.value.status_code == 400

    with pytest.raises(WebhookHttpError) as content_type:
        provider.verify(_headers(body, content_type="text/plain"), body)
    assert content_type.value.status_code == 415

    with pytest.raises(WebhookHttpError) as oversized:
        provider.verify(_headers(b"x" * 65), b"x" * 65)
    assert oversized.value.status_code == 413

    with pytest.raises(WebhookHttpError) as signature:
        bad = {**_headers(body), GITHUB_SIGNATURE_HEADER: "sha256=" + "0" * 64}
        provider.verify(bad, body)
    assert signature.value.status_code == 401

    with pytest.raises(WebhookHttpError) as bad_json:
        raw = b"{"
        provider.verify(_headers(raw), raw)
    assert bad_json.value.status_code == 400

    monkeypatch.delenv(GITHUB_SECRET_ENV, raising=False)
    monkeypatch.delenv(OTHER_SECRET, raising=False)
    with pytest.raises(WebhookHttpError) as no_secret:
        provider.verify(_headers(body), body)
    assert no_secret.value.status_code == 503


@pytest.mark.unit
def test_delivery_store_dedup_is_persistent_and_bounded(tmp_path) -> None:
    path = tmp_path / "deliveries.sqlite3"
    store = DeliveryStore(path, max_records=3, ttl_seconds=60, clock=lambda: 1000.0)
    assert store.claim("github", "d-1") is True
    assert store.claim("github", "d-1") is False
    assert store.seen("github", "d-1")
    reopened = DeliveryStore(path, max_records=3, ttl_seconds=60, clock=lambda: 1000.0)
    assert reopened.claim("github", "d-1") is False, "dedup must survive a restart"
    for index in range(2, 6):
        assert reopened.claim("github", f"d-{index}", received_at=1000.0 + index)
    assert reopened.count() <= 3, "the delivery store must stay bounded"
    expired = DeliveryStore(tmp_path / "expiry.sqlite3", ttl_seconds=10, clock=lambda: 2000.0)
    assert expired.claim("github", "old", received_at=1000.0)
    assert expired.claim("github", "old", received_at=2000.0) is True


@pytest.mark.unit
def test_provider_registry_resolution() -> None:
    registry = WebhookProviderRegistry([GitHubWebhookProvider(secret=SECRET)])
    assert registry.names() == ["github"]
    assert registry.resolve("github").name == "github"
    with pytest.raises(KeyError):
        registry.resolve("missing")


# ---------------------------------------------------------------------------
# 6. webhook router: statuses, dedup, automation integration
# ---------------------------------------------------------------------------


def _router_client(tmp_path, monkeypatch, *, max_bytes: int = 1024,
                   secret: bool = True) -> tuple[TestClient, list[Any]]:
    if secret:
        monkeypatch.setenv(GITHUB_SECRET_ENV, SECRET)
        monkeypatch.delenv(OTHER_SECRET, raising=False)
    else:
        monkeypatch.delenv(GITHUB_SECRET_ENV, raising=False)
        monkeypatch.delenv(OTHER_SECRET, raising=False)
    provider = GitHubWebhookProvider(max_body_bytes=max_bytes)
    store = DeliveryStore(tmp_path / "deliveries.sqlite3", max_records=50, ttl_seconds=3600)
    delivered: list[Any] = []

    async def dispatcher(delivery: Any) -> dict[str, Any]:
        delivered.append(delivery)
        return {"matched": 1, "fired": [{"automation_id": "ci"}], "errors": []}

    monkeypatch.setattr(webhook_router_module, "get_github_webhook_provider", lambda: provider)
    monkeypatch.setattr(webhook_router_module, "get_webhook_delivery_store", lambda: store)
    monkeypatch.setattr(webhook_router_module, "get_webhook_dispatcher", lambda: dispatcher)
    app = FastAPI()
    app.include_router(webhook_router)
    return TestClient(app), delivered


@pytest.mark.unit
def test_github_webhook_route_statuses_and_replay(tmp_path, monkeypatch) -> None:
    client, delivered = _router_client(tmp_path, monkeypatch)
    body = json.dumps({"action": "opened"}, separators=(",", ":")).encode()
    headers = _headers(body)

    accepted = client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["status"] == "accepted"
    assert accepted.json()["triggered"] == ["ci"]
    assert len(delivered) == 1

    replay = client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers)
    assert replay.status_code == 202
    assert replay.json()["status"] == "duplicate"
    assert len(delivered) == 1, "the same delivery id must not fire twice"

    bad_signature = client.post(
        GITHUB_WEBHOOK_PATH, content=body,
        headers={**headers, GITHUB_SIGNATURE_HEADER: "sha256=" + "0" * 64},
    )
    assert bad_signature.status_code == 401
    assert len(delivered) == 1

    missing_header = {key: value for key, value in headers.items()
                      if key != GITHUB_DELIVERY_HEADER}
    assert client.post(GITHUB_WEBHOOK_PATH, content=body,
                       headers=missing_header).status_code == 400

    bad_json = b"{"
    assert client.post(GITHUB_WEBHOOK_PATH, content=bad_json,
                       headers=_headers(bad_json)).status_code == 400

    assert client.post(
        GITHUB_WEBHOOK_PATH, content=body,
        headers=_headers(body, content_type="text/plain"),
    ).status_code == 415

    assert client.post(
        GITHUB_WEBHOOK_PATH, content=b"x" * 1025,
        headers={**_headers(b"x" * 1025), "content-length": "1025"},
    ).status_code == 413

    assert client.get(GITHUB_WEBHOOK_PATH).status_code == 405
    assert len(delivered) == 1


@pytest.mark.unit
def test_github_webhook_route_503_when_secret_or_runtime_is_unavailable(
    tmp_path, monkeypatch,
) -> None:
    client, delivered = _router_client(tmp_path / "no-secret", monkeypatch, secret=False)
    body = b'{"ok": true}'
    headers = {key: value for key, value in _headers(body).items()}
    assert client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers).status_code == 503
    assert delivered == []

    client2, _ = _router_client(tmp_path / "runtime", monkeypatch)

    async def unavailable(_delivery: Any) -> Any:
        from atlas.webhooks import WebhookRuntimeUnavailable

        raise WebhookRuntimeUnavailable("engine is not running")

    monkeypatch.setattr(webhook_router_module, "get_webhook_dispatcher", lambda: unavailable)
    assert client2.post(GITHUB_WEBHOOK_PATH, content=body,
                        headers=_headers(body)).status_code == 503


@pytest.mark.unit
def test_failed_dispatch_releases_the_claim_for_a_provider_retry(
    tmp_path, monkeypatch,
) -> None:
    """503 means 'not accepted'; the same delivery must be retryable."""
    from atlas.webhooks import WebhookRuntimeUnavailable

    client, _ = _router_client(tmp_path, monkeypatch)
    state = {"fail": True}
    calls: list[str] = []

    async def dispatcher(delivery: Any) -> dict[str, Any]:
        calls.append(delivery.delivery_id)
        if state["fail"]:
            raise WebhookRuntimeUnavailable("engine is not running")
        return {"matched": 1, "fired": [{"automation_id": "ci"}], "errors": []}

    monkeypatch.setattr(webhook_router_module, "get_webhook_dispatcher", lambda: dispatcher)
    body = json.dumps({"action": "opened"}, separators=(",", ":")).encode()
    headers = _headers(body, delivery="retry-d-1")
    assert client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers).status_code == 503
    state["fail"] = False
    retried = client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers)
    assert retried.status_code == 202, retried.text
    assert retried.json()["status"] == "accepted"
    assert calls == ["retry-d-1", "retry-d-1"]


@pytest.mark.unit
def test_verified_delivery_really_triggers_a_webhook_automation(
    tmp_path, monkeypatch,
) -> None:
    """Router → EventTriggerManager → AutomationEngine.trigger_event."""
    client, _ = _router_client(tmp_path, monkeypatch)
    engine = FakeAutomationEngine([
        _automation("github-ci", trigger={
            "kind": "webhook", "webhook_provider": "github", "webhook_event": "push",
        }),
        _automation("no-match", trigger={"kind": "webhook", "webhook_event": "release"}),
    ])
    manager = EventTriggerManager(engine)

    async def dispatcher(delivery: Any) -> dict[str, Any]:
        return await manager.trigger_webhook_events(
            delivery.to_trigger_payload(), provider=delivery.provider, event=delivery.event,
        )

    monkeypatch.setattr(webhook_router_module, "get_webhook_dispatcher", lambda: dispatcher)
    body = json.dumps({"ref": "refs/heads/main"}, separators=(",", ":")).encode()
    response = client.post(GITHUB_WEBHOOK_PATH, content=body, headers=_headers(body, delivery="d-9"))
    assert response.status_code == 202, response.text
    assert response.json()["triggered"] == ["github-ci"]
    assert len(engine.calls) == 1
    assert engine.calls[0]["automation_id"] == "github-ci"
    assert engine.calls[0]["payload"]["payload"] == {"ref": "refs/heads/main"}
    assert engine.calls[0]["payload"]["delivery_id"] == "d-9"


@pytest.mark.unit
def test_webhook_ingress_middleware_bypasses_origin_guard_only_for_the_exact_path(
    tmp_path, monkeypatch,
) -> None:
    """Real Stacked app: OriginGuard inside WebhookIngressMiddleware.

    Same order as application.py: OriginGuard is added first, the ingress
    middleware last (outermost).  The middleware uses its own router-only
    sub-app, so the bypass never re-enters the main app's middleware stack
    (which would raise RecursionError).
    """
    from atlas.origin_guard import OriginGuard

    _client, _delivered = _router_client(tmp_path, monkeypatch)
    body = json.dumps({"action": "opened"}, separators=(",", ":")).encode()
    headers = _headers(body, delivery="stacked-d-1")
    remote = ("203.0.113.9", 12345)

    # Without the ingress middleware the same real delivery is refused by the
    # guard before the route (the production gap this shim closes).
    bare = FastAPI()
    bare.include_router(webhook_router)
    bare.add_middleware(OriginGuard)
    with TestClient(bare, client=remote) as blocked:
        assert blocked.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers).status_code == 403

    app = FastAPI()
    app.include_router(webhook_router)

    @app.get("/api/other")
    async def other() -> dict[str, str]:
        return {"ok": "yes"}

    app.add_middleware(OriginGuard)
    app.add_middleware(WebhookIngressMiddleware)

    with TestClient(app, client=remote) as client:
        accepted = client.post(GITHUB_WEBHOOK_PATH, content=body, headers=headers)
        assert accepted.status_code == 202, accepted.text
        invalid = client.post(
            GITHUB_WEBHOOK_PATH, content=body,
            headers={**headers, GITHUB_SIGNATURE_HEADER: "sha256=" + "0" * 64,
                     GITHUB_DELIVERY_HEADER: "stacked-d-2"},
        )
        assert invalid.status_code == 401, "the bypass must not skip HMAC validation"
        same_path_wrong_method = client.get(GITHUB_WEBHOOK_PATH)
        assert same_path_wrong_method.status_code == 403, (
            "only the exact POST path may bypass OriginGuard"
        )
        assert client.get("/api/other").status_code == 403
        assert client.post("/api/other").status_code == 403


@pytest.mark.unit
def test_webhook_ingress_middleware_rejects_self_referential_webhook_app() -> None:
    app = FastAPI()
    with pytest.raises(ValueError, match="would recurse"):
        WebhookIngressMiddleware(app, webhook_app=app)