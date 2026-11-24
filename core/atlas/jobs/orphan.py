"""Orphaned job process verification (Wave 8 / W8-3).

When a new :class:`atlas.jobs.engine.JobEngine` opens a ledger that still has a
``running`` record, the recorded child may be:

* a leftover child of the *previous* engine process — kill it, or it keeps
  running forever;
* a completely unrelated process that reused the PID — killing it would be a
  real bug.

A bare ``pid`` cannot tell those apart.  A job record therefore carries two
identity witnesses captured at spawn time:

``pid_start_time``
    ``psutil.Process(pid).create_time()`` (epoch seconds).  A reused PID has a
    different creation time.
``command_fingerprint``
    SHA-256 over the job's argv with ``argv[0]`` reduced to its basename.  A
    reused PID almost never has the same command line, and a job's argv is
    stable for its whole life.

:func:`verify_orphan` combines both and returns a decision.  Only an explicit
``confirmed`` verdict is killable; ``identity_mismatch``, ``command_mismatch``,
``unverifiable``, ``already_dead`` and ``no_process`` never signal a process.
Legacy records written before Wave 8 have no witnesses at all, so they are
``unverifiable`` by design — the engine marks them interrupted and leaves the
process alone rather than guessing.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "OrphanVerdict",
    "ProcessIdentity",
    "ProcessInspectionError",
    "command_fingerprint",
    "inspect_process",
    "process_start_time",
    "terminate_verified_orphan",
    "verify_orphan",
]

#: create_time jitter allowed between "recorded at spawn" and "read now".
IDENTITY_TOLERANCE_SECONDS = 2.0
#: How long to wait for a killed tree to actually disappear.
DEFAULT_KILL_WAIT_SECONDS = 5.0
DEFAULT_KILL_POLL_SECONDS = 0.05

CONFIRMED = "confirmed"
KILLED = "killed"
KILL_FAILED = "kill_failed"
ALREADY_DEAD = "already_dead"
NO_PROCESS = "no_process"
IDENTITY_MISMATCH = "identity_mismatch"
COMMAND_MISMATCH = "command_mismatch"
UNVERIFIABLE = "unverifiable"

_KILLABLE = frozenset({CONFIRMED})


class ProcessInspectionError(RuntimeError):
    """Process identity could not be read (psutil missing or access denied)."""


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_time: float | None
    cmdline: tuple[str, ...]
    exe: str = ""
    name: str = ""


@dataclass(frozen=True)
class OrphanVerdict:
    """The recovery decision for one recorded ``running`` job."""

    decision: str
    detail: str
    pid: int | None = None

    @property
    def killable(self) -> bool:
        return self.decision in _KILLABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "detail": self.detail,
            "pid": self.pid,
        }


def command_fingerprint(argv: tuple[str, ...] | list[str] | None) -> str:
    """Stable SHA-256 of an argv, insensitive to argv[0]'s directory spelling.

    Windows reports the interpreter's full executable path in
    ``psutil.Process.cmdline()`` while the launcher recorded ``sys.executable``;
    reducing the program name to its basename keeps the two comparable without
    weakening the comparison of every other argument.
    """
    items = [str(item) for item in (argv or [])]
    if not items:
        return ""
    normalized = [os.path.basename(items[0]).casefold(), *items[1:]]
    return hashlib.sha256("\x00".join(normalized).encode("utf-8", errors="replace")).hexdigest()


def inspect_process(pid: int) -> ProcessIdentity | None:
    """Live identity of *pid*, or ``None`` when the process is gone.

    Raises :class:`ProcessInspectionError` when the identity cannot be
    read at all; callers must treat that as "do not kill".
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        import psutil
    except ImportError as exc:  # pragma: no cover - psutil is a declared dependency
        raise ProcessInspectionError("psutil is not installed") from exc
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return None
    except psutil.AccessDenied as exc:
        raise ProcessInspectionError(f"access denied reading pid {pid}") from exc
    try:
        start_time: float | None = float(process.create_time())
    except (psutil.Error, OSError, ValueError):
        start_time = None
    try:
        cmdline = tuple(str(item) for item in process.cmdline())
    except (psutil.Error, OSError):
        cmdline = ()
    try:
        exe = str(process.exe())
    except (psutil.Error, OSError):
        exe = ""
    try:
        name = str(process.name())
    except (psutil.Error, OSError):
        name = ""
    return ProcessIdentity(
        pid=pid, start_time=start_time, cmdline=cmdline, exe=exe, name=name
    )


