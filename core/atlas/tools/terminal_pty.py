"""Interactive terminal sessions for the UI, with an honest PTY story.

The desktop terminal needs four things a plain subprocess cannot give it:
a writable stdin, a resizable viewport, output that survives a dropped
connection, and a termination that cannot leave grandchildren behind.

How this module answers them:

* **Real PTY where the host provides one.** Windows uses ``pywinpty``
  (``winpty.PtyProcess``); POSIX uses the stdlib ``pty`` module.  The session
  summary always reports which backend actually ran (``pty_backend``).
* **Never a fake PTY.** When no PTY provider exists the session still works
  over pipes, but it says so (``mode="pipe"`` plus a ``limitation`` string).
  Programs that require a console (an interactive PowerShell prompt, progress
  bars) degrade; they are not emulated.
* **Reconnect buffering.** Output is appended to a bounded, offset-addressed
  character ring.  A client reconnects with the last offset it saw and gets
  the delta; if it fell outside the ring the reply carries ``reset=True`` and
  the oldest retained text instead of silently skipping.
* **Whole-tree termination.** ``kill_process_tree`` (the same helper the Job
  engine uses) is applied to the session's root pid after snapshotting the
  live descendant set, and on Windows a kill-on-close Job Object is assigned
  when the host allows it.  ``terminate()`` returns the pids that were still
  alive afterwards (normally empty), so the caller can assert zero orphans
  instead of trusting the kill call.

The manager has no module-level process registry: one manager owns its
sessions and must be shut down (``close_all``) by the application lifespan.
"""

from __future__ import annotations

import asyncio
import atexit
import codecs
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from atlas.engine.agent.deadline import kill_process_tree

log = structlog.get_logger(__name__)

#: Retained output per session (characters).  A terminal that produced more
#: than this keeps the newest window and reports what it dropped.
DEFAULT_OUTPUT_LIMIT = 512 * 1024
#: Largest single write accepted from a client.
MAX_INPUT_CHARS = 64 * 1024
#: Sessions one manager will keep alive at once.
DEFAULT_MAX_SESSIONS = 32
#: Longest a ``read`` call will wait for new output.
MAX_WAIT_MS = 5_000
#: How long termination waits for the tree to disappear before reporting.
TERMINATION_GRACE_SECONDS = 5.0

_PIPE_LIMITATION = (
    "No PTY provider on this host: the session runs over pipes. Console-aware "
    "programs (interactive prompts, progress bars, colour-by-tty) will not "
    "behave as they do in a real terminal; process-tree cleanup is unaffected."
)

_SSH_LIMITATION = (
    "SSH terminal: the local OpenSSH client is attached to the remote workspace "
    "and changes directory there before starting a POSIX login shell. Remote "
    "Windows hosts and non-POSIX login shells are not supported by this transport."
)


class TerminalPtyError(RuntimeError):
    """Base error for the terminal bridge."""


class TerminalPtySessionNotFoundError(TerminalPtyError):
    """The requested session id is unknown or already removed."""


class TerminalPtySessionClosedError(TerminalPtyError):
    """The session exists but the child is no longer running."""


class TerminalPtyLimitError(TerminalPtyError):
    """The manager is at its session cap."""


def pty_capability() -> dict[str, Any]:
    """Report what this host can actually do, without spawning anything."""
    if os.name == "nt":
        try:
            import winpty  # noqa: F401

            return {"mode": "pty", "backend": "winpty", "available": True}
        except ImportError:
            return {
                "mode": "pipe", "backend": "pipe", "available": False,
                "reason": "pywinpty is not installed",
            }
    try:
        import pty as _pty  # noqa: F401
        import termios  # noqa: F401

        return {"mode": "pty", "backend": "posix-pty", "available": True}
    except ImportError:
        return {
            "mode": "pipe", "backend": "pipe", "available": False,
            "reason": "pty/termios are unavailable",
        }


