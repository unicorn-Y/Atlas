"""W7-4 terminal PTY bridge: real sessions, resize, reconnects, zero orphans.

The tests deliberately spawn real children when the host provides a PTY or
pipes; the assertion that matters is the last one — after ``terminate()`` every
pid that existed inside the session (root, launcher, runtime interpreter,
grandchild) must be gone.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.terminal_pty_router import install_terminal_pty_lifecycle, router
from atlas.tools.terminal_pty import (
    TerminalPtyError,
    TerminalPtyManager,
    TerminalPtySessionNotFoundError,
    _OutputRing,
)

pytestmark = [pytest.mark.unit]

_ECHO_SCRIPT = (
    "import subprocess, sys\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
    "print('CHILD=%d' % child.pid, flush=True)\n"
    "print('READY', flush=True)\n"
    "for line in sys.stdin:\n"
    "    print('ECHO:' + line.strip(), flush=True)\n"
)


def _alive(pid: int) -> bool:
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a declared dependency here
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        process = psutil.Process(int(pid))
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _snapshot(pid: int | None) -> list[int]:
    pids = [int(pid)] if pid else []
    try:
        import psutil

        pids.extend(child.pid for child in psutil.Process(int(pid)).children(recursive=True))
    except Exception:  # noqa: BLE001, S110 - the root may already be gone
        pass
    return pids


async def _drain_until(manager: TerminalPtyManager, session_id: str, needle: str,
                       timeout: float = 10.0) -> tuple[str, int]:
    offset = 0
    seen = ""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = await manager.read(session_id, offset, 200)
        offset = chunk["next"]
        seen += chunk["data"]
        if needle in seen:
            return seen, offset
        await asyncio.sleep(0.02)
    raise AssertionError(f"terminal output never contained {needle!r}; saw {seen[-800:]!r}")


async def _echo_roundtrip(manager: TerminalPtyManager, session_id: str) -> int:
    seen, offset = await _drain_until(manager, session_id, "READY")
    marker = "ATLAS_W7_ECHO_" + uuid.uuid4().hex[:8]
    # CRLF works for both a PTY (Enter) and a pipe (line-buffered stdin).
    await manager.write(session_id, marker + "\r\n")
    echoed, _ = await _drain_until(manager, session_id, f"ECHO:{marker}")
    assert marker in echoed
    import re

    match = re.search(r"CHILD=(\d+)", seen)
    assert match, seen
    return int(match.group(1))


def test_output_ring_keeps_reconnect_offsets_and_reports_resets() -> None:
    ring = _OutputRing(limit=10)
    ring.append("abcdefghij")  # exactly at the limit
    ring.append("klmnop")  # forces a 6-character trim
    assert ring.earliest == 6
    assert ring.total == 16

    text, next_offset, reset = ring.read(0)
    assert reset is True, "a client whose offset was evicted must be told to reset"
    assert text == "ghijklmnop"
    assert next_offset == 16

    text, next_offset, reset = ring.read(12)
    assert reset is False
    assert text == "mnop"
    assert next_offset == 16

    # One oversized append must keep its tail, not vanish.
    ring.append("Z" * 40)
    text, next_offset, reset = ring.read(ring.earliest - 1)
    assert reset is True
    assert text == "Z" * 10
    assert next_offset == ring.total


async def test_pty_or_pipe_session_create_input_resize_terminate_zero_orphans(
    tmp_path,
) -> None:
    manager = TerminalPtyManager(output_limit=200_000)
    capability = manager.capability()
    session = await manager.create_session(
        cwd=str(tmp_path), argv=[sys.executable, "-u", "-c", _ECHO_SCRIPT],
    )
    try:
        assert session["state"] == "running"
        assert session["pid"]
        assert session["is_pty"] is (capability["mode"] == "pty")
        if session["is_pty"]:
            assert session["pty_backend"] in {"winpty", "posix-pty"}
            assert session["limitation"] is None
        else:
            assert session["mode"] == "pipe"
            assert session["limitation"] and "pipes" in session["limitation"]

        grandchild = await _echo_roundtrip(manager, session["id"])

        resized = await manager.resize(session["id"], 132, 43)
        assert resized["cols"] == 132 and resized["rows"] == 43
        assert resized["resize_applied"] is session["is_pty"]

        before = _snapshot(session["pid"])
        assert session["pid"] in before
        assert grandchild in before, f"grandchild {grandchild} missing from {before}"

        result = await manager.terminate(session["id"])
        assert result["closed"] is True
        assert result["orphaned"] == [], f"survivors: {result['orphaned']}"

        deadline = time.monotonic() + 5
        while any(_alive(pid) for pid in before) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not [pid for pid in before if _alive(pid)], (
            f"process tree survived termination: {[pid for pid in before if _alive(pid)]}"
        )
        assert manager.list_sessions() == []
        with pytest.raises(TerminalPtySessionNotFoundError):
            manager.get(session["id"])
    finally:
        await manager.close_all()


async def test_pipe_fallback_is_reported_and_still_cleans_the_tree(tmp_path) -> None:
    manager = TerminalPtyManager(output_limit=50_000)
    session = await manager.create_session(
        cwd=str(tmp_path), argv=[sys.executable, "-u", "-c", _ECHO_SCRIPT],
        force_pipe=True,
    )
    try:
        assert session["mode"] == "pipe"
        assert session["pty_backend"] == "pipe"
        assert session["is_pty"] is False
        assert session["limitation"], "pipe mode must self-report as a limitation"

        grandchild = await _echo_roundtrip(manager, session["id"])
        before = _snapshot(session["pid"])
        result = await manager.terminate(session["id"])
        assert result["orphaned"] == []
        assert grandchild in before

        deadline = time.monotonic() + 5
        while any(_alive(pid) for pid in before) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not [pid for pid in before if _alive(pid)]
    finally:
        await manager.close_all()


async def test_write_after_exit_is_rejected(tmp_path) -> None:
    manager = TerminalPtyManager()
    session = await manager.create_session(
        cwd=str(tmp_path),
        argv=[sys.executable, "-u", "-c", "print('BYE', flush=True)"],
        force_pipe=True,
    )
    try:
        await _drain_until(manager, session["id"], "BYE")
        deadline = time.monotonic() + 5
        while manager.summary(session["id"])["state"] == "running" and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        with pytest.raises(Exception) as error:
            await manager.write(session["id"], "still there?")
        assert "exited" in str(error.value) or "input" in str(error.value)
        assert (await manager.terminate(session["id"]))["orphaned"] == []
    finally:
        await manager.close_all()


class _FakeJobView:
    def __init__(self, job_id: str, state: str = "running") -> None:
        self._data = {
            "id": job_id, "kind": "shell", "label": f"job {job_id}", "state": state,
            "submitted_at": 1.0, "started_at": 1.0, "finished_at": None,
            "exit_code": None, "pid": 4242, "error": None, "cancel_requested": False,
            "max_runtime": None, "stdout_bytes": 5, "stderr_bytes": 0,
            "stdout_dropped_bytes": 0, "stderr_dropped_bytes": 0,
        }

    def to_dict(self) -> dict:
        return dict(self._data)


class _FakeJobOutput:
    def to_dict(self) -> dict:
        return {
            "id": "job-1", "state": "running", "stdout": "\x1b[32mhello\x1b[0m\n",
            "stderr": "", "stdout_bytes": 14, "stderr_bytes": 0,
            "stdout_dropped_bytes": 0, "stderr_dropped_bytes": 0,
            "exit_code": None, "error": None,
        }


class _FakeJobEngine:
    def __init__(self) -> None:
        self.cancel_calls: list[str] = []

    def list(self):
        return [_FakeJobView("job-1")]

    def output(self, job_id: str):
        assert job_id == "job-1"
        return _FakeJobOutput()

    async def cancel(self, job_id: str) -> bool:
        self.cancel_calls.append(job_id)
        return True

    def get(self, job_id: str):
        return _FakeJobView(job_id, state="cancelled")


def _router_client() -> tuple[TestClient, AppServices]:
    app = FastAPI()
    install_terminal_pty_lifecycle(app)
    services = AppServices(job_engine=_FakeJobEngine())
    app.state.services = services
    app.include_router(router)
    return TestClient(app), services


def test_router_session_roundtrip_and_jobs_attach(tmp_path) -> None:
    client, services = _router_client()
    with client:
        capability = client.get("/api/terminal-pty/capability").json()
        assert capability["capability"]["mode"] in {"pty", "pipe"}

        created = client.post("/api/terminal-pty/sessions", json={
            "cwd": str(tmp_path), "shell": "cmd", "cols": 90, "rows": 30,
        })
        assert created.status_code == 200, created.text
        session = created.json()
        session_id = session["id"]
        assert client.get("/api/terminal-pty/sessions").json()["sessions"][0]["id"] == session_id

        marker = "ATLAS_W7_ROUTER_" + uuid.uuid4().hex[:8]
        written = client.post(
            f"/api/terminal-pty/sessions/{session_id}/input",
            json={"data": f"echo {marker}\r\n"},
        )
        assert written.status_code == 200, written.text

        seen = ""
        offset = 0
        deadline = time.monotonic() + 15
        while marker not in seen and time.monotonic() < deadline:
            chunk = client.get(
                f"/api/terminal-pty/sessions/{session_id}/output",
                params={"after": offset, "wait_ms": 100},
            )
            assert chunk.status_code == 200, chunk.text
            body = chunk.json()
            offset = body["next"]
            seen += body["data"]
        assert marker in seen, seen[-500:]

        resized = client.post(
            f"/api/terminal-pty/sessions/{session_id}/resize",
            json={"cols": 100, "rows": 35},
        )
        assert resized.status_code == 200
        assert resized.json()["cols"] == 100

        attached = client.get("/api/terminal-pty/jobs")
        assert attached.status_code == 200
        jobs = attached.json()
        assert jobs["available"] is True and jobs["jobs"][0]["id"] == "job-1"
        assert jobs["jobs"][0]["title"] == "job job-1"

        output = client.get("/api/terminal-pty/jobs/job-1/output").json()
        assert "\x1b[32m" in output["stdout"]
        assert output["truncated"] == {"stdout": False, "stderr": False}

        cancelled = client.post("/api/terminal-pty/jobs/job-1/cancel").json()
        assert cancelled["cancelled"] is True
        assert services.job_engine.cancel_calls == ["job-1"]

        terminated = client.delete(f"/api/terminal-pty/sessions/{session_id}")
        assert terminated.status_code == 200, terminated.text
        assert terminated.json()["orphaned"] == []
        assert client.get(
            f"/api/terminal-pty/sessions/{session_id}/output",
        ).status_code == 404


def test_router_validates_cwd_and_unknown_sessions(tmp_path) -> None:
    client, _ = _router_client()
    with client:
        missing = client.post("/api/terminal-pty/sessions", json={
            "cwd": str(tmp_path / "does-not-exist"),
        })
        assert missing.status_code == 400
        assert "directory" in missing.json()["detail"]

        assert client.post(
            "/api/terminal-pty/sessions/nope/input", json={"data": "x"},
        ).status_code == 404
        assert client.delete("/api/terminal-pty/sessions/nope").status_code == 404


async def test_manager_rejects_invalid_input_and_shell(tmp_path) -> None:
    manager = TerminalPtyManager()
    with pytest.raises(TerminalPtyError):
        await manager.create_session(cwd=str(tmp_path), shell="not-a-shell")
    session = await manager.create_session(
        cwd=str(tmp_path), argv=[sys.executable, "-u", "-c", "import time; time.sleep(30)"],
        force_pipe=True,
    )
    try:
        with pytest.raises(TerminalPtyError):
            await manager.write(session["id"], 123)  # type: ignore[arg-type]
        with pytest.raises(TerminalPtyError):
            await manager.write(session["id"], "x" * 70_000)
    finally:
        await manager.terminate(session["id"])
