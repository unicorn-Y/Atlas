"""Persistent stateful shell sessions (W9-5 part 1).

A manager keeps one long-lived subprocess per ``(session_key, shell_kind)`` pair.
Every command is framed by a fresh random sentinel line written after it, so the
manager can report that command's stdout, stderr, exit status and working
directory while the shell keeps its own state (cwd, exported variables, defined
functions) between calls.

The transport is deliberately line oriented rather than PTY based: it is enough
for tool-driven execution, it keeps stdout and stderr on separate pipes, and it
behaves the same for Git bash and PowerShell on Windows.  A command that exceeds
its timeout takes the whole process tree down and is reported as
``timed_out=True`` with ``exit_code=-1``; the next command transparently starts
a fresh shell for that session key.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

logger = logging.getLogger(__name__)

_SUPPORTED_SHELL_KINDS = ("bash", "pwsh")
_GIT_BASH_FALLBACK = r"C:\Program Files\Git\bin\bash.exe"
_SENTINEL_PREFIX = "__atlas_sentinel_"
_EXEC_ATTEMPTS = 3
_PUMP_CHUNK = 65536
_STDERR_DRAIN_SECONDS = 0.25
_DEATH_DRAIN_SECONDS = 0.5
_READER_JOIN_SECONDS = 0.5
_TERMINATE_GRACE_SECONDS = 1.0
_WINDOWS_DRIVE_PATH = re.compile(r"^/([A-Za-z])/(.*)$")

# PowerShell needs the loop supplied as the -Command argument: ``-Command -``
# reads stdin to EOF before it executes anything (verified empirically on 7.x),
# which would defeat a request/response protocol.  The loop below is that
# bootstrap.  Commands arrive as base64 so multi-line payloads and any quoting
# characters survive the pipe unchanged.  The script uses no double quotes on
# purpose: subprocess quotes the argv element for Windows and would otherwise
# have to escape PowerShell's own quoting rules.
_PWSH_BOOTSTRAP = (
    "try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }; "
    "if ($null -ne (Get-Variable PSStyle -ErrorAction SilentlyContinue)) "
    "{ $PSStyle.OutputRendering = 'PlainText' }; "
    "$ProgressPreference = 'SilentlyContinue'; "
    "while ($true) { $line = [Console]::In.ReadLine(); "
    "if ($null -eq $line) { break }; if ($line.Length -eq 0) { continue }; "
    "$cmd = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)); "
    "try { Invoke-Expression $cmd } "
    "catch { [Console]::Error.WriteLine($_.ToString()) } }"
)

# Conservative deny list used only when atlas.safety.shell_sandbox cannot be
# imported.  The patterns target host-destroying shapes, not everyday deletes.
_FORBIDDEN_PATTERNS = (
    (re.compile(r"\brm\s+-[a-z]*[rf][a-z]*\s+(?:/|/\*|~|\$HOME)(?:\s|$)"), "rm -rf on / or ~"),
    (
        re.compile(r"\bdel\s+/[fsq](?:\s+/[fsq])*\s+(?:[a-z]:\\|%systemroot%)", re.IGNORECASE),
        "recursive delete of a drive root",
    ),
    (re.compile(r"\bformat\s+[a-z]:", re.IGNORECASE), "disk format"),
    (re.compile(r"\bmkfs(?:\.\w+)?\b", re.IGNORECASE), "filesystem creation on a device"),
    (re.compile(r"\b(?:shutdown|reboot)\b", re.IGNORECASE), "host shutdown/reboot"),
    (re.compile(r"\bdiskpart\b", re.IGNORECASE), "disk partitioning"),
    (re.compile(r"\breg\s+delete\b", re.IGNORECASE), "registry deletion"),
)


class PersistentShellError(Exception):
    """Base class for persistent shell failures."""


class ShellSessionLimitError(PersistentShellError):
    """Spawning another session would exceed the manager's ``max_sessions``."""