def resolve_shell(shell: str | None) -> tuple[str, list[str]]:
    """Map a shell preset to argv; only presets are accepted (never raw argv)."""
    name = (shell or "powershell").strip().lower()
    if name in {"powershell", "pwsh"}:
        executable = shutil.which("pwsh.exe") or shutil.which("pwsh")
        if not executable:
            executable = shutil.which("powershell.exe") or shutil.which("powershell")
        if not executable:
            raise TerminalPtyError("PowerShell is not installed on this host.")
        return "powershell", [executable, "-NoLogo", "-NoProfile", "-NoExit"]
    if name in {"cmd", "command prompt"}:
        executable = shutil.which("cmd.exe") or shutil.which("cmd")
        if not executable:
            raise TerminalPtyError("cmd.exe is not installed on this host.")
        return "cmd", [executable]
    if name in {"bash", "sh"}:
        executable = shutil.which("bash") or shutil.which("sh")
        if not executable:
            raise TerminalPtyError(f"{name} is not installed on this host.")
        return name, [executable, "-i"]
    raise TerminalPtyError(f"Unsupported terminal shell preset: {shell!r}")


def _child_env() -> dict[str, str]:
    from atlas.engine.tools.child_process_env import child_process_env

    return child_process_env(strict_inheritance=True)


def _valid_cwd(cwd: str) -> Path:
    if not isinstance(cwd, str) or not cwd.strip():
        raise TerminalPtyError("cwd is required")
    path = Path(os.path.expandvars(os.path.expanduser(cwd.strip()))).resolve()
    if not path.is_dir():
        raise TerminalPtyError(f"cwd is not an existing directory: {path}")
    return path


def resolve_ssh_target(workspace: str) -> dict[str, Any]:
    """Resolve an ``ssh://`` workspace into a remote terminal target.

    Only lexical validation happens here; no SSH connection is opened.  The
    helper lives on the shared SSH manager so the path rules stay in one place.
    """
    if not isinstance(workspace, str) or not workspace.strip().startswith("ssh://"):
        raise TerminalPtyError("SSH workspace URI is required")
    try:
        from atlas.ssh import ssh_workspaces

        target = ssh_workspaces.terminal_cwd(workspace.strip())
    except (ValueError, TypeError, KeyError, RuntimeError, OSError, ImportError) as exc:
        raise TerminalPtyError(f"Invalid SSH workspace: {exc}") from exc
    host = str(target.get("host") or "")
    remote_cwd = str(target.get("cwd") or "")
    command = str(target.get("command") or "")
    if not host or not command or not remote_cwd.startswith("/"):
        raise TerminalPtyError("SSH workspace did not resolve to a remote directory")
    return {
        "host": host,
        "cwd": remote_cwd,
        "workspace": str(target.get("workspace") or f"ssh://{host}{remote_cwd}"),
        "command": command,
        "shell": str(target.get("shell") or "posix"),
        "limitation": _SSH_LIMITATION,
    }


def ssh_terminal_argv(target: dict[str, Any], *, ssh_executable: str | None = None) -> list[str]:
    """Build the local OpenSSH invocation that starts the remote login shell.

    ``-tt`` forces remote PTY allocation even when our own stdin is a pipe.
    The host alias is validated by :meth:`SSHWorkspaceManager.terminal_cwd`;
    the command is passed as one argv element so the local shell never parses it.
    """
    executable = ssh_executable or shutil.which("ssh") or shutil.which("ssh.exe")
    if not executable:
        raise TerminalPtyError(
            "OpenSSH client (ssh) was not found; install OpenSSH to use a remote workspace terminal."
        )
    host = str(target.get("host") or "")
    command = str(target.get("command") or "")
    if not host or not command:
        raise TerminalPtyError("SSH terminal target is missing its host or remote command")
    return [executable, "-tt", host, command]


def _local_spawn_cwd() -> Path:
    """Local directory the SSH client itself starts in (never the remote path)."""
    home = Path(os.path.expanduser("~")).resolve()
    return home if home.is_dir() else Path.cwd()


