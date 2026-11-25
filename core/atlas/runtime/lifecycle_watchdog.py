"""Process-lifecycle backstops: shutdown forensics, watchdogs, restart loop breaker.

Long-running Atlas processes fail in three ways that ordinary logging cannot
explain, and each gets a mechanism here:

* **A shutdown that wedges.** ``atexit`` never runs when the process is killed
  mid-drain, and a frozen teardown produces a clean-looking exit with no record
  of what was still running. :class:`ShutdownForensics` writes the thread stacks
  and the still-pending cleanup actions to disk atomically, both from an
  ``atexit`` hook and, on demand, from a watchdog.
* **A wedged shutdown path that never reaches ``atexit``.** The daemon thread
  armed by :func:`install_shutdown_watchdog` fires after a grace period, dumps
  the same forensic payload to a known path, and can force an exit so the
  supervisor restarts a process that is no longer serving.
* **A restart storm.** Persisted boot times in a sliding window, written
  atomically, let :class:`RestartLoopGuard` refuse the restart that would begin
  another loop; the state is fail-open on I/O errors, because a corrupt file must
  never prevent a legitimate restart.

Also here: :func:`should_restart_when_idle` (a pure predicate for "no work in
flight, quiet long enough") and :func:`cleanup_cgroup_scope` (SIGKILL only the
PIDs in *this* cgroup's descendant scopes, never a sibling slice and never the
cgroup root).
"""

from __future__ import annotations

import atexit
import contextlib
import faulthandler
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

#: Forensics files kept per directory; older dumps are pruned, newest kept.
DEFAULT_FORENSICS_MAX_FILES = 5
#: Extra leash beyond the drain budget before the shutdown watchdog fires.
DEFAULT_SHUTDOWN_WATCHDOG_GRACE_SECONDS = 60.0
#: Startup phase budget before the startup watchdog writes a dump.
DEFAULT_STARTUP_WATCHDOG_SECONDS = 300.0
#: Restart-loop window and threshold (the threshold-th restart inside the window is refused).
DEFAULT_RESTART_WINDOW_SECONDS = 60.0
DEFAULT_MAX_RESTARTS = 3
FORENSICS_PREFIX = "shutdown-forensics-"
FORENSICS_SUFFIX = ".json"
_DEFAULT_DIR_PARTS = ("data", "lifecycle")
_DEFAULT_WATCHDOG_DUMP = "shutdown-watchdog-dump.json"
_DEFAULT_STARTUP_DUMP = "startup-watchdog-dump.json"
_STATE_SCHEMA_VERSION = 1
_MAX_STORED_EVENTS = 50
_POLL_INTERVAL_SECONDS = 0.05
_CGROUP_MAX_DEPTH = 8
_OWN_CGROUP_LINE = re.compile(r"^0::(.+)$", re.MULTILINE)

__all__ = [
    "DEFAULT_FORENSICS_MAX_FILES",
    "DEFAULT_MAX_RESTARTS",
    "DEFAULT_RESTART_WINDOW_SECONDS",
    "DEFAULT_SHUTDOWN_WATCHDOG_GRACE_SECONDS",
    "DEFAULT_STARTUP_WATCHDOG_SECONDS",
    "CgroupCleanupReport",
    "RestartLoopGuard",
    "ShutdownForensics",
    "ShutdownWatchdogHandle",
    "StartupWatchdog",
    "cleanup_cgroup_scope",
    "install_shutdown_watchdog",
    "latest_shutdown_forensics",
    "read_shutdown_forensics",
    "should_restart_when_idle",
    "write_forensics_dump",
]


# ---------------------------------------------------------------------------
# forensic payload
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _default_data_root() -> Path:
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT)


def default_forensics_directory() -> Path:
    """``DATA_ROOT/data/lifecycle`` — beside the OSV snapshot and user settings."""
    return _default_data_root().joinpath(*_DEFAULT_DIR_PARTS)


