"""Cross-process advisory lock for the Atlas state documents (Wave 8 / W8-3).

``schedules.json`` and ``jobs.json`` are single-document stores that several
processes can reach: the desktop backend, the CLI, and short-lived workers.
:mod:`atlas.atomic_io` makes one *write* atomic (temp file → fsync → replace),
but a read-modify-write still needs a mutual-exclusion gate or two processes can
each read the same old document and the later writer silently drops the other
one's change.

This module adds that gate.  It is deliberately separate from
:func:`atlas.atomic_io.atomic_write_text` (which stays a pure write primitive)
and is built only from the standard library:

* **Windows** — ``msvcrt.locking`` byte-range locks.  This is a real kernel
  lock: a different process opening the same lock file and asking for the same
  byte range blocks/fails until the holder unlocks or *dies* (the OS releases
  byte-range locks when the owning handle closes, including process exit), so a
  crashed writer can never leave a stale lock behind.
* **POSIX** — ``fcntl.flock(LOCK_EX | LOCK_NB)`` polled until the deadline;
  also released by the kernel on process exit.

The lock lives in a sidecar file (``<document>.lock``) so it never touches the
JSON document itself and does not interfere with the atomic replace of the
document.  Acquisition is bounded by ``timeout`` (raise
:class:`LockTimeoutError`) and always released on an exception inside the
context.  A thread that already holds the lock may re-enter it: byte-range locks
are per handle, so a second handle would block against ourselves; the module
tracks a per-thread depth and the nested scope simply shares the outer lock.
Other threads in the same process serialize on a process-local ``RLock`` table,
and other processes serialize on the OS primitive.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

__all__ = [
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "LOCK_SUFFIX",
    "LockTimeoutError",
    "advisory_lock",
    "lock_path_for",
]

#: Default wait before a competing holder is reported as an error.
DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0
#: Sidecar suffix; the JSON document itself is never locked.
LOCK_SUFFIX = ".lock"
#: Poll cadence while waiting for the OS primitive.
DEFAULT_POLL_INTERVAL = 0.02


class LockTimeoutError(TimeoutError):
    """The advisory lock could not be acquired within the caller's deadline."""


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_DEPTHS = threading.local()


def _thread_depths() -> dict[str, int]:
    depths = getattr(_THREAD_DEPTHS, "paths", None)
    if depths is None:
        depths = {}
        _THREAD_DEPTHS.paths = depths
    return depths


def _thread_lock_for(key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.RLock())


def lock_path_for(target: str | os.PathLike[str]) -> Path:
    """Sidecar path holding the advisory lock for *target*."""
    path = Path(target)
    return path.with_name(path.name + LOCK_SUFFIX)


def _open_lock_file(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    try:
        # msvcrt byte locks are relative to the file position and need a byte to
        # exist at that offset; POSIX flock ignores content but the byte keeps
        # both platforms on the same file size.
        if os.fstat(descriptor).st_size < 1:
            os.write(descriptor, b"\0")
            os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _acquire_os_lock(
    descriptor: int,
    path: Path,
    *,
    timeout: float | None,
    poll_interval: float,
) -> None:
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    last_error: BaseException | None = None
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            # Windows reports a held byte range as EACCES/EDEADLOCK; POSIX as
            # EACCES/EAGAIN.  Every other OSError is a real access problem: it
            # would spin until the deadline, then surface with the same message,
            # so keep polling but remember the cause.
            last_error = exc
        if deadline is not None and time.monotonic() >= deadline:
            raise LockTimeoutError(
                f"could not acquire advisory lock {path} within {timeout:g}s"
            ) from last_error
        time.sleep(poll_interval)


def _release_os_lock(descriptor: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
    except OSError:
        # The descriptor is closed right after this call, which also releases
        # the kernel lock; a failed explicit unlock is not actionable.
        pass


@contextmanager
def advisory_lock(
    target: str | os.PathLike[str],
    *,
    timeout: float | None = DEFAULT_LOCK_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    path: str | os.PathLike[str] | None = None,
) -> Iterator[Path]:
    """Hold an exclusive cross-process lock for *target*.

    ``target`` is the state document; the lock file is ``<target>.lock`` unless
    an explicit ``path`` is given.  ``timeout=None`` waits indefinitely; every
    other value raises :class:`LockTimeoutError` once the deadline passes.
    The lock is released on normal exit and on any exception raised inside the
    ``with`` block.
    """
    lock_path = Path(path) if path is not None else lock_path_for(target)
    key = os.path.normcase(os.path.abspath(lock_path))
    depths = _thread_depths()
    if depths.get(key, 0) > 0:
        # This thread already holds the exclusive lock, and the OS byte-range
        # primitive is per handle, so a second handle would block against
        # ourselves. Exclusivity is already ours for the whole outer scope.
        depths[key] += 1
        try:
            yield lock_path
        finally:
            depths[key] -= 1
        return
    reentrant = _thread_lock_for(key)
    if timeout is None:
        acquired = reentrant.acquire()
    else:
        acquired = reentrant.acquire(timeout=max(0.0, float(timeout)))
    if not acquired:
        raise LockTimeoutError(
            f"could not acquire advisory lock {lock_path} within {timeout:g}s"
        )
    depths[key] = 1
    try:
        descriptor = _open_lock_file(lock_path)
        try:
            _acquire_os_lock(
                descriptor,
                lock_path,
                timeout=timeout,
                poll_interval=max(0.001, float(poll_interval)),
            )
            try:
                yield lock_path
            finally:
                _release_os_lock(descriptor)
        finally:
            os.close(descriptor)
    finally:
        depths[key] = 0
        reentrant.release()

