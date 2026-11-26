"""Detached worker lifecycle and the ``.active.json`` single-meeting guard.

The notetaker runs as a separate process so a long meeting never blocks the
agent loop.  Parent and child share only files: ``config.json`` in, ``status.json``
and ``transcript.txt`` out, plus ``leave.request`` for an orderly shutdown.

Exactly one meeting may be active at a time.  The guard is a sentinel file
created with ``O_CREAT|O_EXCL``: the winner writes the record atomically and
keeps it; a loser finds the file, checks the recorded child (or the reserving
owner during the spawn window) and either refuses with
:class:`MeetingAlreadyActive` or, when the pid is dead, removes the stale file
and retries.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from atlas.meetings.google_meet import models
from atlas.meetings.google_meet.models import MeetingAlreadyActive
from atlas.meetings.google_meet.transcript import count_lines

logger = logging.getLogger(__name__)

ACTIVE_FILE_NAME = ".active.json"
LEAVE_REQUEST_NAME = "leave.request"
WORKER_MODULE = "atlas.meetings.google_meet.worker"


def pid_alive(pid: int) -> bool:
    """Whether *pid* is a live process (no signal is delivered on Windows)."""
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if os.name == "nt":
        import ctypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(process_query_limited_information, False, value)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate(pid: int, *, force: bool = False) -> None:
    if not pid_alive(pid):
        return
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(int(pid), sig)
    except (ProcessLookupError, OSError):
        logger.debug("could not signal meeting worker %s", pid, exc_info=True)


class ProcessManager:
    """One ``.active.json`` guard per meetings data directory."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.active_path = self.data_dir / ACTIVE_FILE_NAME
        self._reapers: dict[str, asyncio.Task] = {}

    # -- guard ---------------------------------------------------------------

    def read_active(self) -> dict[str, Any] | None:
        return models.read_json(self.active_path)

    def active_meeting(self) -> dict[str, Any] | None:
        """The guard record when its worker (or spawn reservation) is alive."""
        record = self.read_active()
        if record is None:
            return None
        return record if self._record_alive(record) else None

    @staticmethod
    def _record_alive(record: dict[str, Any]) -> bool:
        child = int(record.get("child_pid") or 0)
        if child:
            return pid_alive(child)
        # Before the spawn, ``pid`` names the reserving parent. A live pid is an
        # active reservation (contract: live pid → refuse); a dead one is stale.
        return pid_alive(int(record.get("pid") or 0))

    def acquire(
        self,
        *,
        run_id: str,
        meeting_url: str,
        status_path: str,
        transcript_path: str,
        token: str,
        backend: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Reserve the single active slot or raise :class:`MeetingAlreadyActive`."""
        record = models.ActiveMeeting(
            run_id=run_id,
            meeting_url=meeting_url,
            started_at=time.time() if now is None else float(now),
            status_path=str(status_path),
            transcript_path=str(transcript_path),
            token=token,
            pid=os.getpid(),
            child_pid=0,
            backend=backend,
        ).as_dict()
        for _attempt in range(4):
            try:
                descriptor = os.open(
                    self.active_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                current = self.read_active()
                if current is not None and self._record_alive(current):
                    raise MeetingAlreadyActive(current) from None
                logger.warning("[meet] removing stale active meeting record")
                with contextlib.suppress(FileNotFoundError, PermissionError):
                    self.active_path.unlink()
                continue
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(record, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                with contextlib.suppress(FileNotFoundError, PermissionError):
                    self.active_path.unlink()
                raise
            return record
        current = self.read_active()
        raise MeetingAlreadyActive(current)

    def set_child(self, run_id: str, child_pid: int) -> dict[str, Any] | None:
        """Attach the spawned worker pid to the current reservation.

        ``pid`` is repointed at the worker too: the reservation briefly kept the
        agent's pid so a concurrent join could not steal the slot before the
        spawn, but the record exposed to readers names the process that actually
        owns the meeting.
        """
        record = self.read_active()
        if record is None or str(record.get("run_id") or "") != str(run_id):
            return None
        record["owner_pid"] = int(record.get("pid") or 0)
        record["pid"] = int(child_pid)
        record["child_pid"] = int(child_pid)
        models.write_json_atomic(self.active_path, record)
        return record

    def release(self, run_id: str | None = None) -> bool:
        """Remove the guard (only for *run_id* when given); idempotent."""
        record = self.read_active()
        if record is not None and run_id is not None:
            if str(record.get("run_id") or "") != str(run_id):
                return False
        with contextlib.suppress(FileNotFoundError, PermissionError):
            self.active_path.unlink()
            return True
        return not self.active_path.exists()

    # -- process control -----------------------------------------------------

    async def spawn(
        self,
        config_path: str | Path,
        *,
        run_id: str = "",
        env: dict[str, str] | None = None,
        log_path: str | Path | None = None,
    ) -> asyncio.subprocess.Process:
        """Start the worker detached from the agent loop and return immediately."""
        argv = [sys.executable, "-m", WORKER_MODULE, "--config", str(config_path)]
        spawn_env = dict(os.environ if env is None else env)
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.DEVNULL,
            "env": spawn_env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        log_handle = None
        if log_path is not None:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(log_path, "ab", buffering=0)  # noqa: SIM115 - handed to the child
            kwargs["stdout"] = log_handle
            kwargs["stderr"] = subprocess.STDOUT
        try:
            process = await asyncio.create_subprocess_exec(*argv, **kwargs)
        finally:
            if log_handle is not None:
                log_handle.close()

        async def _reap() -> None:
            returncode = await process.wait()
            # Close the transport while this loop is still alive: a Process
            # object finalized on a dead loop raises "Event loop is closed".
            transport = getattr(process, "_transport", None)
            if transport is None:
                return
            # Mirror the exit status onto the underlying Popen before the
            # transport drops its handle; otherwise Popen.__del__ polls an
            # already-closed Windows handle (WinError 6, unraisable).
            popen = getattr(transport, "_proc", None)
            if popen is not None and getattr(popen, "returncode", None) is None:
                popen.returncode = returncode
            with contextlib.suppress(Exception):
                transport.close()

        task = asyncio.create_task(_reap())
        if run_id:
            self._reapers[run_id] = task
        return process

    async def await_reaped(self, run_id: str, *, timeout: float = 2.0) -> bool:
        """Wait (bounded) for the worker's reaper task so the loop can close cleanly."""
        task = self._reapers.pop(str(run_id or ""), None)
        if task is None:
            return True
        if task.get_loop() is not asyncio.get_running_loop():
            # The run belongs to another event loop (e.g. a prior test); its
            # reaper cannot be awaited from here without blocking this one.
            return not task.done()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            logger.debug("[meet] worker reaper did not finish before timeout")
            return task.done()
        except asyncio.CancelledError:
            raise
        return True

    async def wait_for_state(
        self,
        status_path: str | Path,
        states: set[str] | frozenset[str],
        *,
        timeout: float,
        interval: float = 0.05,
    ) -> dict[str, Any] | None:
        """Wait (bounded) until ``status.json`` reports one of *states*."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() <= deadline:
            document = models.read_json(status_path)
            if document is not None and str(document.get("state") or "") in states:
                return document
            await asyncio.sleep(interval)
        return models.read_json(status_path)

    async def stop(
        self,
        run_id: str | None = None,
        *,
        timeout: float = 8.0,
        kill_timeout: float = 2.0,
    ) -> dict[str, Any]:
        """Ask the worker to leave, wait for ``ended``, then signal as a fallback."""
        record = self.read_active()
        if record is None:
            if run_id is not None:
                await self.await_reaped(str(run_id))
            return {"ok": False, "reason": "no active meeting"}
        if run_id is not None and str(record.get("run_id") or "") != str(run_id):
            await self.await_reaped(str(run_id))
            return {"ok": False, "reason": "no matching active meeting"}
        status_path = Path(str(record.get("status_path") or ""))
        control_path = status_path.with_name(LEAVE_REQUEST_NAME)
        models.write_text_atomic(control_path, "leave\n")
        document = await self.wait_for_state(
            status_path,
            {models.STATE_ENDED, models.STATE_FAILED},
            timeout=timeout,
        )
        forced = False
        state = str((document or {}).get("state") or "")
        child_pid = int(record.get("child_pid") or 0)
        if state not in {models.STATE_ENDED, models.STATE_FAILED}:
            forced = True
            _terminate(child_pid or int(record.get("pid") or 0))
            document = await self.wait_for_state(
                status_path,
                {models.STATE_ENDED, models.STATE_FAILED},
                timeout=kill_timeout,
            )
            state = str((document or {}).get("state") or "")
            if state not in {models.STATE_ENDED, models.STATE_FAILED}:
                _terminate(child_pid or int(record.get("pid") or 0), force=True)
        self.release(str(record.get("run_id") or run_id or ""))
        await self.await_reaped(str(record.get("run_id") or run_id or ""))
        return {
            "ok": True,
            "state": state or models.STATE_ENDED,
            "run_id": record.get("run_id"),
            "meeting_url": record.get("meeting_url"),
            "transcript_path": record.get("transcript_path"),
            "forced": forced,
        }

    # -- snapshots -----------------------------------------------------------

    def status_snapshot(self, run_id: str | None = None) -> dict[str, Any]:
        """Active guard + worker status document, or an idle descriptor."""
        record = self.read_active()
        if record is None:
            return {
                "ok": False,
                "status": "idle",
                "state": "idle",
                "reason": "no active meeting",
            }
        if run_id is not None and str(record.get("run_id") or "") != str(run_id):
            return {
                "ok": False,
                "status": "idle",
                "state": "idle",
                "reason": "run_id not active",
            }
        document = models.read_json(record.get("status_path") or "") or {}
        state = str(document.get("state") or "")
        child_pid = int(record.get("child_pid") or 0)
        alive = pid_alive(child_pid) if child_pid else self._record_alive(record)
        if not state:
            state = models.STATE_ENDED if not alive else models.STATE_JOINING
        started = float(record.get("started_at") or 0.0)
        return {
            "ok": True,
            "status": state,
            "state": state,
            "run_id": str(record.get("run_id") or ""),
            "meeting_url": str(record.get("meeting_url") or ""),
            "started_at": started,
            "elapsed_s": round(max(0.0, time.time() - started), 1) if started else 0.0,
            "alive": alive,
            "detail": str(document.get("detail") or ""),
            "transcript_lines": count_lines(record.get("transcript_path") or ""),
            "transcript_path": str(record.get("transcript_path") or ""),
            "status_path": str(record.get("status_path") or ""),
        }


__all__ = [
    "ACTIVE_FILE_NAME",
    "LEAVE_REQUEST_NAME",
    "ProcessManager",
    "WORKER_MODULE",
    "pid_alive",
]