def _capture_faulthandler() -> str:
    """Faulthandler's all-thread dump as text, captured through a real temp file.

    ``faulthandler.dump_traceback`` needs a file with a descriptor, so a
    ``tempfile.TemporaryFile`` is used and rewound; the forensic payload stays a
    single JSON document without a second, non-atomic write path.
    """
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as handle:
            try:
                faulthandler.dump_traceback(file=handle, all_threads=True)
            except (RuntimeError, ValueError, OSError):
                return ""
            handle.seek(0)
            return handle.read()
    except (OSError, ValueError):
        return ""


def _thread_rows() -> list[dict[str, Any]]:
    """One row per live thread with a formatted stack (file/line/function only).

    Frames are formatted, never inspected for locals: a stack dump is persisted
    and must not carry tokens or user content that a frame happens to hold.
    """
    rows: list[dict[str, Any]] = []
    frames = sys._current_frames()
    for thread in threading.enumerate():
        frame = frames.get(thread.ident)
        rows.append(
            {
                "name": thread.name,
                "ident": thread.ident,
                "daemon": bool(thread.daemon),
                "alive": thread.is_alive(),
                "stack": "".join(traceback.format_stack(frame)) if frame is not None else "",
            }
        )
    return rows


def _build_payload(
    reason: str,
    *,
    extra: dict[str, Any] | None = None,
    pending_cleanups: Sequence[str] = (),
    pid: int | None = None,
) -> dict[str, Any]:
    threads = _thread_rows()
    return {
        "schema_version": _STATE_SCHEMA_VERSION,
        "generated_at": _utc_now_iso(),
        "reason": reason,
        "pid": os.getpid() if pid is None else int(pid),
        "ppid": os.getppid(),
        "thread_count": len(threads),
        "threads": threads,
        "pending_cleanups": list(pending_cleanups),
        "faulthandler": _capture_faulthandler(),
        "extra": dict(extra or {}),
    }


def write_forensics_dump(
    path: str | os.PathLike[str],
    *,
    reason: str,
    extra: dict[str, Any] | None = None,
    pending_cleanups: Sequence[str] = (),
) -> Path | None:
    """Atomically write one forensic payload to ``path``; ``None`` on I/O failure.

    Never raises: this runs on the exit path, where a diagnostics failure must not
    become the reason the process refuses to die.
    """
    target = Path(path)
    payload = _build_payload(reason, extra=extra, pending_cleanups=pending_cleanups)
    try:
        atomic_write_text(
            target, json.dumps(payload, ensure_ascii=False, indent=2), create_parents=True
        )
    except OSError:
        return None
    return target


