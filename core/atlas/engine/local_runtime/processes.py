"""Spawn/stop one managed llama.cpp server process.

Discipline learned the hard way on real hardware:

* never a shell — argv is a list, so spaced user paths survive and nothing in a
  model path is interpreted;
* ``stdin=DEVNULL`` and stdout/stderr appended to a log file inside the isolated
  data root (the only place a managed server may write);
* Windows ``CREATE_NO_WINDOW`` so a background server never flashes a console;
* credential-derived environment variables are stripped by
  :meth:`LocalRuntimePaths.child_env`, and the spawn line written to the log
  masks secret-shaped flags (``--api-key`` and friends);
* :meth:`ManagedProcess.stop` is idempotent and escalates terminate → kill, so a
  restart never leaves a zombie or a half-open port behind.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .data_root import LocalRuntimePaths

# Flags whose following value (or ``--flag=value`` tail) must not reach disk.
_SECRET_FLAGS = frozenset({
    "--api-key",
    "--api-key-file",
    "--token",
    "--password",
    "--secret",
    "--hf-token",
    "--auth-token",
})
_MASK = "***"


class ProcessStartError(RuntimeError):
    """The OS refused to start the managed process."""


def mask_argv(argv: Sequence[Any]) -> list[str]:
    """``argv`` as strings with secret values replaced by ``***``."""
    masked: list[str] = []
    hide_next = False
    for raw in argv:
        arg = str(raw)
        if hide_next:
            masked.append(_MASK)
            hide_next = False
            continue
        if arg in _SECRET_FLAGS:
            masked.append(arg)
            hide_next = True
            continue
        replaced = False
        for flag in _SECRET_FLAGS:
            prefix = f"{flag}="
            if arg.startswith(prefix):
                masked.append(f"{flag}={_MASK}")
                replaced = True
                break
        if not replaced:
            masked.append(arg)
    return masked


def port_is_open(port: int, host: str = "127.0.0.1", timeout_s: float = 0.25) -> bool:
    """True when something accepts TCP connections on the loopback *port*."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


class ManagedProcess:
    """One spawned process plus the log handle that feeds its stdout/stderr."""

    def __init__(self, popen: subprocess.Popen[Any], argv: Sequence[str], log_path: Path,
                 log_handle: Any):
        self._popen = popen
        self.argv = [str(item) for item in argv]
        self.log_path = Path(log_path)
        self._log_handle = log_handle
        self._lock = threading.RLock()
        self._stopped = False

    @property
    def pid(self) -> int:
        return int(self._popen.pid)

    def poll(self) -> int | None:
        """Exit code when the process has exited, else ``None`` (never raises)."""
        try:
            return self._popen.poll()
        except OSError:
            return -1

    @property
    def exit_code(self) -> int | None:
        return self.poll()

    def running(self) -> bool:
        return self.poll() is None

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            return self._popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    @staticmethod
    def _children(pid: int) -> list[Any]:
        try:
            import psutil  # type: ignore[import-not-found]

            return psutil.Process(pid).children(recursive=True)
        except Exception:  # noqa: BLE001 - psutil absent or the process already vanished
            return []

    def stop(self, grace_s: float = 8.0, kill_grace_s: float = 5.0) -> int | None:
        """Terminate → wait → kill. Safe to call twice; returns the final exit code."""
        with self._lock:
            if self._stopped:
                return self.poll()
            self._stopped = True
            popen = self._popen
            if popen.poll() is None:
                # Enumerate children first (the parent must be alive to walk them):
                # a llama.cpp router can hold multi-GB model children.
                children = self._children(popen.pid)
                for child in children:
                    try:
                        child.terminate()
                    except Exception:  # noqa: BLE001, S110 - best-effort tree cleanup
                        pass
                try:
                    popen.terminate()
                except OSError:
                    pass
                try:
                    popen.wait(timeout=grace_s)
                except subprocess.TimeoutExpired:
                    try:
                        popen.kill()
                    except OSError:
                        pass
                    try:
                        popen.wait(timeout=kill_grace_s)
                    except subprocess.TimeoutExpired:
                        pass
                for child in children:
                    try:
                        if child.is_running():
                            child.kill()
                    except Exception:  # noqa: BLE001, S110 - best-effort tree cleanup
                        pass
            self._close_log()
            return self.poll()

    def log_tail_text(self, limit: int = 8192) -> str:
        """Best-effort tail of the isolated log (already masked/credential-free)."""
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - limit))
                return handle.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _close_log(self) -> None:
        handle, self._log_handle = self._log_handle, None
        if handle is not None:
            try:
                handle.close()
            except Exception:  # noqa: BLE001, S110 - the fd may already be closed
                pass

    def __del__(self) -> None:  # pragma: no cover - interpreter shutdown is best-effort
        try:
            self._close_log()
        except Exception:  # noqa: BLE001, S110 - interpreter shutdown is best-effort
            pass


class ProcessRunner:
    """Creates :class:`ManagedProcess` instances. Tests inject a subclass that
    substitutes the validated binary with a real Python script."""

    def __init__(self, paths: LocalRuntimePaths | None = None):
        self.paths = paths

    def _paths(self) -> LocalRuntimePaths:
        if self.paths is None:
            self.paths = LocalRuntimePaths.resolve()
        return self.paths

    def spawn(
        self,
        argv: Sequence[Any],
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        log_path: str | os.PathLike[str] | None = None,
    ) -> ManagedProcess:
        log_file = Path(log_path) if log_path is not None else self._paths().log_path()
        log_file.parent.mkdir(parents=True, exist_ok=True)
        command = [str(item) for item in argv]
        if not command:
            raise ProcessStartError("缺少要启动的命令。")
        try:
            handle = open(log_file, "a", encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ProcessStartError(f"无法打开隔离日志 {log_file}：{exc}") from exc
        try:
            handle.write(f"\n# spawn: {mask_argv(command)}\n")
            handle.flush()
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            popen = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                cwd=str(cwd) if cwd is not None else None,
                env=dict(env) if env is not None else None,
                shell=False,
                close_fds=True,
                creationflags=flags,
            )
        except (OSError, ValueError) as exc:
            handle.close()
            raise ProcessStartError(f"无法启动进程 {command[0]!r}：{exc}") from exc
        except BaseException:
            handle.close()
            raise
        return ManagedProcess(popen, command, log_file, handle)


def current_platform_flags() -> int:
    """The creation flags :class:`ProcessRunner` uses on this platform."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