def _snapshot_tree(pid: int | None) -> list[int]:
    """Root plus descendants as of now, before any kill is attempted."""
    if not pid:
        return []
    pids = [int(pid)]
    try:
        import psutil

        process = psutil.Process(int(pid))
        pids.extend(child.pid for child in process.children(recursive=True))
    except (ImportError, OSError, psutil.Error):  # psutil discovery is best-effort
        pass
    return pids


def _alive_pids(pids: list[int]) -> list[int]:
    if not pids:
        return []
    alive: list[int] = []
    try:
        import psutil

        for pid in pids:
            try:
                if psutil.Process(pid).is_running():
                    alive.append(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except ImportError:
        for pid in pids:
            try:
                os.kill(pid, 0)
                alive.append(pid)
            except OSError:
                continue
    return alive


@dataclass
class _OutputRing:
    """Character-addressed bounded buffer; offsets are absolute since spawn."""

    limit: int
    _chunks: list[str] = field(default_factory=list)
    _start: int = 0  # absolute offset of _chunks[0]
    _total: int = 0

    @property
    def total(self) -> int:
        return self._total

    @property
    def earliest(self) -> int:
        return self._start

    @property
    def dropped(self) -> int:
        return self._start

    def append(self, text: str) -> None:
        if not text:
            return
        self._chunks.append(text)
        self._total += len(text)
        while self._total - self._start > self.limit and self._chunks:
            overflow = self._total - self._start - self.limit
            first = self._chunks[0]
            if len(first) <= overflow:
                self._chunks.pop(0)
                self._start += len(first)
            else:
                # Trim inside an oversized chunk instead of dropping it whole.
                self._chunks[0] = first[overflow:]
                self._start += overflow

    def read(self, after: int, limit: int = 256 * 1024) -> tuple[str, int, bool]:
        """Return (text, next_offset, reset).  ``reset`` means `after` was lost."""
        reset = after < self._start
        start = self._start if reset else min(after, self._total)
        remaining = start - self._start
        parts: list[str] = []
        take = 0
        for chunk in self._chunks:
            length = len(chunk)
            if remaining >= length:
                remaining -= length
                continue
            piece = chunk[remaining:] if remaining else chunk
            remaining = 0
            if take + len(piece) > limit:
                piece = piece[: max(0, limit - take)]
            if piece:
                parts.append(piece)
                take += len(piece)
            if take >= limit:
                break
        return "".join(parts), start + take, reset


class TerminalPtySession:
    """One live terminal child plus its reconnect buffer."""

    def __init__(
        self,
        session_id: str,
        *,
        manager: TerminalPtyManager,
        cwd: Path,
        shell: str,
        argv: list[str],
        mode: str,
        backend: str,
        cols: int,
        rows: int,
        output_limit: int,
        remote: dict[str, Any] | None = None,
    ) -> None:
        self.session_id = session_id
        self._manager = manager
        self.local_cwd = str(cwd)
        self.remote = dict(remote) if remote else None
        self.cwd = str(remote.get("workspace")) if remote else str(cwd)
        self.shell = shell
        self.argv = list(argv)
        self.mode = mode
        self.pty_backend = backend
        self.cols = cols
        self.rows = rows
        self.pid: int | None = None
        self.exit_code: int | None = None
        self.state = "starting"
        self.started_at = time.time()
        self.started_monotonic = time.monotonic()
        self._ring = _OutputRing(limit=output_limit)
        self._lock = threading.Lock()
        self._loop = asyncio.get_running_loop()
        self._changed = asyncio.Event()
        self._eof = threading.Event()
        self._terminated = False
        self._pty: Any = None  # winpty.PtyProcess | posix master fd holder
        self._proc: subprocess.Popen[bytes] | None = None
        self._job: Any = None
        self._reader: threading.Thread | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Spawn the child.  Runs on a worker thread (PTY spawn blocks)."""
        self.state = "running"
        try:
            if self.mode == "pty":
                self._spawn_pty()
            else:
                self._spawn_pipe()
        except Exception:
            self.state = "failed"
            raise
        self._reader = threading.Thread(
            target=self._read_loop, name=f"atlas-pty-read-{self.session_id}",
            daemon=True,
        )
        self._reader.start()

    def _spawn_pipe(self) -> None:
        creationflags = 0
        if os.name == "nt":
            creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        self._proc = subprocess.Popen(
            self.argv,
            cwd=self.local_cwd,
            env=_child_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=creationflags,
            start_new_session=os.name != "nt",
        )
        self.pid = self._proc.pid
        self._assign_job()

    def _spawn_pty(self) -> None:
        if os.name == "nt":
            from winpty import PtyProcess

            self._pty = PtyProcess.spawn(
                self.argv, cwd=self.local_cwd, env=_child_env(),
                dimensions=(self.rows, self.cols),
            )
            self.pid = int(self._pty.pid)
            self._assign_job()
            return
        import fcntl
        import pty as pty_module
        import struct
        import termios

        master_fd, slave_fd = pty_module.openpty()
        try:
            fcntl.ioctl(
                master_fd, termios.TIOCSWINSZ,
                struct.pack("HHHH", self.rows, self.cols, 0, 0),
            )
            self._proc = subprocess.Popen(
                self.argv,
                cwd=self.local_cwd,
                env=_child_env(),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                bufsize=0,
                start_new_session=True,
            )
        finally:
            os.close(slave_fd)
        self._pty = master_fd
        self.pid = self._proc.pid

    def _assign_job(self) -> None:
        """Kill-on-close Job Object, best effort; the tree kill does not rely on it."""
        if os.name != "nt" or not self.pid:
            return
        try:
            from atlas.windows_job_sandbox import WindowsJob

            self._job = WindowsJob(name=f"atlas-terminal-{self.session_id}")
            self._job.assign(self.pid)
        except (
            ImportError, AttributeError, TypeError, ValueError, RuntimeError, OSError,
        ) as exc:  # containment is best effort here
            self._job = None
            log.debug("terminal_pty.job_assign_skipped", session=self.session_id, error=str(exc))

    def _read_loop(self) -> None:
        try:
            while True:
                chunk = self._read_chunk()
                if chunk is None:
                    break
                if chunk:
                    with self._lock:
                        self._ring.append(chunk)
                    self._notify()
        finally:
            self._eof.set()
            if self._proc is not None:
                try:
                    self.exit_code = self._proc.wait(timeout=1.0)
                except (subprocess.SubprocessError, OSError, ValueError):  # exit code is informative only
                    pass
            elif self._pty is not None and hasattr(self._pty, "exitstatus"):
                try:
                    self.exit_code = self._pty.exitstatus
                except (AttributeError, OSError, RuntimeError, ValueError):
                    pass
            if not self._terminated:
                self.state = "exited"
            self._notify()

    def _read_chunk(self) -> str | None:
        try:
            if os.name == "nt" and self.mode == "pty":
                data = self._pty.read(4096)
                if not data:
                    return None
                return str(data)
            if self.mode == "pty":
                data = os.read(int(self._pty), 65536)
            else:
                assert self._proc is not None and self._proc.stdout is not None
                data = self._proc.stdout.read(65536)
            if not data:
                return self._decoder.decode(b"", final=True) or None
            return self._decoder.decode(data)
        except (EOFError, OSError, RuntimeError, ValueError):
            return None

    def _notify(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._changed.set)
        except RuntimeError:
            pass  # loop already closed; nobody is waiting

    def _write_blocking(self, data: str) -> None:
        if self.mode == "pty":
            if os.name == "nt":
                self._pty.write(data)
            else:
                os.write(int(self._pty), data.encode("utf-8", errors="replace"))
            return
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(data.encode("utf-8", errors="replace"))
        self._proc.stdin.flush()

    # -- public operations --------------------------------------------------

    def summary(self) -> dict[str, Any]:
        with self._lock:
            total = self._ring.total
            dropped = self._ring.dropped
        limitations = []
        if self.remote is not None:
            limitations.append(str(self.remote.get("limitation") or _SSH_LIMITATION))
        if self.mode != "pty":
            limitations.append(_PIPE_LIMITATION)
        payload = {
            "id": self.session_id,
            "cwd": self.cwd,
            "shell": self.shell,
            "argv": self.argv,
            "pid": self.pid,
            "state": self.state,
            "exit_code": self.exit_code,
            "mode": self.mode,
            "pty_backend": self.pty_backend,
            "is_pty": self.mode == "pty",
            "limitation": " ".join(limitations) if limitations else None,
            "cols": self.cols,
            "rows": self.rows,
            "started_at": self.started_at,
            "uptime_seconds": round(time.monotonic() - self.started_monotonic, 3),
            "output_offset": total,
            "earliest_offset": self._ring.earliest,
            "dropped_chars": dropped,
            "job_attached": self._job is not None,
            "remote": self.remote is not None,
        }
        if self.remote is not None:
            payload.update({
                "host": str(self.remote.get("host") or ""),
                "remote_cwd": str(self.remote.get("cwd") or ""),
                "local_cwd": self.local_cwd,
            })
        return payload

    async def write(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, str):
            raise TerminalPtyError("input data must be text")
        if len(data) > MAX_INPUT_CHARS:
            raise TerminalPtyError(f"input exceeds {MAX_INPUT_CHARS} characters")
        if self.state != "running":
            raise TerminalPtySessionClosedError("terminal session has exited")
        try:
            await asyncio.to_thread(self._write_blocking, data)
        except (OSError, ValueError, EOFError) as exc:
            raise TerminalPtySessionClosedError(f"terminal input failed: {exc}") from exc
        return {"id": self.session_id, "written": len(data)}

    async def resize(self, cols: int, rows: int) -> dict[str, Any]:
        cols = max(1, min(int(cols), 1000))
        rows = max(1, min(int(rows), 500))
        self.cols, self.rows = cols, rows
        if self.mode != "pty" or self._pty is None or self.state != "running":
            return {**self.summary(), "resize_applied": False}
        try:
            await asyncio.to_thread(self._resize_blocking, cols, rows)
        except (OSError, AttributeError, RuntimeError, TypeError, ValueError) as exc:
            # A resize must not kill the session.
            log.debug("terminal_pty.resize_failed", session=self.session_id, error=str(exc))
            return {**self.summary(), "resize_applied": False}
        return {**self.summary(), "resize_applied": True}

    def _resize_blocking(self, cols: int, rows: int) -> None:
        if os.name == "nt":
            self._pty.setwinsize(rows, cols)
            return
        import fcntl
        import struct
        import termios

        fcntl.ioctl(
            int(self._pty), termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, cols, 0, 0),
        )

    async def read(self, after: int = 0, wait_ms: int = 0) -> dict[str, Any]:
        after = max(0, int(after))
        wait_ms = max(0, min(int(wait_ms), MAX_WAIT_MS))
        if wait_ms and self.state == "running":
            deadline = time.monotonic() + wait_ms / 1000
            while True:
                with self._lock:
                    has_new = self._ring.total > after
                if has_new or self.state != "running":
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.clear()
                try:
                    await asyncio.wait_for(self._changed.wait(), remaining)
                except TimeoutError:
                    break
        with self._lock:
            text, next_offset, reset = self._ring.read(after)
            total = self._ring.total
            earliest = self._ring.earliest
        return {
            "id": self.session_id,
            "data": text,
            "after": after,
            "next": next_offset,
            "total": total,
            "earliest": earliest,
            "reset": reset,
            "state": self.state,
            "exit_code": self.exit_code,
            "is_pty": self.mode == "pty",
        }

    async def terminate(self) -> dict[str, Any]:
        """Kill the root and every descendant; report any survivor by pid."""
        if self._terminated:
            return {
                "id": self.session_id, "closed": self.state != "running",
                "orphaned": [], "already_terminated": True,
            }
        self._terminated = True
        self.state = "terminating"
        pids = await asyncio.to_thread(_snapshot_tree, self.pid)
        if self._job is not None:
            try:
                await asyncio.to_thread(self._job.terminate)
            except (OSError, RuntimeError, TypeError, ValueError):
                pass
        killed = False
        if self.pid:
            try:
                killed = await asyncio.to_thread(kill_process_tree, self.pid)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError, ImportError):
                # The verification below is authoritative.
                killed = False
        # Close the PTY/provider handle so the reader thread cannot stay blocked.
        try:
            if os.name == "nt" and self.mode == "pty" and self._pty is not None:
                await asyncio.to_thread(self._pty.terminate, True)
            elif self.mode == "pty" and self._pty is not None and os.name != "nt":
                os.close(int(self._pty))
                self._pty = None
        except (OSError, AttributeError, RuntimeError, ValueError):
            pass
        if self._proc is not None:
            try:
                await asyncio.to_thread(self._proc.wait, 2.0)
            except (subprocess.SubprocessError, OSError, ValueError):
                try:
                    self._proc.kill()
                except (OSError, subprocess.SubprocessError):
                    pass
        deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
        alive = await asyncio.to_thread(_alive_pids, pids)
        while alive and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            alive = await asyncio.to_thread(_alive_pids, alive)
        if alive:
            # One more explicit pass over the survivors (they may have been
            # reparented, so pointing taskkill at the old root cannot find them).
            for pid in alive:
                try:
                    await asyncio.to_thread(kill_process_tree, pid)
                except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError, ImportError):
                    continue
            await asyncio.sleep(0.2)
            alive = await asyncio.to_thread(_alive_pids, alive)
        if self._job is not None:
            try:
                await asyncio.to_thread(self._job.close)
            except (OSError, RuntimeError, TypeError, ValueError):
                pass
            self._job = None
        self.state = "closed"
        self._notify()
        log.info(
            "terminal_pty.terminated", session=self.session_id, pid=self.pid,
            killed=bool(killed), orphaned=alive,
        )
        return {
            "id": self.session_id, "closed": True, "orphaned": alive,
            "killed": bool(killed), "mode": self.mode,
            "exit_code": self.exit_code,
        }


class TerminalPtyManager:
    """Owns terminal sessions for one FastAPI app instance."""

    def __init__(
        self,
        *,
        output_limit: int = DEFAULT_OUTPUT_LIMIT,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
    ) -> None:
        self.output_limit = output_limit
        self.max_sessions = max_sessions
        self._sessions: dict[str, TerminalPtySession] = {}
        self._lock = threading.Lock()
        self._capability = pty_capability()
        # Last-resort containment: if the app never calls close_all (a crash or
        # a router mounted without the lifecycle helper), interpreter exit still
        # reaps every session tree instead of leaving detached shells behind.
        atexit.register(self.terminate_all_blocking)

    def capability(self) -> dict[str, Any]:
        return dict(self._capability)

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [session.summary() for session in self._sessions.values()]

    def get(self, session_id: str) -> TerminalPtySession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise TerminalPtySessionNotFoundError(f"unknown terminal session: {session_id}")
        return session

    def summary(self, session_id: str) -> dict[str, Any]:
        return self.get(session_id).summary()

    async def create_session(
        self,
        *,
        cwd: str,
        shell: str | None = None,
        argv: list[str] | None = None,
        cols: int = 80,
        rows: int = 24,
        force_pipe: bool = False,
    ) -> dict[str, Any]:
        """Spawn a session.  ``argv`` is for in-process callers/tests only."""
        if len(self._sessions) >= self.max_sessions:
            raise TerminalPtyLimitError(
                f"terminal session limit reached ({self.max_sessions})"
            )
        raw_cwd = cwd if isinstance(cwd, str) else ""
        remote = resolve_ssh_target(raw_cwd) if raw_cwd.strip().startswith("ssh://") else None
        directory = _local_spawn_cwd() if remote else _valid_cwd(cwd)
        capability = self._capability
        mode = capability["mode"]
        backend = capability["backend"]
        if force_pipe or (os.name == "nt" and os.environ.get("ATLAS_TERMINAL_PTY") == "0"):
            mode, backend = "pipe", "pipe"
        if argv is not None:
            if not argv or not all(isinstance(item, str) and item for item in argv):
                raise TerminalPtyError("argv must be a non-empty list of strings")
            shell_name = "ssh" if remote else "custom"
            command = list(argv)
        elif remote is not None:
            shell_name = "ssh"
            command = ssh_terminal_argv(remote)
        else:
            shell_name, command = resolve_shell(shell)
        session = TerminalPtySession(
            f"term-{uuid.uuid4().hex[:16]}",
            manager=self,
            cwd=directory,
            shell=shell_name,
            argv=command,
            mode=mode,
            backend=backend,
            cols=max(1, min(int(cols), 1000)),
            rows=max(1, min(int(rows), 500)),
            output_limit=self.output_limit,
            remote=remote,
        )
        await asyncio.to_thread(session.start)
        with self._lock:
            self._sessions[session.session_id] = session
        log.info(
            "terminal_pty.started", session=session.session_id, pid=session.pid,
            mode=mode, backend=backend, cwd=session.cwd,
            remote=remote is not None,
        )
        return session.summary()

    async def read(self, session_id: str, after: int = 0, wait_ms: int = 0) -> dict[str, Any]:
        return await self.get(session_id).read(after, wait_ms)

    async def write(self, session_id: str, data: str) -> dict[str, Any]:
        return await self.get(session_id).write(data)

    async def resize(self, session_id: str, cols: int, rows: int) -> dict[str, Any]:
        return await self.get(session_id).resize(cols, rows)

    async def terminate(self, session_id: str) -> dict[str, Any]:
        session = self.get(session_id)
        result = await session.terminate()
        with self._lock:
            self._sessions.pop(session_id, None)
        return result

    async def close_all(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
        results = []
        for session in sessions:
            try:
                results.append(await session.terminate())
            except (
                OSError, RuntimeError, ValueError, TypeError, AttributeError,
                ImportError, subprocess.SubprocessError,
            ) as exc:  # shutdown continues
                log.warning(
                    "terminal_pty.shutdown_failed", session=session.session_id, error=str(exc)
                )
        with self._lock:
            self._sessions.clear()
        return results

    def terminate_all_blocking(self) -> list[int]:
        """Synchronous last-resort reap for ``atexit`` (no event loop needed)."""
        with self._lock:
            sessions = list(self._sessions.values())
        survivors: list[int] = []
        for session in sessions:
            if session._terminated:
                continue
            session._terminated = True
            pids = _snapshot_tree(session.pid)
            try:
                if session._job is not None:
                    session._job.terminate()
            except (OSError, RuntimeError, TypeError, ValueError):
                pass
            if session.pid:
                try:
                    kill_process_tree(session.pid)
                except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, TypeError, ImportError):
                    pass
            try:
                if os.name == "nt" and session.mode == "pty" and session._pty is not None:
                    session._pty.terminate(True)
                elif session.mode == "pty" and session._pty is not None and os.name != "nt":
                    os.close(int(session._pty))
                    session._pty = None
            except (OSError, AttributeError, RuntimeError, ValueError):
                pass
            if session._proc is not None:
                try:
                    session._proc.kill()
                except (OSError, subprocess.SubprocessError):
                    pass
            survivors.extend(_alive_pids(pids))
            try:
                if session._job is not None:
                    session._job.close()
            except (OSError, RuntimeError, TypeError, ValueError):
                pass
            session.state = "closed"
        if survivors:
            log.warning("terminal_pty.atexit_orphans", pids=survivors)
        return survivors


_default_manager: TerminalPtyManager | None = None


def get_default_manager() -> TerminalPtyManager:
    """Process-wide fallback for apps that do not own an instance yet."""
    global _default_manager
    if _default_manager is None:
        _default_manager = TerminalPtyManager()
    return _default_manager