def read_shutdown_forensics(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Read a forensic dump back; ``None`` when it is missing or not a JSON object."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def latest_shutdown_forensics(directory: str | os.PathLike[str]) -> Path | None:
    """Newest ``shutdown-forensics-*.json`` in ``directory``, or ``None``."""
    try:
        candidates = sorted(
            Path(directory).glob(f"{FORENSICS_PREFIX}*{FORENSICS_SUFFIX}"),
            key=lambda item: item.name,
        )
    except OSError:
        return None
    return candidates[-1] if candidates else None


def _prune_forensics(directory: Path, max_files: int) -> None:
    """Keep the newest ``max_files`` forensic dumps; never touch other files."""
    with contextlib.suppress(OSError):
        files = sorted(
            directory.glob(f"{FORENSICS_PREFIX}*{FORENSICS_SUFFIX}"), key=lambda item: item.name
        )
        for stale in files[: max(0, len(files) - max_files)]:
            with contextlib.suppress(OSError):
                stale.unlink()


class ShutdownForensics:
    """Collects shutdown context and persists the last dumps, newest ``max_files`` kept.

    ``install()`` registers the ``atexit`` hook; ``snapshot()`` may be called
    directly (watchdogs do exactly that) and is atomic. Registered cleanup
    actions that never completed are recorded by name — that single list is
    usually the whole post-mortem.
    """

    def __init__(
        self,
        *,
        directory: str | os.PathLike[str] | None = None,
        data_root: str | os.PathLike[str] | None = None,
        max_files: int = DEFAULT_FORENSICS_MAX_FILES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._directory = (
            Path(directory)
            if directory is not None
            else Path(data_root) if data_root is not None else None
        )
        self._max_files = max(1, int(max_files))
        self._clock = clock or time.time
        self._pid = os.getpid()
        self._pending: dict[str, str] = {}
        self._lock = threading.Lock()
        self._counter = 0
        self._sequence = 0
        self._snapshot_taken = False
        self._atexit_registered = False
        self._signal_handlers: dict[int, Any] = {}

    @property
    def directory(self) -> Path:
        return (
            self._directory
            if self._directory is not None
            else default_forensics_directory()
        )

    def register_cleanup(self, name: str) -> str:
        """Declare a teardown action that must complete before exit; returns a token."""
        with self._lock:
            self._counter += 1
            token = f"{name}#{self._counter}"
            self._pending[token] = str(name)
            return token

    def complete_cleanup(self, token: str) -> bool:
        """Mark a previously registered action as done; False when unknown."""
        with self._lock:
            return self._pending.pop(token, None) is not None

    def pending_cleanups(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._pending.values())

    def snapshot(
        self, reason: str = "manual", *, extra: dict[str, Any] | None = None
    ) -> Path | None:
        """Write one dump now (atomic) and prune old ones; ``None`` on I/O failure."""
        directory = self.directory
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        target = directory / (
            f"{FORENSICS_PREFIX}{stamp}-{self._pid}-{sequence:03d}{FORENSICS_SUFFIX}"
        )
        written = write_forensics_dump(
            target,
            reason=reason,
            extra={"clock": self._clock(), **(extra or {})},
            pending_cleanups=self.pending_cleanups(),
        )
        if written is not None:
            _prune_forensics(directory, self._max_files)
        return written

    def install(self, *, signals: bool = False) -> None:
        """Register the ``atexit`` hook (and optionally signal handlers).

        A signal handler takes the snapshot and raises ``SystemExit(128+signum)``
        so the process still runs its ``finally`` blocks; the atexit hook then
        sees the snapshot already taken and stays quiet, which keeps exactly one
        dump per death.
        """
        if not self._atexit_registered:
            atexit.register(self._handle_exit)
            self._atexit_registered = True
        if signals and not self._signal_handlers:
            for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT"):
                signum = getattr(signal, name, None)
                if signum is None:
                    continue
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    previous = signal.signal(signum, self._handle_signal)
                    self._signal_handlers[int(signum)] = previous

    def uninstall(self) -> None:
        """Undo :meth:`install`; safe to call when nothing was installed."""
        if self._atexit_registered:
            with contextlib.suppress(Exception):
                atexit.unregister(self._handle_exit)
            self._atexit_registered = False
        for signum, previous in self._signal_handlers.items():
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                signal.signal(signum, previous)
        self._signal_handlers.clear()

    def _handle_exit(self) -> None:
        if self._snapshot_taken:
            return
        self._snapshot_taken = True
        with contextlib.suppress(Exception):
            self.snapshot("atexit")

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        self._snapshot_taken = True
        with contextlib.suppress(Exception):
            self.snapshot(f"signal:{signal.Signals(signum).name}")
        raise SystemExit(128 + int(signum))


# ---------------------------------------------------------------------------
# shutdown watchdog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShutdownWatchdogHandle:
    """Handle for a running shutdown watchdog thread."""

    done: threading.Event
    fired: threading.Event
    thread: threading.Thread
    _cancel: threading.Event

    @property
    def fired_already(self) -> bool:
        return self.fired.is_set()

    def stop(self) -> None:
        """Disarm without declaring shutdown complete (tests, reconfiguration)."""
        self._cancel.set()

    def join(self, timeout: float | None = None) -> None:
        self.thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self.thread.is_alive()


def _watchdog_dump_path(dump_path: str | os.PathLike[str] | None) -> Path:
    if dump_path is not None:
        return Path(dump_path)
    return default_forensics_directory() / _DEFAULT_WATCHDOG_DUMP


def install_shutdown_watchdog(
    grace_seconds: float,
    dump_path: str | os.PathLike[str] | None = None,
    *,
    done_event: threading.Event | None = None,
    snapshot_fn: Callable[[], dict[str, Any]] | None = None,
    pending_supplier: Callable[[], Sequence[str]] | None = None,
    exit_code: int | None = None,
    exit_fn: Callable[[int], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_fire: Callable[[Path | None], None] | None = None,
    name: str = "atlas-shutdown-watchdog",
) -> ShutdownWatchdogHandle:
    """Arm a daemon thread that dumps diagnostics if shutdown overruns ``grace_seconds``.

    The thread exits as soon as ``done_event`` is set (the normal shutdown path
    sets it) or :meth:`ShutdownWatchdogHandle.stop` is called. Otherwise it
    writes the forensic payload to ``dump_path`` and, when ``exit_code`` is
    given, calls ``exit_fn`` (``os._exit`` by default) — a wedged teardown that
    never reaches ``atexit`` still leaves a dump and still lets the supervisor
    restart the process. It is a daemon thread, so it never keeps the
    interpreter alive on its own.
    """
    done = done_event if done_event is not None else threading.Event()
    fired = threading.Event()
    cancel = threading.Event()
    grace = max(0.0, float(grace_seconds))
    target = _watchdog_dump_path(dump_path)
    hard_exit = exit_fn or os._exit

    def _watch() -> None:
        deadline = clock() + grace
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                break
            if done.wait(timeout=min(remaining, _POLL_INTERVAL_SECONDS)) or cancel.is_set():
                return
        if done.is_set() or cancel.is_set():
            return
        snapshot: dict[str, Any] | None = None
        if snapshot_fn is not None:
            try:
                snapshot = snapshot_fn()
            except Exception as exc:  # noqa: BLE001 - a diagnostic hook must not stop the dump
                snapshot = {"snapshot_error": type(exc).__name__}
        pending = ()
        if pending_supplier is not None:
            with contextlib.suppress(Exception):
                pending = tuple(pending_supplier())
        written = write_forensics_dump(
            target,
            reason="shutdown-timeout",
            extra={"grace_seconds": grace, "snapshot": snapshot},
            pending_cleanups=pending,
        )
        fired.set()
        if on_fire is not None:
            with contextlib.suppress(Exception):
                on_fire(written)
        if exit_code is not None:
            hard_exit(int(exit_code))

    thread = threading.Thread(target=_watch, name=name, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        fired.set()
    return ShutdownWatchdogHandle(done=done, fired=fired, thread=thread, _cancel=cancel)


# ---------------------------------------------------------------------------
# restart loop breaker
# ---------------------------------------------------------------------------


class RestartLoopGuard:
    """Sliding-window breaker over persisted restart timestamps.

    ``allow()`` records an attempt and answers ``(allowed, reason)``. The
    ``max_restarts``-th attempt inside ``window_seconds`` is refused, which is the
    earliest point at which a loop is provable; a zero or negative
    ``max_restarts`` disables the breaker. Once tripped, an optional
    ``cooldown_seconds`` (doubling per extra attempt, capped) refuses restarts
    even after the window slides, so a supervisor cannot restart-storm through
    it. State is a JSON file written atomically; an unreadable or corrupt file is
    treated as empty history (fail-open), because the breaker must never be the
    reason a healthy process refuses to come back.
    """

    def __init__(
        self,
        state_path: str | os.PathLike[str],
        window_seconds: float = DEFAULT_RESTART_WINDOW_SECONDS,
        max_restarts: int = DEFAULT_MAX_RESTARTS,
        *,
        now: Callable[[], float] = time.time,
        cooldown_seconds: float = 0.0,
        max_cooldown_seconds: float = 300.0,
    ) -> None:
        self.state_path = Path(state_path)
        self.window_seconds = max(0.0, float(window_seconds))
        self.max_restarts = int(max_restarts)
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.max_cooldown_seconds = max(0.0, float(max_cooldown_seconds))
        self._now = now

    # -- state -----------------------------------------------------------
    def _read_state(self) -> dict[str, Any]:
        try:
            raw = self.state_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {"events": [], "tripped_at": None, "cooldown_until": None}
        if not isinstance(data, dict):
            return {"events": [], "tripped_at": None, "cooldown_until": None}
        events = [
            float(value)
            for value in data.get("events") or []
            if isinstance(value, (int, float))
        ]
        tripped_at = data.get("tripped_at")
        cooldown_until = data.get("cooldown_until")
        return {
            "events": events,
            "tripped_at": tripped_at if isinstance(tripped_at, (int, float)) else None,
            "cooldown_until": (
                cooldown_until if isinstance(cooldown_until, (int, float)) else None
            ),
        }

    def _write_state(
        self,
        events: Sequence[float],
        tripped_at: float | None,
        cooldown_until: float | None,
    ) -> None:
        payload: dict[str, Any] = {
            "schema_version": _STATE_SCHEMA_VERSION,
            "events": [float(value) for value in events[-_MAX_STORED_EVENTS:]],
        }
        if tripped_at is not None:
            payload["tripped_at"] = float(tripped_at)
        if cooldown_until is not None:
            payload["cooldown_until"] = float(cooldown_until)
        with contextlib.suppress(OSError):
            atomic_write_text(
                self.state_path, json.dumps(payload), create_parents=True
            )

    def _window_events(self, state: dict[str, Any], moment: float) -> list[float]:
        return sorted(
            value
            for value in state["events"]
            if value <= moment and moment - value <= self.window_seconds
        )

    def _cooldown_for(self, streak: int) -> float:
        if self.cooldown_seconds <= 0:
            return 0.0
        exponent = max(0, streak - 1)
        return min(self.cooldown_seconds * (2**exponent), self.max_cooldown_seconds)

    def allow(self, now: float | None = None) -> tuple[bool, str]:
        """Record one restart attempt and decide whether it may proceed."""
        moment = float(self._now() if now is None else now)
        state = self._read_state()
        events = self._window_events(state, moment)
        cooldown_until = state["cooldown_until"]
        if cooldown_until is not None and moment < cooldown_until:
            self._write_state(events, state["tripped_at"], cooldown_until)
            return False, f"cooldown active for {cooldown_until - moment:.1f}s"
        events.append(moment)
        if self.max_restarts > 0 and len(events) >= self.max_restarts:
            tripped_at = state["tripped_at"] or moment
            cooldown = self._cooldown_for(len(events) - self.max_restarts + 1)
            next_cooldown = moment + cooldown if cooldown > 0 else None
            self._write_state(events, tripped_at, next_cooldown)
            reason = (
                f"restart loop: {len(events)} restart(s) within "
                f"{self.window_seconds:.0f}s (limit {self.max_restarts})"
            )
            if next_cooldown is not None:
                reason += f"; cooling down {next_cooldown - moment:.1f}s"
            return False, reason
        self._write_state(events, None, None)
        return True, "ok"

    def check(self, now: float | None = None) -> tuple[bool, str]:
        """Answer without recording an attempt (diagnostics and status rows)."""
        moment = float(self._now() if now is None else now)
        state = self._read_state()
        events = self._window_events(state, moment)
        cooldown_until = state["cooldown_until"]
        if cooldown_until is not None and moment < cooldown_until:
            return False, f"cooldown active for {cooldown_until - moment:.1f}s"
        if self.max_restarts > 0 and len(events) >= self.max_restarts:
            return False, (
                f"restart loop: {len(events)} restart(s) within "
                f"{self.window_seconds:.0f}s (limit {self.max_restarts})"
            )
        return True, "ok"

    def reset(self) -> None:
        """Forget the recorded history (clean shutdown, or an operator override)."""
        with contextlib.suppress(OSError):
            self.state_path.unlink(missing_ok=True)

    def state_snapshot(self) -> dict[str, Any]:
        """Current persisted state plus the verdict at the injected clock."""
        moment = float(self._now())
        state = self._read_state()
        allowed, reason = self.check(moment)
        return {
            "state_path": str(self.state_path),
            "window_seconds": self.window_seconds,
            "max_restarts": self.max_restarts,
            "events_in_window": len(self._window_events(state, moment)),
            "tripped_at": state["tripped_at"],
            "cooldown_until": state["cooldown_until"],
            "allowed": allowed,
            "reason": reason,
        }


def should_restart_when_idle(
    active_work: int | Sequence[Any],
    idle_seconds: float,
    minimum_idle_seconds: float,
    *,
    now: float | None = None,
) -> bool:
    """Pure predicate: restart only with nothing in flight and a quiet window.

    ``active_work`` is a count or a collection of live units; ``idle_seconds`` is
    how long the process has been quiet, supplied by the caller's own idle
    tracker. ``now`` is accepted so a call site can pass one shared clock; the
    decision itself depends only on the idle duration, which is what makes the
    function deterministic and cheap to test.
    """
    del now
    count = (
        int(active_work)
        if isinstance(active_work, (int, float)) and not isinstance(active_work, bool)
        else len(active_work)
    )
    return count <= 0 and float(idle_seconds) >= max(0.0, float(minimum_idle_seconds))


# ---------------------------------------------------------------------------
# cgroup scope cleanup
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CgroupCleanupReport:
    """Result of one cgroup sweep; ``status`` is cleaned / nothing-to-do / skipped / refused."""

    status: str
    own_cgroup: str | None
    root: str
    scopes_scanned: int
    pids_found: tuple[int, ...]
    pids_signalled: tuple[int, ...]
    errors: tuple[str, ...]
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "own_cgroup": self.own_cgroup,
            "root": self.root,
            "scopes_scanned": self.scopes_scanned,
            "pids_found": list(self.pids_found),
            "pids_signalled": list(self.pids_signalled),
            "errors": list(self.errors),
            "reason": self.reason,
        }


def _read_own_cgroup(proc_cgroup: Path | None = None) -> str | None:
    """The v2 path from ``/proc/self/cgroup`` (the ``0::`` line), or ``None``."""
    path = Path(proc_cgroup) if proc_cgroup is not None else Path("/proc/self/cgroup")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = _OWN_CGROUP_LINE.search(text)
    return match.group(1).strip() if match else None


def _normalized_own_cgroup(own: str | None) -> str | None:
    """Reject anything that is not a real descendant path of the cgroup root."""
    if not own:
        return None
    candidate = own.strip()
    if not candidate.startswith("/"):
        return None
    if candidate.strip("/") == "":
        return None
    parts = [part for part in candidate.split("/") if part]
    if any(part in {".", ".."} for part in parts):
        return None
    return "/" + "/".join(parts)


def _descendant_scopes(base: Path) -> list[Path]:
    """Every real (non-symlink) directory strictly below ``base``, depth-capped."""
    scopes: list[Path] = []
    base_depth = len(base.parts)
    for current, dirnames, _filenames in os.walk(base, followlinks=False):
        current_path = Path(current)
        if len(current_path.parts) - base_depth >= _CGROUP_MAX_DEPTH:
            dirnames[:] = []
            continue
        safe_dirs: list[str] = []
        for name in dirnames:
            child = current_path / name
            try:
                if child.is_symlink():
                    continue
            except OSError:
                continue
            scopes.append(child)
            safe_dirs.append(name)
        dirnames[:] = safe_dirs
    return sorted(scopes)


def _read_scope_pids(scope: Path) -> list[int]:
    pids: list[int] = []
    try:
        raw = (scope / "cgroup.procs").read_text(encoding="utf-8")
    except OSError:
        return pids
    for line in raw.splitlines():
        text = line.strip()
        if text.isdigit() and text.isascii():
            pids.append(int(text))
    return pids


def cleanup_cgroup_scope(
    *,
    root: str | os.PathLike[str] = "/sys/fs/cgroup",
    own_cgroup: str | None = None,
    proc_cgroup: str | os.PathLike[str] | None = None,
    kill: Callable[[int, int], None] | None = None,
    signal_number: int | None = None,
) -> CgroupCleanupReport:
    """SIGKILL the PIDs found in *this* cgroup's descendant scopes only.

    Guard rails, in order: the platform must expose ``/proc`` (unless ``kill`` is
    injected), the caller's own cgroup must be readable and not the cgroup root,
    and only directories strictly below that path are walked (symlinks never
    followed). Sibling slices, the root slice and the caller's own scope are
    untouched by construction. ``kill`` is an injectable seam for tests; the
    default is ``os.kill`` with ``SIGKILL``.
    """
    root_path = Path(root)
    injected = kill is not None
    if os.name == "nt" and not injected:
        return CgroupCleanupReport(
            "skipped", own_cgroup, str(root_path), 0, (), (), (),
            "cgroup cleanup is not supported on this platform",
        )
    own = own_cgroup
    if own is None:
        own = _read_own_cgroup(Path(proc_cgroup) if proc_cgroup else None)
    normalized = _normalized_own_cgroup(own)
    if normalized is None:
        return CgroupCleanupReport(
            "refused", own, str(root_path), 0, (), (), (),
            "refusing to sweep: own cgroup is unreadable or resolves to the cgroup root",
        )
    base = root_path / normalized.lstrip("/")
    try:
        base_resolved = base.resolve()
        root_resolved = root_path.resolve()
    except (OSError, RuntimeError, ValueError):
        return CgroupCleanupReport(
            "refused", normalized, str(root_path), 0, (), (), (),
            "refusing to sweep: cgroup paths cannot be resolved",
        )
    if base_resolved == root_resolved or not base_resolved.is_relative_to(root_resolved):
        return CgroupCleanupReport(
            "refused", normalized, str(root_path), 0, (), (), (),
            "refusing to sweep: own cgroup resolves outside the cgroup root",
        )
    if not base_resolved.is_dir():
        return CgroupCleanupReport(
            "skipped", normalized, str(root_path), 0, (), (), (),
            "own cgroup directory is not present under the cgroup root",
        )
    signaller = kill or os.kill
    if signal_number is not None:
        signum = int(signal_number)
    else:
        signum = int(getattr(signal, "SIGKILL", signal.SIGTERM))
    self_pid = os.getpid()
    scopes = _descendant_scopes(base_resolved)
    found: list[int] = []
    signalled: list[int] = []
    errors: list[str] = []
    for scope in scopes:
        for pid in _read_scope_pids(scope):
            if pid == self_pid or pid in found:
                continue
            found.append(pid)
            try:
                signaller(pid, signum)
            except ProcessLookupError:
                continue
            except OSError as exc:
                errors.append(f"pid {pid}: {type(exc).__name__}")
                continue
            signalled.append(pid)
    return CgroupCleanupReport(
        "cleaned" if signalled else "nothing-to-do",
        normalized,
        str(root_path),
        len(scopes),
        tuple(found),
        tuple(signalled),
        tuple(errors),
        f"swept {len(scopes)} descendant scope(s) of {normalized}",
    )


# ---------------------------------------------------------------------------
# startup watchdog
# ---------------------------------------------------------------------------


class StartupWatchdog:
    """Daemon thread that dumps thread stacks when a startup phase overruns.

    ``kick()`` extends the deadline for an intentionally idle wait;
    ``lease(seconds)`` claims a phase-owned extension for legitimately slow work
    (a schema migration) and is honoured while it lasts. ``disarm()`` as soon as
    the process is ready. The thread never hard-exits unless ``exit_code`` is
    given, so a caller may use it purely as an observer.
    """

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_STARTUP_WATCHDOG_SECONDS,
        *,
        dump_path: str | os.PathLike[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_fire: Callable[[Path | None], None] | None = None,
        exit_code: int | None = None,
        exit_fn: Callable[[int], None] | None = None,
        poll_interval: float = _POLL_INTERVAL_SECONDS,
        name: str = "atlas-startup-watchdog",
    ) -> None:
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self._clock = clock
        self._on_fire = on_fire
        self._exit_code = exit_code
        self._exit_fn = exit_fn or os._exit
        self._poll = max(0.005, float(poll_interval))
        self._dump_path = (
            Path(dump_path) if dump_path is not None
            else default_forensics_directory() / _DEFAULT_STARTUP_DUMP
        )
        self._state = "idle"
        self._lock = threading.Lock()
        self._signal = threading.Event()
        self._fired = threading.Event()
        self._thread: threading.Thread | None = None
        self._deadline = 0.0
        self._lease_until = 0.0
        self._lease_phase: str | None = None
        self._name = name

    # -- control ---------------------------------------------------------
    def start(self) -> StartupWatchdog:
        """Arm and start the watcher; returns ``self`` for chaining."""
        with self._lock:
            if self._state in {"armed", "firing"}:
                return self
            self._state = "armed"
            self._deadline = self._clock() + self.timeout_seconds
        thread = threading.Thread(target=self._run, name=self._name, daemon=True)
        self._thread = thread
        try:
            thread.start()
        except RuntimeError:
            with self._lock:
                self._state = "idle"
        return self

    arm = start

    def disarm(self) -> None:
        """Stand down (the process is ready); idempotent and race-safe with firing."""
        with self._lock:
            if self._state == "armed":
                self._state = "disarmed"
        self._signal.set()

    def kick(self, extra_seconds: float = 0.0) -> None:
        """Push the deadline out by ``timeout + extra_seconds`` from now."""
        with self._lock:
            if self._state != "armed":
                return
            self._deadline = self._clock() + self.timeout_seconds + max(0.0, float(extra_seconds))
        self._signal.set()

    def lease(self, seconds: float, phase: str = "") -> None:
        """Claim a phase-owned extension for up to ``seconds`` of legitimate work."""
        expected = float(seconds)
        if expected <= 0:
            return
        with self._lock:
            if self._state != "armed":
                return
            self._lease_until = max(self._lease_until, self._clock() + expected)
            if phase:
                self._lease_phase = str(phase)
        self._signal.set()

    @property
    def fired(self) -> bool:
        return self._fired.is_set()

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def dump_path(self) -> Path:
        return self._dump_path

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    # -- internals -------------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._lock:
                if self._state != "armed":
                    return
                deadline = self._deadline
            remaining = deadline - self._clock()
            if remaining > 0:
                self._signal.wait(timeout=min(remaining, self._poll))
                self._signal.clear()
                continue
            with self._lock:
                if self._state != "armed":
                    return
                if self._lease_until > self._clock():
                    self._deadline = self._lease_until + self._poll
                    continue
                self._state = "firing"
            break
        self._fire()

    def _fire(self) -> None:
        written = write_forensics_dump(
            self._dump_path,
            reason="startup-timeout",
            extra={
                "timeout_seconds": self.timeout_seconds,
                "lease_phase": self._lease_phase,
                "startup_watchdog": True,
            },
        )
        self._fired.set()
        if self._on_fire is not None:
            with contextlib.suppress(Exception):
                self._on_fire(written)
        if self._exit_code is not None:
            self._exit_fn(int(self._exit_code))
