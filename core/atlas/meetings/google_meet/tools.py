"""Agent-facing tools for the Google Meet notetaker.

Four JSON-safe tools — join, status, transcript, leave — all sharing one
:class:`ProcessManager` per meetings data directory.  Join is hard-gated on an
explicit user request plus consent acknowledgement, and only full
``https://meet.google.com/...`` links are accepted.  Every response carries the
recording/consent notice.

The worker is spawned detached: :func:`meet_join` returns after the guard is
written and the OS process exists, never waiting for the meeting.
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Any

from atlas.meetings.google_meet import models
from atlas.meetings.google_meet.models import (
    MEETING_NOTICE,
    MeetConfig,
    MeetingAlreadyActive,
    MeetingUrlError,
    meeting_code,
)
from atlas.meetings.google_meet.process_manager import ProcessManager
from atlas.meetings.google_meet.transcript import read_lines

logger = logging.getLogger(__name__)

_MANAGERS: dict[str, ProcessManager] = {}


def _manager(data_dir: str | Path | None = None) -> ProcessManager:
    """Process-wide manager per resolved data directory (one guard file each)."""
    root = Path(data_dir) if data_dir else models.default_data_dir()
    key = str(root.expanduser().resolve())
    manager = _MANAGERS.get(key)
    if manager is None:
        manager = ProcessManager(root)
        _MANAGERS[key] = manager
    return manager


def _rejected(error: str, status: str = "rejected", **extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "status": status,
        "state": status,
        "error": error,
        "notice": MEETING_NOTICE,
        **extra,
    }


async def meet_join(
    meeting_url: str,
    *,
    user_initiated: bool = False,
    consent_acknowledged: bool = False,
    confirmed: bool = False,
    duration_limit_s: int = 3600,
    data_dir: str | Path | None = None,
    backend: str | None = None,
    guest_name: str = "Atlas Notetaker",
    headed: bool = False,
) -> dict[str, Any]:
    """Join one Meet call and start the detached transcript worker."""
    if not (user_initiated or confirmed) or not (consent_acknowledged or confirmed):
        return _rejected(
            "meet_join requires an explicit user request (user_initiated/confirmed) "
            "and consent_acknowledged=True; the agent must not join on its own."
        )
    try:
        url = models.validate_meeting_url(meeting_url)
    except MeetingUrlError as exc:
        return _rejected(f"invalid meeting_url: {exc}")
    try:
        limit = max(1, int(duration_limit_s or 3600))
    except (TypeError, ValueError):
        return _rejected("duration_limit_s must be an integer number of seconds")

    manager = _manager(data_dir)
    token = uuid.uuid4().hex
    run_id = f"{meeting_code(url)}-{token[:8]}"
    run_dir = manager.data_dir / "runs" / run_id
    status_path = run_dir / "status.json"
    transcript_path = run_dir / "transcript.txt"
    control_path = run_dir / "leave.request"
    try:
        manager.acquire(
            run_id=run_id,
            meeting_url=url,
            status_path=str(status_path),
            transcript_path=str(transcript_path),
            token=token,
            backend=str(backend or "auto"),
        )
    except MeetingAlreadyActive as exc:
        active = exc.active
        return _rejected(
            "another meeting is already active; call meet_leave first",
            status="active",
            active={
                "run_id": active.get("run_id"),
                "meeting_url": active.get("meeting_url"),
                "started_at": active.get("started_at"),
            },
        )
    except OSError as exc:
        logger.warning("[meet] could not create the single-active guard")
        return _rejected(
            f"could not create the active meeting guard: {type(exc).__name__}", "failed"
        )

    config = MeetConfig(
        meeting_url=url,
        run_dir=str(run_dir),
        run_id=run_id,
        duration_limit_s=limit,
        backend=str(backend or "auto"),
        guest_name=str(guest_name or "Atlas Notetaker"),
        status_path=str(status_path),
        transcript_path=str(transcript_path),
        active_path=str(manager.active_path),
        control_path=str(control_path),
        token=token,
        parent_pid=os.getpid(),
        headed=bool(headed),
    )
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        models.write_json_atomic(run_dir / "config.json", config.as_dict())
        env = dict(os.environ)
        package_root = Path(__file__).resolve().parents[3]
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{package_root}{os.pathsep}{existing}" if existing else str(package_root)
        )
        if backend:
            env["ATLAS_MEET_BACKEND"] = str(backend)
        process = await manager.spawn(
            run_dir / "config.json",
            run_id=run_id,
            env=env,
            log_path=run_dir / "worker.log",
        )
    except (OSError, ValueError, RuntimeError) as exc:
        manager.release(run_id)
        logger.warning("[meet] could not spawn the meeting worker")
        return _rejected(f"failed to start meeting worker: {type(exc).__name__}: {exc}", "failed")
    manager.set_child(run_id, process.pid)
    return {
        "ok": True,
        "status": models.STATE_JOINING,
        "state": models.STATE_JOINING,
        "run_id": run_id,
        "meeting_url": url,
        "pid": process.pid,
        "status_path": str(status_path),
        "transcript_path": str(transcript_path),
        "notice": MEETING_NOTICE,
    }


async def meet_status(
    run_id: str | None = None, *, data_dir: str | Path | None = None
) -> dict[str, Any]:
    """Report the active meeting's state, elapsed time and transcript length."""
    snapshot = _manager(data_dir).status_snapshot(run_id)
    snapshot.setdefault("notice", MEETING_NOTICE)
    return snapshot