class ShellTimeoutError(PersistentShellError):
    """A shell session could not be established within the allotted time."""


class ShellUnavailableError(PersistentShellError):
    """No usable executable exists for the requested shell kind."""


class ShellCommandDenied(PersistentShellError):  # noqa: N818 - public API name fixed by W9-5
    """Policy refused a command before it reached the shell."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class ShellCommandResult:
    """Outcome of one command sent to a persistent shell session."""

    session_key: str
    shell_kind: str
    stdout: str
    stderr: str
    exit_code: int
    cwd: str
    duration_ms: float
    timed_out: bool


@dataclass(eq=False)
class _ShellSession:
    """Live subprocess plus the plumbing its manager needs."""

    session_key: str
    shell_kind: str
    process: subprocess.Popen
    events: queue.Queue
    exec_lock: threading.Lock
    readers: tuple[threading.Thread, ...]
    cwd: str
    last_used: float
    alive: bool = True
    job: Any | None = None


def _new_sentinel() -> str:
    """Mint a per-command marker that user output cannot reasonably predict."""
    return f"{_SENTINEL_PREFIX}{uuid.uuid4().hex}"


def _parse_sentinel(line: str, sentinel: str, shell_kind: str) -> tuple[int, str] | None:
    """Return ``(exit_code, cwd)`` when *line* is exactly this command's sentinel.

    Only whole lines are inspected and the first token must equal the full
    random sentinel, so echoed partial matches in user output are ignored.
    """
    if not line.startswith(sentinel + " "):
        return None
    parts = line.split(" ", 2)
    if len(parts) != 3 or parts[0] != sentinel:
        return None
    try:
        exit_code = int(parts[1])
    except ValueError:
        return None
    return exit_code, _shell_cwd_to_native(parts[2], shell_kind)


def _shell_cwd_to_native(value: str, shell_kind: str) -> str:
    """Translate a shell-reported absolute path to a Windows-native path."""
    if shell_kind != "bash":
        return os.path.normpath(value)
    return _bash_to_windows_path(value)


def _bash_to_windows_path(value: str) -> str:
    """Translate MSYS paths (``/c/Users``, ``//host/share``) to Windows paths."""
    match = _WINDOWS_DRIVE_PATH.match(value)
    if match:
        drive = match.group(1).upper()
        rest = match.group(2).strip("/")
        if not rest:
            return f"{drive}:\\"
        return f"{drive}:\\" + rest.replace("/", "\\")
    if value.startswith("//") and len(value) > 2:
        return os.path.normpath("\\\\" + value[2:].replace("/", "\\"))
    return os.path.normpath(value)


def _windows_to_bash_path(value: str) -> str:
    """Translate a Windows path to the form Git bash understands."""
    if value.startswith("/"):
        return value.replace("\\", "/")
    if value.startswith("\\\\"):
        return "//" + value[2:].replace("\\", "/")
    drive, tail = os.path.splitdrive(os.path.abspath(value))
    if not drive:
        return value.replace("\\", "/")
    letter = drive[0].lower()
    rest = tail.replace("\\", "/").lstrip("/")
    return f"/{letter}/{rest}" if rest else f"/{letter}"


def _bash_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _pwsh_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return int(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)


def _is_within(child: Path, root: Path) -> bool:
    """Case-aware containment check that does not treat ``/ws2`` as inside ``/ws``."""
    child_text = os.path.normcase(str(child))
    root_text = os.path.normcase(str(root))
    if child_text == root_text:
        return True
    prefix = root_text if root_text.endswith(os.sep) else root_text + os.sep
    return child_text.startswith(prefix)


def _session_usable(session: _ShellSession) -> bool:
    if not session.alive:
        return False
    if session.process.poll() is not None:
        return False
    for stream in (session.process.stdin, session.process.stdout, session.process.stderr):
        if stream is None or stream.closed:
            return False
    return True


def _pump_stream(stream: Any, tag: str, events: queue.Queue) -> None:
    """Split one child pipe into lines on the shared event queue.

    Lines are emitted as decoded-later ``bytes`` so the exec thread owns the
    UTF-8 policy.  A trailing fragment without a newline is flushed at EOF so a
    timed-out command still reports the output it produced.
    """
    buffered = b""
    try:
        while True:
            try:
                chunk = os.read(stream.fileno(), _PUMP_CHUNK)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            buffered += chunk
            while b"\n" in buffered:
                line, buffered = buffered.split(b"\n", 1)
                events.put((tag, line.rstrip(b"\r")))
    finally:
        if buffered:
            events.put((tag, buffered.rstrip(b"\r")))
        events.put((tag, None))


def _create_process_job(pid: int) -> Any | None:
    """Put the shell in a kill-on-close Job Object when the host supports it.

    Git bash children are reparented by the MSYS runtime, so neither Windows
    PPIDs (psutil) nor ``taskkill /T`` can always reach a ``sleep`` grandchild;
    a Job Object contains every descendant by construction.  Failure is not
    fatal: the psutil/taskkill fallback still runs.
    """
    if os.name != "nt":
        return None
    try:
        from atlas.windows_job_sandbox import WindowsJob
    except ImportError:
        logger.debug("Windows Job Object helper unavailable; using psutil/taskkill only")
        return None
    try:
        job = WindowsJob()
        job.assign(pid)
    except (OSError, RuntimeError):
        logger.debug("could not place shell pid %s in a Job Object", pid, exc_info=True)
        return None
    return job


def _release_process_job(job: Any | None) -> None:
    """Terminate and close a Job Object; closing reaps anything still inside."""
    if job is None:
        return
    try:
        job.terminate()
    except (OSError, RuntimeError):
        logger.debug("Job Object terminate failed", exc_info=True)
    try:
        job.close()
    except (OSError, RuntimeError):
        logger.debug("Job Object close failed", exc_info=True)


def _kill_process_tree(process: subprocess.Popen, job: Any | None = None) -> None:
    """Terminate every descendant, then the shell itself; never leave orphans."""
    pid = process.pid
    # The Job Object is the only handle that reliably reaches Git bash's
    # reparented children; kill it before the parent's PPID links disappear.
    _release_process_job(job)
    try:
        parent = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        parent = None
    children: list[psutil.Process] = []
    if parent is not None:
        try:
            children = parent.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            children = []
    for child in children:
        try:
            child.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            logger.debug("shell child %s exited before terminate", child.pid)
    if parent is not None:
        try:
            parent.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            logger.debug("shell process %s exited before terminate", pid)
    victims = [*children, parent] if parent is not None else children
    if victims:
        _gone, survivors = psutil.wait_procs(victims, timeout=_TERMINATE_GRACE_SECONDS)
        for survivor in survivors:
            try:
                survivor.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                logger.debug("shell process %s exited before kill", survivor.pid)
    if os.name == "nt":
        _taskkill_tree(pid)
    try:
        process.wait(timeout=_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=_TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("persistent shell pid %s survived kill", pid)


def _taskkill_tree(pid: int) -> None:
    """Belt-and-braces tree kill for Windows descendants psutil could not see."""
    taskkill = shutil.which("taskkill")
    if not taskkill:
        return
    try:
        subprocess.run(
            [taskkill, "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5.0,
            creationflags=_creation_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("taskkill fallback failed for pid %s", pid)


def _default_validator(command: str, cwd: str, shell_kind: str) -> None:
    """Deny commands flagged by the shared shell sandbox, else the regex list."""
    try:
        from atlas.safety.shell_sandbox import precheck_command
    except ImportError:
        _fallback_deny_check(command)
        return
    result = precheck_command(command, shell=shell_kind, workdir=cwd)
    denied = bool(getattr(result, "denied", False))
    needs_approval = bool(getattr(result, "requires_approval", False))
    if not denied and not needs_approval:
        return
    reason = getattr(result, "reason", None)
    if not reason:
        reasons = getattr(result, "reasons", None) or ()
        reason = "; ".join(str(item) for item in reasons)
    raise ShellCommandDenied(
        str(reason) if reason else "command flagged by the shell safety precheck"
    )


def _fallback_deny_check(command: str) -> None:
    for pattern, label in _FORBIDDEN_PATTERNS:
        if pattern.search(command):
            raise ShellCommandDenied(f"command denied by fallback policy: {label}")


def _bash_payload(command: str, cwd: str | None, sentinel: str) -> str:
    """Frame one command with an exit-code/cwd sentinel line."""
    lines: list[str] = []
    if cwd is not None:
        lines.append(f"if cd -- {_bash_quote(cwd)} 2>/dev/null; then")
        lines.append(command)
        lines.append("__atlas_ec=$?")
        lines.append("else")
        lines.append("__atlas_ec=1")
        lines.append("fi")
    else:
        lines.append(command)
        lines.append("__atlas_ec=$?")
    # ``pwd -W`` is the MSYS spelling of a native Windows path; plain bash (or a
    # non-MSYS build) fails it and falls back to the POSIX ``$PWD``.  This keeps
    # the reported cwd usable by Windows callers even when MSYS remaps a mount
    # such as ``C:\Users\...\Temp`` to ``/tmp``.
    cwd_expr = '"$(pwd -W 2>/dev/null || pwd)"'
    lines.append(f"printf '\\n%s %s %s\\n' {_bash_quote(sentinel)} \"$__atlas_ec\" {cwd_expr} 2>&1")
    return "\n".join(lines) + "\n"


def _pwsh_payload(command: str, cwd: str | None, sentinel: str) -> str:
    """Frame one PowerShell command with an exit-code/cwd sentinel line.

    The user text stays in the loop's own scope (``try`` blocks do not create a
    child scope), so variables, functions and the location persist.  ``$?`` is
    captured immediately after the command; ``$LASTEXITCODE`` wins when the
    command was native.
    """
    lines = ["$global:LASTEXITCODE = $null", "$__atlas_ok = $true", "try {"]
    if cwd is not None:
        lines.append(f"Set-Location -LiteralPath {_pwsh_quote(cwd)} -ErrorAction Stop")
    lines.append(command)
    lines.append("$__atlas_ok = $?")
    lines.append("} catch { $__atlas_ok = $false; [Console]::Error.WriteLine($_.ToString()) }")
    lines.append("$__atlas_ec = $global:LASTEXITCODE")
    lines.append(
        "if ($null -eq $__atlas_ec) { "
        "if ($__atlas_ok) { $__atlas_ec = 0 } else { $__atlas_ec = 1 } }"
    )
    lines.append("[Console]::Out.WriteLine()")
    lines.append(
        f"[Console]::Out.WriteLine({_pwsh_quote(sentinel + ' ')} + $__atlas_ec + ' ' + "
        "(Get-Location).Path)"
    )
    return "\n".join(lines) + "\n"


class PersistentShellManager:
    """Thread-safe registry of long-lived, stateful shell subprocesses.

    Sessions are keyed by ``(session_key, shell_kind)``; the first
    :meth:`exec_command` spawns the shell and later calls write to the same
    stdin, so ``cd``, exported variables and shell functions persist.
    """

    def __init__(
        self,
        max_sessions: int = 8,
        idle_ttl_seconds: float = 900.0,
        command_timeout: float = 60.0,
        workspace_root: str | os.PathLike[str] | None = None,
        shell_paths: dict[str, str] | None = None,
        validator: Callable[[str, str], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be at least 1")
        if idle_ttl_seconds <= 0:
            raise ValueError("idle_ttl_seconds must be greater than zero")
        if command_timeout <= 0:
            raise ValueError("command_timeout must be greater than zero")
        self._max_sessions = int(max_sessions)
        self._idle_ttl_seconds = float(idle_ttl_seconds)
        self._command_timeout = float(command_timeout)
        self._shell_paths = dict(shell_paths or {})
        self._validator = validator
        self._clock = clock
        self._registry_lock = threading.RLock()
        self._sessions: dict[tuple[str, str], _ShellSession] = {}
        if workspace_root is None:
            self._workspace_root: Path | None = None
        else:
            root = Path(workspace_root).expanduser()
            try:
                root = root.resolve(strict=False)
            except (OSError, RuntimeError):
                root = Path(os.path.abspath(str(root)))
            self._workspace_root = root

    # -- public API -----------------------------------------------------

    def exec_command(
        self,
        session_key: str,
        command: str,
        *,
        shell_kind: str = "pwsh",
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ShellCommandResult:
        """Run *command* in the persistent shell for ``(session_key, shell_kind)``.

        ``cwd`` validates and switches that session before the command runs;
        the switch persists for later calls just like a manual ``cd``.  On
        timeout the process tree is killed, ``timed_out=True`` /
        ``exit_code=-1`` is returned, and the next call spawns a fresh shell.
        """
        self._require_session_key(session_key)
        self._require_command(command)
        if shell_kind not in _SUPPORTED_SHELL_KINDS:
            raise ShellUnavailableError(
                f"unsupported shell kind {shell_kind!r}; expected one of {_SUPPORTED_SHELL_KINDS}"
            )
        effective_timeout = self._command_timeout if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        self._purge_idle()
        initial_cwd = str(self._workspace_root) if self._workspace_root is not None else os.getcwd()
        base_cwd = self._peek_cwd(session_key, shell_kind, initial_cwd)
        requested_cwd = cwd if cwd is None else str(cwd)
        effective_cwd = base_cwd
        if requested_cwd is not None:
            effective_cwd = self._resolve_requested_cwd(base_cwd, requested_cwd)
        self._validate_command(command, effective_cwd, shell_kind)
        for _attempt in range(_EXEC_ATTEMPTS):
            session = self._obtain_session(session_key, shell_kind, initial_cwd)
            with session.exec_lock:
                if not _session_usable(session):
                    self._discard_session(session)
                    continue
                target_cwd: str | None = None
                if requested_cwd is not None:
                    if os.path.isabs(requested_cwd):
                        target_cwd = effective_cwd
                    elif os.path.normcase(session.cwd) == os.path.normcase(base_cwd):
                        target_cwd = effective_cwd
                    else:
                        target_cwd = self._resolve_requested_cwd(session.cwd, requested_cwd)
                        self._validate_command(command, target_cwd, shell_kind)
                return self._run_locked(
                    session=session,
                    command=command,
                    requested_cwd=target_cwd,
                    timeout_seconds=effective_timeout,
                )
        raise ShellUnavailableError(
            f"could not establish a live {shell_kind} session for {session_key!r} after "
            f"{_EXEC_ATTEMPTS} attempts"
        )

    async def aexec_command(
        self,
        session_key: str,
        command: str,
        *,
        shell_kind: str = "pwsh",
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ShellCommandResult:
        """Async wrapper: the blocking wait runs in a worker thread."""
        return await asyncio.to_thread(
            self.exec_command,
            session_key,
            command,
            shell_kind=shell_kind,
            cwd=cwd,
            timeout=timeout,
        )

    def reset(self, session_key: str, *, shell_kind: str | None = None) -> bool:
        """Close matching session(s) so the next exec starts from a clean shell."""
        return self.close(session_key, shell_kind=shell_kind)

    def list_sessions(self) -> list[dict[str, Any]]:
        """Snapshot of live sessions; expired sessions are reaped first."""
        self._purge_idle()
        with self._registry_lock:
            sessions = list(self._sessions.values())
        now = self._clock()
        return [
            {
                "session_key": session.session_key,
                "shell_kind": session.shell_kind,
                "pid": session.process.pid,
                "cwd": session.cwd,
                "idle_seconds": max(0.0, now - session.last_used),
                "alive": bool(session.alive and session.process.poll() is None),
            }
            for session in sessions
        ]

    def close(self, session_key: str, *, shell_kind: str | None = None) -> bool:
        """Kill matching session(s); return whether any existed."""
        with self._registry_lock:
            doomed = [
                session
                for key, session in list(self._sessions.items())
                if key[0] == session_key and (shell_kind is None or key[1] == shell_kind)
            ]
            for session in doomed:
                self._sessions.pop((session.session_key, session.shell_kind), None)
                session.alive = False
        for session in doomed:
            self._terminate(session)
        return bool(doomed)

    def close_all(self) -> int:
        """Kill every session and return how many were closed."""
        with self._registry_lock:
            doomed = list(self._sessions.values())
            self._sessions.clear()
            for session in doomed:
                session.alive = False
        for session in doomed:
            self._terminate(session)
        return len(doomed)

    async def aclose_all(self) -> int:
        return await asyncio.to_thread(self.close_all)

    async def __aenter__(self) -> PersistentShellManager:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose_all()

    # -- validation -----------------------------------------------------

    @staticmethod
    def _require_session_key(session_key: str) -> None:
        if not isinstance(session_key, str) or not session_key.strip():
            raise ValueError("session_key must be a non-empty string")

    @staticmethod
    def _require_command(command: str) -> None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")

    def _resolve_requested_cwd(self, base: str, requested: str) -> str:
        candidate = Path(os.path.expanduser(requested))
        if not candidate.is_absolute():
            candidate = Path(base) / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            resolved = Path(os.path.abspath(str(candidate)))
        if not resolved.is_dir():
            raise ShellCommandDenied(
                f"cwd is not an existing directory: {requested!r} (resolved {str(resolved)!r})"
            )
        root = self._workspace_root
        if root is not None and not _is_within(resolved, root):
            raise ShellCommandDenied(
                f"cwd {str(resolved)!r} is outside the workspace boundary {str(root)!r}"
            )
        return str(resolved)

    def _validate_command(self, command: str, cwd: str, shell_kind: str) -> None:
        if self._validator is None:
            _default_validator(command, cwd, shell_kind)
            return
        verdict = self._validator(command, cwd)
        if isinstance(verdict, tuple) and len(verdict) == 2:
            ok, reason = verdict
            if not ok:
                raise ShellCommandDenied(str(reason) if reason else "command denied by validator")
        elif verdict is False:
            raise ShellCommandDenied("command denied by validator")

    # -- registry internals ---------------------------------------------

    def _peek_cwd(self, session_key: str, shell_kind: str, fallback: str) -> str:
        with self._registry_lock:
            session = self._sessions.get((session_key, shell_kind))
            if session is not None and _session_usable(session):
                return session.cwd
        return fallback

    def _obtain_session(self, session_key: str, shell_kind: str, initial_cwd: str) -> _ShellSession:
        key = (session_key, shell_kind)
        stale: _ShellSession | None = None
        with self._registry_lock:
            session = self._sessions.get(key)
            if session is not None and not _session_usable(session):
                self._sessions.pop(key, None)
                session.alive = False
                stale = session
                session = None
            if session is None:
                active = [entry for entry in self._sessions.values() if _session_usable(entry)]
                if len(active) >= self._max_sessions:
                    pairs = ", ".join(
                        f"({entry.session_key!r}, {entry.shell_kind!r})" for entry in active
                    )
                    raise ShellSessionLimitError(
                        f"persistent shell session limit reached: {len(active)} of "
                        f"{self._max_sessions} active session(s) [{pairs}]; close one before "
                        f"starting ({session_key!r}, {shell_kind!r})"
                    )
                session = self._spawn_locked(session_key, shell_kind, initial_cwd)
                self._sessions[key] = session
        if stale is not None:
            self._terminate(stale)
        return session

    def _spawn_locked(self, session_key: str, shell_kind: str, initial_cwd: str) -> _ShellSession:
        executable = self._resolve_shell_path(shell_kind)
        argv = [executable]
        if shell_kind == "bash":
            argv.extend(["--noprofile", "--norc", "-s"])
        else:
            argv.extend(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _PWSH_BOOTSTRAP])
        try:
            with warnings.catch_warnings():
                # ``bufsize=1`` is part of this manager's transport contract but
                # CPython warns that binary pipes ignore line buffering; keep the
                # requested value and silence only that known message.
                warnings.filterwarnings(
                    "ignore",
                    message="line buffering .* binary mode",
                    category=RuntimeWarning,
                )
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=initial_cwd,
                    bufsize=1,
                    text=False,
                    creationflags=_creation_flags(),
                )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ShellUnavailableError(f"failed to start {shell_kind} shell: {exc}") from exc
        if process.stdin is None or process.stdout is None or process.stderr is None:
            _kill_process_tree(process)
            raise ShellUnavailableError(f"{shell_kind} shell did not expose all three pipes")
        events: queue.Queue = queue.Queue()
        readers = (
            threading.Thread(
                target=_pump_stream,
                args=(process.stdout, "stdout", events),
                name=f"atlas-shell-out-{session_key}",
                daemon=True,
            ),
            threading.Thread(
                target=_pump_stream,
                args=(process.stderr, "stderr", events),
                name=f"atlas-shell-err-{session_key}",
                daemon=True,
            ),
        )
        for reader in readers:
            reader.start()
        return _ShellSession(
            session_key=session_key,
            shell_kind=shell_kind,
            process=process,
            events=events,
            exec_lock=threading.Lock(),
            readers=readers,
            cwd=os.path.normpath(initial_cwd),
            last_used=self._clock(),
            job=_create_process_job(process.pid),
        )

    def _resolve_shell_path(self, shell_kind: str) -> str:
        configured = self._shell_paths.get(shell_kind)
        if configured:
            candidate = str(configured)
            if Path(candidate).is_file():
                return candidate
            raise ShellUnavailableError(
                f"configured {shell_kind} executable does not exist: {candidate!r}"
            )
        candidates: tuple[str | None, ...]
        if shell_kind == "bash":
            candidates = (shutil.which("bash"), _GIT_BASH_FALLBACK)
        else:
            candidates = (shutil.which("pwsh"), shutil.which("powershell"))
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return candidate
        raise ShellUnavailableError(
            f"no {shell_kind} executable found on this host; install it or pass "
            f"shell_paths={{{shell_kind!r}: '<absolute path>'}}"
        )

    def _discard_session(self, session: _ShellSession) -> None:
        with self._registry_lock:
            key = (session.session_key, session.shell_kind)
            if self._sessions.get(key) is session:
                self._sessions.pop(key, None)
        session.alive = False

    def _purge_idle(self) -> None:
        now = self._clock()
        expired: list[_ShellSession] = []
        with self._registry_lock:
            for key, session in list(self._sessions.items()):
                if now - session.last_used < self._idle_ttl_seconds:
                    continue
                if not session.exec_lock.acquire(blocking=False):
                    continue  # a command is in flight; it refreshes last_used itself
                session.alive = False
                self._sessions.pop(key, None)
                session.exec_lock.release()
                expired.append(session)
        for session in expired:
            self._terminate(session)

    def _terminate(self, session: _ShellSession) -> None:
        session.alive = False
        process = session.process
        _kill_process_tree(process, session.job)
        for reader in session.readers:
            reader.join(timeout=_READER_JOIN_SECONDS)
        if any(reader.is_alive() for reader in session.readers):
            # A descendant still holds the write end of a pipe.  Closing the
            # stream from this thread could block until that writer dies, so
            # leave the daemon readers to release the handles on EOF.
            logger.debug(
                "shell pid %s has blocked reader threads; not closing pipes now", process.pid
            )
            return
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is None or stream.closed:
                continue
            try:
                stream.close()
            except (OSError, ValueError):
                logger.debug("could not close shell stream for pid %s", process.pid)

    def _run_locked(
        self,
        session: _ShellSession,
        command: str,
        requested_cwd: str | None,
        timeout_seconds: float,
    ) -> ShellCommandResult:
        sentinel = _new_sentinel()
        if session.shell_kind == "bash":
            bash_cwd = _windows_to_bash_path(requested_cwd) if requested_cwd else None
            payload = _bash_payload(command, bash_cwd, sentinel)
        else:
            payload = _pwsh_payload(command, requested_cwd, sentinel)
        stdin = session.process.stdin
        if stdin is None:
            self._discard_session(session)
            raise ShellUnavailableError("shell session has no stdin pipe")
        encoded = payload.encode("utf-8")
        if session.shell_kind != "bash":
            # The PowerShell bootstrap expects one base64 line per command.
            encoded = base64.b64encode(encoded)
        start = time.monotonic()
        try:
            stdin.write(encoded + b"\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            self._discard_session(session)
            self._terminate(session)
            raise ShellUnavailableError(
                f"shell session {session.session_key!r} ({session.shell_kind}) is not "
                f"writable: {exc}"
            ) from exc
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        deadline = start + timeout_seconds
        exit_code: int | None = None
        reported_cwd = session.cwd
        timed_out = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                break
            try:
                tag, raw = session.events.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if raw is None:
                if tag == "stdout":
                    break  # shell died before emitting the sentinel
                continue
            text = raw.decode("utf-8", "replace")
            if tag == "stdout":
                parsed = _parse_sentinel(text, sentinel, session.shell_kind)
                if parsed is not None:
                    exit_code, reported_cwd = parsed
                    break
                stdout_lines.append(text)
            else:
                stderr_lines.append(text)
        duration_ms = round((time.monotonic() - start) * 1000.0, 3)
        if exit_code is not None and not timed_out:
            session.cwd = reported_cwd
            session.last_used = self._clock()
            self._drain_stderr(session.events, stderr_lines)
            return ShellCommandResult(
                session_key=session.session_key,
                shell_kind=session.shell_kind,
                stdout="\n".join(stdout_lines),
                stderr="\n".join(stderr_lines),
                exit_code=exit_code,
                cwd=reported_cwd,
                duration_ms=duration_ms,
                timed_out=False,
            )
        dead_code = session.process.poll()
        self._discard_session(session)
        self._terminate(session)
        self._drain_dead(session.events, stdout_lines, stderr_lines)
        return ShellCommandResult(
            session_key=session.session_key,
            shell_kind=session.shell_kind,
            stdout="\n".join(stdout_lines),
            stderr="\n".join(stderr_lines),
            exit_code=-1 if timed_out else (dead_code if dead_code is not None else -1),
            cwd=session.cwd,
            duration_ms=duration_ms,
            timed_out=timed_out,
        )

    @staticmethod
    def _drain_stderr(events: queue.Queue, stderr_lines: list[str]) -> None:
        """Give stderr a short grace period to catch writes that race the sentinel."""
        deadline = time.monotonic() + _STDERR_DRAIN_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            try:
                tag, raw = events.get(timeout=min(remaining, 0.05))
            except queue.Empty:
                return
            if raw is not None and tag == "stderr":
                stderr_lines.append(raw.decode("utf-8", "replace"))

    @staticmethod
    def _drain_dead(events: queue.Queue, stdout_lines: list[str], stderr_lines: list[str]) -> None:
        """Collect output the reader threads flushed while the shell was killed."""
        deadline = time.monotonic() + _DEATH_DRAIN_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            try:
                tag, raw = events.get(timeout=min(remaining, 0.05))
            except queue.Empty:
                return
            if raw is None:
                continue
            text = raw.decode("utf-8", "replace")
            if tag == "stdout":
                stdout_lines.append(text)
            else:
                stderr_lines.append(text)
