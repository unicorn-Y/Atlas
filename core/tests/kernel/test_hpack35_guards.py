import asyncio
import threading
import time
import pytest

from atlas.engine.kernel import awake_clock, estop, stream_guards


@pytest.mark.unit
def test_reasoning_timeout_floors_and_explicit_override():
    assert awake_clock.reasoning_stale_timeout_floor("gpt-6") == 600
    assert awake_clock.reasoning_stale_timeout_floor("organization/olmo-1") is None
    assert awake_clock.reasoning_stale_timeout_floor("o3-mini") == 300
    assert awake_clock.reasoning_stale_timeout_floor("qwen3-32b") == 180
    assert awake_clock.reasoning_stale_timeout_floor("qwen-2.5") == 300
    assert awake_clock.reasoning_stale_timeout_floor("gpt-5.6-codex") == 600
    assert awake_clock.effective_stale_timeout("claude-opus-5", 30) == 240
    assert awake_clock.effective_stale_timeout("claude-opus-5", 30, explicit=True) == 30


@pytest.mark.unit
def test_stream_guards():
    guard = stream_guards.RepetitionGuard(3)
    assert not guard.observe("same") and not guard.observe("same") and guard.observe("same")
    assert stream_guards.empty_response_needs_recovery(" ")
    scrub = stream_guards.ThinkScrubber()
    assert scrub.feed("answer <thi") == "answer "
    assert scrub.feed("nk>secret</think> visible") == " visible"


@pytest.mark.unit
def test_estop_rest_router_blocks_and_resumes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from atlas.api.estop_router import router

    monkeypatch.setenv("ATLAS_ESTOP_FILE", str(tmp_path / "ESTOP"))
    estop.disengage()
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/api/estop").json()["engaged"] is False
    denied = client.post(
        "/api/estop",
        json={"reason": "hostile"},
        headers={"origin": "https://attacker.invalid", "sec-fetch-site": "cross-site"},
    )
    assert denied.status_code == 403 and not estop.is_engaged()
    response = client.post("/api/estop", json={"reason": "operator"})
    assert response.status_code == 200 and estop.is_engaged()
    assert client.get("/api/estop").json()["reason"] == "operator"
    assert client.delete("/api/estop").json()["engaged"] is False
    assert not estop.is_engaged()


@pytest.mark.unit
async def test_cancelled_tool_wait_releases_writer():
    writer = stream_guards.SingleWriter()
    owner = object()
    assert writer.acquire(owner) and not writer.acquire(object())
    started = asyncio.Event()

    async def blocking():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(blocking())
    await started.wait()
    cancel = asyncio.Event()
    cancel.set()
    assert not await stream_guards.wait_task_or_cancel(task, cancel)
    await asyncio.gather(task, return_exceptions=True)
    assert writer.release(owner) and writer.acquire(object())


@pytest.mark.unit
def test_rest_estop_cancels_guarded_work_cross_thread_and_releases_writer(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from atlas.api.estop_router import router

    monkeypatch.setenv("ATLAS_ESTOP_FILE", str(tmp_path / "ESTOP"))
    estop.disengage()
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    writer = stream_guards.SingleWriter()
    owner = object()
    started = threading.Event()
    stopped = threading.Event()

    async def run():
        assert writer.acquire(owner)

        async def blocked():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                writer.release(owner)
                stopped.set()

        try:
            await estop.run_guarded(blocked())
        except asyncio.CancelledError:
            pass

    thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
    thread.start()
    assert started.wait(3)
    engaged_at = time.monotonic()
    response = client.post("/api/estop", json={"reason": "test"})
    assert response.status_code == 200
    assert stopped.wait(max(0.0, 1.0 - (time.monotonic() - engaged_at)))
    assert time.monotonic() - engaged_at < 1.0
    thread.join(3)
    assert not thread.is_alive() and writer.acquire(object())
    assert client.get("/api/estop").json()["engaged"] is True
    assert client.delete("/api/estop").json()["engaged"] is False


@pytest.mark.unit
def test_wait_first_awake_does_not_cancel_borrowed_pending_task():
    async def case():
        pending = asyncio.create_task(asyncio.Event().wait())
        done, left = await awake_clock.wait_first_awake(awaitables=[pending], timeout=0)
        assert not done and pending in left and not pending.cancelled()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(case())


@pytest.mark.unit
def test_awake_clock_sleep_wave_and_lifetime_cancel(monkeypatch):
    async def case():
        values = iter([10.0, 10.0, 10.0, 12.0])
        monkeypatch.setattr(awake_clock, "awake_seconds", lambda: next(values, 12.0))
        pending = asyncio.create_task(asyncio.Event().wait())
        done, left = await awake_clock.wait_first_awake(awaitables=[pending], timeout=1)
        assert not done and pending in left and not pending.cancelled()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        monkeypatch.undo()
        lifetime = stream_guards.StreamLifetime(0.01)
        with pytest.raises(TimeoutError):
            await lifetime.wait(asyncio.Event().wait())

    asyncio.run(case())


@pytest.mark.unit
def test_repeated_pattern_and_empty_attempt_gate():
    guard = stream_guards.RepetitionGuard()
    assert not guard.observe("A distinctive pattern repeated exactly")
    assert guard.observe("A distinctive pattern repeated exactly")
    assert stream_guards.empty_output_attempts_gate("", 1, 2)
    assert not stream_guards.empty_output_attempts_gate("", 2, 2)
