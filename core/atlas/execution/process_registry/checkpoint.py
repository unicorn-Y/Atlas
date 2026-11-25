"""Checkpoint/handoff of live process records across processes.

A checkpoint is a small JSON document: identity (``pid`` + ``create_time``),
launch facts (argv/cwd/env scope), log paths with their absolute cursors, and
the state.  It is written atomically, so another process (the next interpreter
after a restart, or a parent taking a subagent's job over) can adopt the record:
read the same log files from the same offsets and terminate the same incarnation.

Restoring is identity-fenced.  A pid whose recorded birth no longer matches is
reported ``lost`` with reason ``pid_reused``; it is never adopted and never
signalled.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from atlas.execution.process_registry.lifecycle import (
    TERMINAL_STATES,
    ProcessRecord,
    ProcessState,
)
from atlas.execution.process_registry.output_log import OutputLog
from atlas.execution.process_registry.termination import identity_alive, live_create_time

__all__ = [
    "CHECKPOINT_VERSION",
    "checkpoint",
    "checkpoint_payload",
    "handoff",
    "restore_from_checkpoint",
]

CHECKPOINT_VERSION = 1

_WRITE_LOCK = threading.Lock()


def _log_payload(log: OutputLog) -> dict[str, Any]:
    return {
        "path": str(log.path),
        "max_bytes": log.max_bytes,
        "dropped_prefix": log.dropped_prefix,
        "total_bytes": log.total_bytes,
    }


def checkpoint_payload(record: ProcessRecord) -> dict[str, Any]:
    """The complete, serializable description of ``record``."""
    return {
        "version": CHECKPOINT_VERSION,
        "record_id": record.record_id,
        "pid": record.pid,
        "create_time": record.create_time,
        "argv": list(record.argv),
        "cwd": record.cwd,
        "label": record.label,
        "owner": record.owner,
        "session": record.session,
        "agent": record.agent,
        "root": str(record.root),
        "env_scope": dict(record.env_scope),
        "spawn_tag": record.spawn_tag,
        "state": record.state.value,
        "started_at": record.started_at,
        "ended_at": record.ended_at,
        "exit_code": record.exit_code,
        "last_prompt": record.last_prompt,
        "termination_reason": record.termination_reason,
        "handed_off_to": record.handed_off_to,
        "stdout": _log_payload(record.stdout_log),
        "stderr": _log_payload(record.stderr_log),
        "saved_at": time.time(),
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    text = json.dumps(payload, ensure_ascii=True, indent=1)
    with _WRITE_LOCK:
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def checkpoint(
    record: ProcessRecord,
    *,
    directory: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Write the record's checkpoint atomically and return the payload."""
    target_dir = Path(directory) if directory is not None else record.root / "checkpoints"
    payload = checkpoint_payload(record)
    _write_json(target_dir / f"{record.record_id}.json", payload)
    return payload


def _log_from_payload(payload: dict[str, Any], *, fallback_stream: str) -> OutputLog:
    return OutputLog(
        payload.get("path") or "",
        stream=fallback_stream,
        max_bytes=payload.get("max_bytes"),
        dropped_prefix=int(payload.get("dropped_prefix") or 0),
        total_bytes=int(payload.get("total_bytes") or 0),
    )


def record_from_payload(payload: dict[str, Any]) -> ProcessRecord:
    """Build a detached record from a checkpoint and reconcile it with the OS."""
    if not isinstance(payload, dict) or payload.get("version") != CHECKPOINT_VERSION:
        raise ValueError("unsupported process checkpoint format")
    record_id = payload.get("record_id")
    pid = payload.get("pid")
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("process checkpoint has no record_id")
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("process checkpoint has no pid")
    root = Path(payload.get("root") or ".")
    saved_state = str(payload.get("state") or ProcessState.RUNNING.value)
    try:
        initial = ProcessState(saved_state)
    except ValueError:
        initial = ProcessState.RUNNING
    if initial in TERMINAL_STATES:
        initial_state = initial
    else:
        initial_state = ProcessState.STARTING
    record = ProcessRecord(
        record_id=record_id,
        argv=[str(item) for item in payload.get("argv") or []],
        cwd=str(payload.get("cwd") or ""),
        label=str(payload.get("label") or ""),
        owner=str(payload.get("owner") or ""),
        session=str(payload.get("session") or ""),
        agent=str(payload.get("agent") or ""),
        root=root,
        env_scope={str(key): str(value) for key, value in (payload.get("env_scope") or {}).items()},
        spawn_tag=str(payload.get("spawn_tag") or ""),
        stdout_log=_log_from_payload(payload.get("stdout") or {}, fallback_stream="stdout"),
        stderr_log=_log_from_payload(payload.get("stderr") or {}, fallback_stream="stderr"),
        started_at=float(payload.get("started_at") or time.time()),
        state=initial_state,
        pid=pid,
        create_time=payload.get("create_time"),
        exit_code=None if payload.get("exit_code") is None else int(payload["exit_code"]),
        ended_at=payload.get("ended_at"),
        last_prompt=payload.get("last_prompt"),
        termination_reason=payload.get("termination_reason"),
        detached=True,
    )
    if initial_state in TERMINAL_STATES:
        return record
    if identity_alive(pid, record.create_time):
        record.transition(ProcessState.RUNNING, "restored")
        if saved_state == ProcessState.AWAITING_INPUT.value:
            record.rescan_prompt()
    elif live_create_time(pid) is not None:
        record.mark_lost("pid_reused")
    else:
        record.mark_lost("process_gone")
    return record


def restore_from_checkpoint(
    path: str | os.PathLike[str],
    *,
    registry=None,
) -> ProcessRecord:
    """Read one checkpoint file; optionally adopt the record into ``registry``."""
    source = Path(path)
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    record = record_from_payload(payload)
    if registry is not None:
        registry.adopt_record(record)
    return record


def handoff(record: ProcessRecord, new_registry) -> ProcessRecord:
    """Checkpoint ``record`` into ``new_registry`` and adopt it there.

    The destination reads the same log files and can terminate the same
    incarnation; ownership on the source side is only annotated.
    """
    target_dir = Path(new_registry.root) / "checkpoints"
    payload = checkpoint(record, directory=target_dir)
    checkpoint_path = target_dir / f"{payload['record_id']}.json"
    restored = restore_from_checkpoint(checkpoint_path, registry=new_registry)
    record.handed_off_to = str(Path(new_registry.root))
    return restored
