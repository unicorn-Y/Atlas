"""Atomic file writes shared by Atlas components.

The write path is always *temp file in the destination directory -> fsync ->
``os.replace``*.  On Windows ``os.replace`` can fail with ``PermissionError``
(WinError 5 / WinError 32) when a virus scanner, indexer, or another process
still holds a handle on the destination or the temp file.  Those failures are
transient, so this module retries them five times with short exponential
backoff (10, 20, 40, 80, 160 ms) before re-raising the original error.

Everything here is standard-library only and has no import-time side effects.
``sleep`` is injectable so tests can verify the retry timing without waiting.
"""

from __future__ import annotations

import errno
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeAlias

PathLike: TypeAlias = str | os.PathLike[str]

#: Delays *between* attempts.  One initial attempt + five retries = six calls.
RETRY_DELAYS: tuple[float, ...] = (0.010, 0.020, 0.040, 0.080, 0.160)

#: Number of retries after the first failed ``os.replace``.
MAX_RETRIES = len(RETRY_DELAYS)

#: Windows error codes for sharing / lock violations on rename.
_RETRYABLE_WINERRORS = frozenset({5, 32})
_RETRYABLE_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_WINDOWS = os.name == "nt"

__all__ = [
    "MAX_RETRIES",
    "RETRY_DELAYS",
    "atomic_replace",
    "atomic_write_bytes",
    "atomic_write_text",
    "fsync_directory",
    "is_transient_permission_error",
    "retry_replace",
]


def is_transient_permission_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a retryable Windows sharing violation.

    WinError 5 (access denied) and WinError 32 (file in use) cover the
    scanner/handle races.  A bare ``EACCES``/``EPERM`` ``PermissionError`` is
    treated as transient only on Windows, so POSIX permission mistakes stay
    loud and immediate.
    """
    if not isinstance(exc, PermissionError):
        return False
    if getattr(exc, "winerror", None) in _RETRYABLE_WINERRORS:
        return True
    return _WINDOWS and exc.errno in _RETRYABLE_ERRNOS


def retry_replace(
    operation: Callable[[], None],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Run ``operation`` with the standard Windows rename retry policy.

    ``operation`` is normally ``lambda: os.replace(source, destination)``.  It
    is called once immediately and up to :data:`MAX_RETRIES` more times.  The
    final ``PermissionError`` is re-raised unchanged.
    """
    for attempt in range(MAX_RETRIES + 1):
        try:
            operation()
            return
        except PermissionError as exc:
            if attempt >= MAX_RETRIES or not is_transient_permission_error(exc):
                raise
            sleep(RETRY_DELAYS[attempt])


def atomic_replace(
    source: PathLike,
    destination: PathLike,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Replace ``destination`` with ``source`` atomically, with retries."""
    source_path = os.fspath(source)
    destination_path = os.fspath(destination)
    retry_replace(
        lambda: os.replace(source_path, destination_path),
        sleep=sleep,
    )


def fsync_directory(directory: PathLike) -> None:
    """Best-effort parent-directory fsync so the rename itself is durable.

    Windows has no equivalent that works for directories; this is a no-op
    there.  POSIX errors are swallowed because the rename already committed.
    """
    if os.name == "nt":
        return
    descriptor = -1
    try:
        descriptor = os.open(os.fspath(directory), os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass


def atomic_write_bytes(
    filename: PathLike,
    payload: bytes,
    *,
    mode: int | None = 0o600,
    create_parents: bool = False,
    fsync: bool = True,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically replace ``filename`` with ``payload``.

    The temp file is created with ``mkstemp`` (``O_CREAT|O_EXCL``, unpredictable
    name) in the destination directory, narrowed to ``mode`` before the rename,
    flushed and fsync-ed.  On any failure the temp file is removed and the
    previous destination is left untouched.
    """
    path = Path(filename)
    directory = path.parent
    if create_parents:
        directory.mkdir(parents=True, exist_ok=True)
    descriptor = -1
    temp_name: str | None = None
    try:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(directory),
        )
        if mode is not None:
            # fchmod is POSIX-only; fall back to chmod on the temp path.
            try:
                os.fchmod(descriptor, mode)
            except (AttributeError, OSError):
                try:
                    os.chmod(temp_name, mode)
                except OSError:
                    pass
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            descriptor = -1
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        atomic_replace(temp_name, path, sleep=sleep)
        temp_name = None
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    if fsync:
        fsync_directory(directory)


def atomic_write_text(
    filename: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
    mode: int | None = 0o600,
    create_parents: bool = False,
    fsync: bool = True,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Text counterpart of :func:`atomic_write_bytes` (UTF-8 by default)."""
    atomic_write_bytes(
        filename,
        text.encode(encoding, errors),
        mode=mode,
        create_parents=create_parents,
        fsync=fsync,
        sleep=sleep,
    )