def process_start_time(pid: int) -> float | None:
    """Best-effort creation time captured immediately after a spawn."""
    try:
        identity = inspect_process(pid)
    except ProcessInspectionError:
        return None
    return identity.start_time if identity is not None else None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def verify_orphan(
    record: Mapping[str, Any],
    *,
    inspector: Callable[[int], ProcessIdentity | None] = inspect_process,
    current_pid: int | None = None,
) -> OrphanVerdict:
    """Decide whether *record*'s pid is still this system's old job child."""
    pid = _int_or_none(record.get("pid"))
    if pid is None or pid <= 0:
        return OrphanVerdict(NO_PROCESS, "record has no child pid")
    guarded = os.getpid() if current_pid is None else current_pid
    if pid == guarded:
        return OrphanVerdict(
            UNVERIFIABLE, "refusing to signal the current process", pid=pid,
        )
    try:
        identity = inspector(pid)
    except ProcessInspectionError as exc:
        return OrphanVerdict(UNVERIFIABLE, f"cannot inspect pid {pid}: {exc}", pid=pid)
    if identity is None:
        return OrphanVerdict(ALREADY_DEAD, f"pid {pid} is no longer running", pid=pid)

    recorded_start = _float_or_none(record.get("pid_start_time"))
    if recorded_start is not None and identity.start_time is not None:
        if abs(float(identity.start_time) - recorded_start) > IDENTITY_TOLERANCE_SECONDS:
            return OrphanVerdict(
                IDENTITY_MISMATCH,
                (
                    f"pid {pid} start_time {identity.start_time!r} does not match "
                    f"recorded {recorded_start!r} (pid was reused)"
                ),
                pid=pid,
            )

    recorded_command = str(record.get("command_fingerprint") or "")
    if recorded_command and identity.cmdline:
        actual = command_fingerprint(identity.cmdline)
        if actual != recorded_command:
            return OrphanVerdict(
                COMMAND_MISMATCH,
                f"pid {pid} command line does not match the recorded job argv",
                pid=pid,
            )

    if recorded_start is None and not recorded_command:
        return OrphanVerdict(
            UNVERIFIABLE,
            f"pid {pid} has no start_time or command fingerprint to verify",
            pid=pid,
        )
    if recorded_start is not None and identity.start_time is None:
        return OrphanVerdict(
            UNVERIFIABLE, f"pid {pid} start_time could not be read", pid=pid,
        )
    if recorded_command and not identity.cmdline:
        return OrphanVerdict(
            UNVERIFIABLE, f"pid {pid} command line could not be read", pid=pid,
        )
    return OrphanVerdict(
        CONFIRMED,
        f"pid {pid} matches the recorded job identity",
        pid=pid,
    )


def terminate_verified_orphan(
    record: Mapping[str, Any],
    *,
    killer: Callable[[int], Any],
    inspector: Callable[[int], ProcessIdentity | None] = inspect_process,
    wait_seconds: float = DEFAULT_KILL_WAIT_SECONDS,
    poll_seconds: float = DEFAULT_KILL_POLL_SECONDS,
    current_pid: int | None = None,
) -> OrphanVerdict:
    """Kill the recorded tree only after :func:`verify_orphan` confirms it."""
    verdict = verify_orphan(record, inspector=inspector, current_pid=current_pid)
    if not verdict.killable:
        return verdict
    assert verdict.pid is not None
    try:
        killer(int(verdict.pid))
    except Exception as exc:  # noqa: BLE001 - a failed kill is reported, never raised
        return OrphanVerdict(
            KILL_FAILED, f"kill_process_tree raised {type(exc).__name__}: {exc}",
            pid=verdict.pid,
        )
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    while True:
        try:
            still_there = inspector(int(verdict.pid)) is not None
        except ProcessInspectionError:
            still_there = True
        if not still_there:
            return OrphanVerdict(
                KILLED, f"terminated the job process tree rooted at pid {verdict.pid}",
                pid=verdict.pid,
            )
        if time.monotonic() >= deadline:
            return OrphanVerdict(
                KILL_FAILED,
                f"pid {verdict.pid} is still alive {wait_seconds:g}s after the kill",
                pid=verdict.pid,
            )
        time.sleep(max(0.001, float(poll_seconds)))