async def meet_transcript(
    run_id: str | None = None,
    since_line: int = 0,
    max_lines: int = 200,
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read transcript lines incrementally (``since_line`` → ``next_line``)."""
    manager = _manager(data_dir)
    active = manager.read_active()
    if active is None:
        if run_id:
            fallback = manager.data_dir / "runs" / str(run_id) / "transcript.txt"
            if fallback.is_file():
                return _transcript_payload(fallback, run_id, since_line, max_lines)
        return _rejected("no active meeting", status="idle", lines=[], next_line=0, total_lines=0)
    if run_id is not None and str(active.get("run_id") or "") != str(run_id):
        return _rejected("run_id is not the active meeting", status="idle")
    return _transcript_payload(
        Path(str(active.get("transcript_path") or "")),
        str(active.get("run_id") or ""),
        since_line,
        max_lines,
    )


def _transcript_payload(
    path: Path, run_id: str, since_line: int, max_lines: int
) -> dict[str, Any]:
    try:
        start = max(0, int(since_line))
    except (TypeError, ValueError):
        start = 0
    try:
        limit = max(1, int(max_lines))
    except (TypeError, ValueError):
        limit = 200
    result = read_lines(path, since_line=start, max_lines=limit)
    return {
        "ok": True,
        "status": "transcript",
        "state": "transcript",
        "run_id": run_id,
        "lines": result["lines"],
        "next_line": result["next_line"],
        "total_lines": result["total_lines"],
        "transcript_path": result["path"],
        "notice": MEETING_NOTICE,
    }


async def meet_leave(
    run_id: str | None = None,
    *,
    data_dir: str | Path | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Ask the worker to leave, wait for ``ended``, then signal as a fallback."""
    result = await _manager(data_dir).stop(run_id, timeout=timeout)
    if not result.get("ok"):
        return _rejected(str(result.get("reason") or "no active meeting"), status="idle")
    return {
        "ok": True,
        "state": models.STATE_ENDED,
        "status": models.STATE_ENDED,
        "run_id": result.get("run_id"),
        "meeting_url": result.get("meeting_url"),
        "transcript_path": result.get("transcript_path"),
        "forced": bool(result.get("forced")),
        "notice": MEETING_NOTICE,
    }


__all__ = ["meet_join", "meet_leave", "meet_status", "meet_transcript"]
