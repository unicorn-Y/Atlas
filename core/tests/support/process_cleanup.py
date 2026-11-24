"""Shared, never-raising teardown for tests that spawn a backend process.

The release-acceptance and e2e suites launch real ``uvicorn``/hub children on
ephemeral ports. A plain ``Popen.terminate()`` on Windows only ends the direct
child: any grandchildren it spawned (Atlas tool processes, terminal PTYs,
bundled Node) survive and keep their listening port. Worse, when the graceful
wait is interrupted by a failing assertion, the old fixtures skipped the
``kill`` fallback entirely and the process outlived pytest.

:func:`terminate_process_tree` makes every teardown path best-effort and
bounded: terminate, then ``taskkill /F /T`` (Windows) or ``kill`` when the
process does not exit in time, then explicitly end any surviving descendants
snapshotted before the parent died, and finally close the redirected log
handles so the temp directory can be removed.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any, IO

__all__ = ["terminate_process_tree"]


def _taskkill_tree(pid: int) -> bool:
    """Kill PID and every descendant; False on non-Windows or failure."""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(int(pid))],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _snapshot_children(pid: Any) -> list[Any]:
    if not isinstance(pid, int) or isinstance(pid, bool):
        # Test doubles (unittest.mock) expose a non-integer pid; there is no
        # real tree to snapshot, and psutil.Process(Mock) would raise TypeError.
        return []
    try:
        import psutil
    except ImportError:
        return []
    try:
        return psutil.Process(pid).children(recursive=True)
    except (psutil.Error, OSError):
        return []


def _end_descendants(children: list[Any], timeout: float = 3.0) -> None:
    """Terminate, then kill, any snapshotted descendant that is still running."""
    if not children:
        return
    try:
        import psutil
    except ImportError:
        return
    alive: list[Any] = []
    for child in reversed(children):
        try:
            child.terminate()
        except (psutil.Error, OSError):
            continue
    try:
        _, alive = psutil.wait_procs(children, timeout=timeout)
    except (psutil.Error, OSError):
        alive = children
    for child in alive:
        try:
            child.kill()
        except (psutil.Error, OSError):
            pass
    try:
        psutil.wait_procs(alive, timeout=timeout)
    except (psutil.Error, OSError):
        pass


def _close_stream(stream: IO[Any] | None) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except (OSError, ValueError):
        pass


def terminate_process_tree(
    process: Any,
    *,
    log_stream: IO[Any] | None = None,
    timeout: float = 3.0,
) -> None:
    """End *process* and its tree without ever raising from test teardown.

    ``timeout`` is the graceful window; the taskbook's short 3s default keeps a
    hung backend from delaying the whole shard. ``log_stream`` (and the
    process's own stdout/stderr pipes, when present) is closed last so the
    caller's ``finally`` block is the only thing that can fail — and it cannot.
    """
    if process is None:
        _close_stream(log_stream)
        return
    children = _snapshot_children(process.pid) if process.poll() is None else []
    try:
        if process.poll() is None:
            if os.name == "nt" and children:
                # A tree exists: taskkill /T is the only primitive that catches
                # grandchildren atomically. `terminate()` would orphan them.
                _taskkill_tree(process.pid)
            else:
                process.terminate()
            try:
                process.wait(timeout=max(0.1, float(timeout)))
            except subprocess.TimeoutExpired:
                if os.name == "nt" and _taskkill_tree(process.pid):
                    pass
                else:
                    try:
                        process.kill()
                    except OSError:
                        pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        # The parent may have exited while its descendants kept the port. Kill
        # the snapshot regardless of how the parent died.
        _end_descendants(children)
    finally:
        _close_stream(getattr(process, "stdout", None))
        _close_stream(getattr(process, "stderr", None))
        _close_stream(log_stream)