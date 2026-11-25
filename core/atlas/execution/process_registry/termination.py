"""Process-tree termination, identity fencing and owner-death supervision.

Two ownership mechanisms, matching the platform:

* Windows: every spawned child is assigned to its own Job Object configured with
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.  Terminating the tree terminates the
  job; closing the last handle kills whatever the root left behind.  No
  ``taskkill`` shell-out and no PPID archaeology.
* POSIX: the child leads its own session (``setsid`` via ``start_new_session``)
  and its process group is registered with a per-registry supervisor process
  whose stdin is a pipe from the registry.  EOF on that pipe means the owner died
  by any cause, and the supervisor ``killpg``s every still-registered group.

Identity is checked before any signal: ``kill_tree`` compares the live kernel
start time with the recorded one and refuses a recycled pid.
"""

from __future__ import annotations

import ctypes
import logging
import os
import signal
import subprocess
import sys
import threading
import time

__all__ = [
    "CREATE_TIME_TOLERANCE",
    "JobObject",
    "OwnedGroupSupervisor",
    "identity_alive",
    "kill_tree",
    "live_create_time",
    "terminate_pid_tree",
    "wait_until",
]

logger = logging.getLogger(__name__)

CREATE_TIME_TOLERANCE = 2.0
_KILL_GRACE_SECONDS = 2.0


def live_create_time(pid: int) -> float | None:
    """Kernel start time of a live process; ``None`` when gone or unreadable."""
    try:
        import psutil

        proc = psutil.Process(int(pid))
        if not proc.is_running():
            return None
        return float(proc.create_time())
    except Exception:  # noqa: BLE001 - best-effort OS probe, "gone" is a valid answer
        return None


def identity_alive(pid: int | None, create_time: float | None) -> bool:
    """Whether ``(pid, create_time)`` names a live incarnation (tolerance checked)."""
    if not pid or pid <= 0:
        return False
    live = live_create_time(pid)
    if live is None:
        return False
    if create_time is None:
        return True
    return abs(live - float(create_time)) <= CREATE_TIME_TOLERANCE


def wait_until(predicate, timeout: float, interval: float = 0.02) -> bool:
    """Bounded wait for ``predicate``; the event wait yields without a busy loop."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    event = threading.Event()
    while True:
        if predicate():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return predicate()
        event.wait(min(interval, remaining))


# --- Windows job objects ---------------------------------------------------


class JobObject:
    """One kill-on-close Job Object holding a child's whole process tree."""

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("job objects are Windows-only")
        self._handle = self._create_job()
        self._closed = False
        self._lock = threading.Lock()

    @classmethod
    def _create_job(cls) -> int:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "ReadOperationCount",
                    "WriteOperationCount",
                    "OtherOperationCount",
                    "ReadTransferCount",
                    "WriteTransferCount",
                    "OtherTransferCount",
                )
            ]

        class _BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.POINTER(wintypes.ULONG)),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimits),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = cls._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            handle,
            cls._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise OSError(error, "SetInformationJobObject failed")
        return int(handle)

    @staticmethod
    def _kernel32():
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_uint]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.TerminateJobObject.restype = ctypes.c_int
        kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        return kernel32

    def assign(self, pid: int) -> bool:
        """Place ``pid`` (and everything it spawns later) inside this job."""
        process_set_quota = 0x0100
        process_terminate = 0x0001
        with self._lock:
            if self._closed:
                return False
            kernel32 = self._kernel32()
            handle = kernel32.OpenProcess(process_set_quota | process_terminate, False, int(pid))
            if not handle:
                logger.debug("OpenProcess(%s) failed: %s", pid, ctypes.get_last_error())
                return False
            try:
                return bool(kernel32.AssignProcessToJobObject(self._handle, handle))
            finally:
                kernel32.CloseHandle(handle)

    def terminate(self, exit_code: int = 1) -> bool:
        with self._lock:
            if self._closed:
                return False
            return bool(self._kernel32().TerminateJobObject(self._handle, int(exit_code)))

    def close(self) -> None:
        """Close the handle: KILL_ON_JOB_CLOSE then tears down any surviving tree."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._kernel32().CloseHandle(self._handle)
            except Exception:
                logger.debug("CloseHandle for job object failed", exc_info=True)


# --- POSIX owner-death supervisor -----------------------------------------

_SUPERVISOR_CODE = r"""
import os
import signal
import sys
import time

owned = set()
for line in sys.stdin:
    parts = line.split()
    if len(parts) != 2:
        continue
    verb, value = parts
    try:
        pgid = int(value)
    except ValueError:
        continue
    if verb == "register":
        owned.add(pgid)
    elif verb == "release":
        owned.discard(pgid)
if owned:
    for pgid in owned:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(1.0)
    for pgid in owned:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
"""


class OwnedGroupSupervisor:
    """POSIX supervisor: registered process groups die when this owner dies."""

    def __init__(self) -> None:
        if os.name != "posix":
            raise OSError("the owner-death supervisor is POSIX-only")
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._owned: set[int] = set()
        self._start()

    def _start(self) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-c", _SUPERVISOR_CODE],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            text=True,
            encoding="utf-8",
        )
        if self._owned:
            self._send([f"register {pgid}" for pgid in sorted(self._owned)])

    def _send(self, lines: list[str]) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            assert proc.stdin is not None
            proc.stdin.write("".join(line + "\n" for line in lines))
            proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            logger.debug("owner-death supervisor is unreachable", exc_info=True)

    def own(self, pgids) -> None:
        wanted = {int(pgid) for pgid in pgids if int(pgid) > 0}
        if not wanted:
            return
        with self._lock:
            new = wanted - self._owned
            self._owned.update(wanted)
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            if new:
                self._send([f"register {pgid}" for pgid in sorted(new)])

    def release(self, pgids) -> None:
        wanted = {int(pgid) for pgid in pgids}
        with self._lock:
            gone = wanted & self._owned
            self._owned.difference_update(wanted)
            if gone:
                self._send([f"release {pgid}" for pgid in sorted(gone)])

    def close(self) -> None:
        """Close the pipe: EOF makes the supervisor reap every registered group."""
        with self._lock:
            proc, self._proc = self._proc, None
            self._owned.clear()
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


# --- tree termination ------------------------------------------------------


def _psutil_descendants(pid: int) -> list:
    try:
        import psutil

        proc = psutil.Process(pid)
        return proc.children(recursive=True)
    except Exception:  # noqa: BLE001 - best-effort descendant snapshot
        return []


def terminate_pid_tree(
    pid: int,
    create_time: float | None = None,
    *,
    grace: float = _KILL_GRACE_SECONDS,
) -> bool:
    """Terminate one proven incarnation and its descendants.

    Returns ``False`` when the identity does not match (a recycled pid is never
    signalled) or the process is already gone.
    """
    if not identity_alive(pid, create_time):
        logger.warning(
            "refusing to terminate pid %s: live start time does not match the recorded identity",
            pid,
        )
        return False
    if os.name == "nt":
        import psutil

        try:
            proc = psutil.Process(pid)
        except Exception:  # noqa: BLE001 - psutil cannot see a vanished process
            return True
        descendants = _psutil_descendants(pid)
        for child in descendants:
            try:
                child.terminate()
            except Exception:  # noqa: BLE001 - the descendant may be gone already
                logger.debug("terminate of descendant %s failed", child.pid, exc_info=True)
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001 - the process may be gone already
            logger.debug("terminate of pid %s failed", pid, exc_info=True)
        _, alive = psutil.wait_procs([*descendants, proc], timeout=max(0.1, grace))
        for survivor in alive:
            try:
                survivor.kill()
            except Exception:  # noqa: BLE001 - reported as a survivor by the caller
                logger.debug("SIGKILL of pid %s failed", survivor.pid, exc_info=True)
        return True
    # POSIX: the child led its own session; kill the group it still leads.
    try:
        os.killpg(int(pid), signal.SIGTERM)  # windows-footgun: ok — POSIX-only branch
    except ProcessLookupError:
        return True
    except OSError:
        pass
    # SIGKILL the whole group even when the leader already exited: descendants that
    # ignored SIGTERM are still addressed by the group id the leader owned.
    wait_until(lambda: live_create_time(pid) is None, grace)
    try:
        os.killpg(int(pid), signal.SIGKILL)  # windows-footgun: ok — POSIX-only branch
    except ProcessLookupError:
        pass
    except OSError:
        pass
    return True


def kill_tree(
    pid: int,
    create_time: float | None,
    *,
    ledger=None,
    grace: float = _KILL_GRACE_SECONDS,
) -> bool:
    """Identity-fenced tree kill usable from any process.

    The ledger adds a second proof when present: an entry for this pid whose
    recorded birth differs from ``create_time`` (or that is marked reused) means
    the caller is holding a stale identity, and nothing is signalled.
    """
    if not pid or pid <= 0:
        return False
    if ledger is not None:
        match = ledger.lookup(pid)
        if match.reused:
            logger.warning("refusing to kill pid %s: the number was reused", pid)
            return False
        if create_time is not None and match.create_time is not None:
            if abs(float(match.create_time) - float(create_time)) > CREATE_TIME_TOLERANCE:
                logger.warning("refusing to kill pid %s: ledger birth differs", pid)
                return False
    return terminate_pid_tree(pid, create_time, grace=grace)
