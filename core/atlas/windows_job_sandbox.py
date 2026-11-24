"""Windows per-command sandbox backed by a Job Object.

DSH gives every tool call a sandbox mode (`read-only` / `workspace-write` /
`danger-full-access`) and reports whether the mode was actually enforced. Atlas
had only a whole-run Docker container plus a prompt-level "you are read-only"
instruction, so on a host without Docker a `read-only` call could still write.

A Windows Job Object is the native primitive that makes the boundary real: the
child process is inside the job, so limits apply to it and everything it spawns,
and the job can be terminated as a unit. This module supplies that executor for
host-side commands, plus the enforcement reporting the ledger asks for.

Scope, stated plainly: a Job Object enforces *process-tree containment* and
resource limits. It is not a filesystem ACL. `read-only` here means the command
runs with no writable workspace root exposed to it through this executor and the
whole tree is killed at the deadline; it does not stop a process that already has
an absolute path from writing. Callers that need a hard filesystem boundary must
still use the Docker executor. `enforced` reports which of the two actually ran,
so a caller can never mistake one for the other.

Opt-in hard boundary: pass ``acl_sandbox=True`` to run the command under the
write-restricted token from :mod:`atlas.safety.windows_acl_sandbox` (restricted
token + capability SIDs + Low integrity) instead of a bare child in a Job. The
default stays OFF, so every existing caller keeps the Job-Object behavior and
signature. The ACL path is fail-closed: if the token or grants cannot be built
the call raises ``JobSandboxUnavailable`` (runner unavailable) or
:class:`atlas.safety.sandbox_escalation.SandboxPreparationError` (host grants
could not be prepared) rather than running the command unrestricted. The
executor materialises the caller's ``WRITE_OWNER`` right on the workspace
first (``ensure_caller_write_owner``) because the Low mandatory label lives in
the SACL; that only materialises authority the caller already holds as owner.

Every settled ACL process is classified with the shared
:mod:`atlas.safety.sandbox_escalation` vocabulary: runner failure first, then
the backend's denial dialect. The result carries the structured
``sandbox_diagnosis`` (category / blocked path / can_escalate / suggested fix)
so an agent can stop instead of retrying an escalation that cannot work.
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from atlas.safety.sandbox_escalation import (
    WINDOWS_ACL_DENIAL_SIGNATURES,
    WINDOWS_ACL_RUNNER_FAILURE_RULES,
    acl_preparation_failure,
    diagnose_process_result,
)
from atlas.safety.sandbox_policy import SANDBOX_MODES, is_execution_world_path

__all__ = [
    "JobSandboxUnavailable",
    "JobSandboxResult",
    "MODES",
    "WindowsJob",
    "assign_process_to_job",
    "close_job",
    "create_job_object",
    "run_in_job",
    "sandbox_capabilities",
    "terminate_job",
]

#: The closed set of per-call modes. `custom` exists so a mismatched
#: (sandbox, approval) pair is representable instead of silently coerced.
MODES = SANDBOX_MODES

#: Wall-clock ceiling for a sandboxed command; a runaway child must not outlive
#: the tool call that started it.
DEFAULT_TIMEOUT_SECONDS = 120.0


def _new_job_name(started: float) -> str:
    """A globally unique Job name.

    Job names are process-wide kernel objects.  Two calls that start inside the
    same millisecond must not share a name: opening the second handle to the
    same job lets either cleanup terminate the other call's whole tree.
    """
    return f"atlas-tool-{os.getpid()}-{int(started * 1000)}-{uuid.uuid4().hex}"


class JobSandboxUnavailable(RuntimeError):
    """The host cannot provide a Job Object (non-Windows, or pywin32 missing)."""


@dataclass(frozen=True)
class JobSandboxResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    killed_tree: bool
    duration_ms: int
    mode: str
    enforced: bool
    detail: str
    diagnosis: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "exit_code": self.exit_code, "stdout": self.stdout, "stderr": self.stderr,
            "timed_out": self.timed_out, "killed_tree": self.killed_tree,
            "duration_ms": self.duration_ms, "mode": self.mode,
            "enforced": self.enforced, "detail": self.detail,
            "sandbox_diagnosis": self.diagnosis,
        }


def sandbox_capabilities() -> dict[str, Any]:
    """What this host can actually enforce, named honestly.

    The ledger's E14 asks for reporting the real enforcement level rather than
    the requested one; this is that report's source.
    """
    if sys.platform != "win32":
        return {"backend": None, "available": False,
                "modes": [], "detail": "Job Objects are Windows-only"}
    try:
        import win32job  # noqa: F401
    except ImportError:
        return {"backend": "win32job", "available": False, "modes": [],
                "detail": "pywin32 is not installed, so no Job Object backend"}
    return {
        "backend": "win32job",
        "available": True,
        # Container-level isolation is NOT claimed: see the module docstring.
        "modes": ["workspace-write", "danger-full-access"],
        "detail": ("process-tree containment and resource limits; "
                   "use the Docker executor for a filesystem boundary"),
    }


def _apply_limits(job: Any, win32job: Any, *, memory_bytes: int | None,
                  active_processes: int | None) -> None:
    info = win32job.QueryInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation,
    )
    flags = info["BasicLimitInformation"]["LimitFlags"]
    flags |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    info["BasicLimitInformation"]["LimitFlags"] = flags
    if memory_bytes:
        info["ProcessMemoryLimit"] = memory_bytes
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        )
    if active_processes:
        info["BasicLimitInformation"]["ActiveProcessLimit"] = active_processes
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        )
    win32job.SetInformationJobObject(
        job, win32job.JobObjectExtendedLimitInformation, info,
    )


def _decode(bytes_: bytes) -> str:
    # Native tools on a Chinese Windows emit GBK while Python-side tools emit
    # UTF-8; prefer UTF-8 and fall back when the bytes are not valid UTF-8.
    try:
        return bytes_.decode("utf-8")
    except UnicodeDecodeError:
        return bytes_.decode("gbk", errors="replace")


def _run_in_acl_job(
    argv: Sequence[str],
    *,
    mode: str,
    cwd: str | os.PathLike[str] | None,
    timeout: float,
    env: Mapping[str, str] | None,
    workspace_root: str | os.PathLike[str] | None,
    temp_parent: str | os.PathLike[str] | None,
    started: float,
    shell_command: str | None = None,
) -> JobSandboxResult:
    """Blocking ACL path: restricted token, capability grants, real child.

    Kept separate from :func:`run_in_job` so the async caller can move the
    blocking Win32 work to a worker thread and the Job-Object path stays
    byte-for-byte unchanged.

    ``shell_command`` is the one exception to argv-only spawning: ``cmd /d /s
    /c <line>`` must receive the caller's line verbatim (``list2cmdline`` would
    escape the quotes a redirect needs), so it is handed through the sandbox's
    raw command-line hook.

    Every preparation failure is wrapped in
    :class:`atlas.safety.sandbox_escalation.SandboxPreparationError`; an
    unusable backend or a refused spawn raises ``JobSandboxUnavailable``.  A
    settled child is classified against the Windows ACL dialect and carries
    ``sandbox_diagnosis`` when the exit is a policy denial or runner failure.
    """
    if sys.platform != "win32":
        raise JobSandboxUnavailable("the ACL sandbox is Windows-only")
    from atlas.safety.windows_acl_sandbox import (
        AclCleanupError,
        AclSandbox,
        AclSandboxUnavailable,
        ensure_caller_write_owner,
        workspace_write_sid,
    )

    root = os.path.abspath(
        os.fspath(workspace_root if workspace_root is not None
                  else (cwd if cwd is not None else os.getcwd()))
    )
    if not is_execution_world_path(root):
        raise ValueError(
            "sandbox workspace root must be an absolute execution-world path "
            "without NUL bytes"
        )
    if not os.path.isdir(root):
        raise ValueError(f"sandbox workspace root is not a directory: {root!r}")

    writable_dirs: list[str] = [root] if mode == "workspace-write" else []
    sandbox_kwargs: dict[str, Any] = {
        "writable_dirs": writable_dirs,
        "mode": mode,
    }
    if mode == "workspace-write":
        sandbox_kwargs["write_sid"] = workspace_write_sid(os.path.realpath(root))
        parent = os.fspath(temp_parent) if temp_parent is not None else tempfile.gettempdir()
        sandbox_kwargs["temp_parent"] = parent
        # Only a granting mode mutates a DACL. The Low label lives in the SACL
        # and SetNamedSecurityInfoW needs WRITE_OWNER, which a normal directory
        # does not carry for its owner; materialise it before the first grant.
        try:
            ensure_caller_write_owner(root)
        except (OSError, ValueError) as exc:
            raise acl_preparation_failure("workspace owner right", exc) from exc
    try:
        sandbox = AclSandbox(**sandbox_kwargs)
    except AclSandboxUnavailable as exc:
        raise JobSandboxUnavailable(str(exc)) from exc
    except (OSError, ValueError) as exc:
        raise acl_preparation_failure("sandbox construction", exc) from exc

    cleanup_detail = ""
    try:
        try:
            sandbox.init()
        except AclSandboxUnavailable as exc:
            # Fail closed: the command must not run unrestricted. Job Win32
            # failures surface as OSError with the exact code.
            raise JobSandboxUnavailable(str(exc)) from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise acl_preparation_failure("sandbox init", exc) from exc
        try:
            if shell_command is not None:
                child = sandbox.spawn(
                    "cmd.exe",
                    command_line=f'cmd.exe /d /s /c "{shell_command}"',
                    cwd=str(cwd) if cwd is not None else root,
                    env=env,
                )
            else:
                child = sandbox.spawn(
                    argv[0], list(argv[1:]),
                    cwd=str(cwd) if cwd is not None else root,
                    env=env,
                )
            settled = child.wait(timeout)
        except AclSandboxUnavailable as exc:
            raise JobSandboxUnavailable(
                f"the ACL runner could not start the command: {exc}"
            ) from exc
        except OSError as exc:
            raise JobSandboxUnavailable(
                f"the ACL runner could not start the command: {exc}"
            ) from exc
    finally:
        try:
            sandbox.dispose()
        except AclCleanupError as exc:  # cleanup must not hide the child result
            cleanup_detail = f"; cleanup failures: {exc}"
        except AclSandboxUnavailable as exc:  # pragma: no cover - platform guard
            cleanup_detail = f"; cleanup unavailable: {exc}"

    stdout = _decode(settled.stdout)
    stderr = _decode(settled.stderr)
    detail = (
        "Windows ACL write-restricted token applied to the process "
        f"(win32acl, mode={mode}, backend=enforced)"
        + cleanup_detail
    )
    diagnosis = diagnose_process_result(
        settled.exit_code,
        stderr,
        mode=mode,
        denial_signatures=WINDOWS_ACL_DENIAL_SIGNATURES,
        runner_failure_rules=WINDOWS_ACL_RUNNER_FAILURE_RULES,
        blocked_path=root,
    )
    return JobSandboxResult(
        settled.exit_code,
        stdout,
        stderr,
        settled.timed_out,
        settled.timed_out,
        int((time.monotonic() - started) * 1000),
        mode,
        True,
        detail,
        diagnosis.as_dict() if diagnosis is not None else None,
    )


async def run_in_job(
    argv: list[str],
    *,
    mode: str = "workspace-write",
    cwd: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    memory_bytes: int | None = 2 * 1024 ** 3,
    active_processes: int | None = 64,
    acl_sandbox: bool = False,
    workspace_root: str | os.PathLike[str] | None = None,
    acl_temp_parent: str | os.PathLike[str] | None = None,
    shell_command: str | None = None,
) -> JobSandboxResult:
    """Run one command inside a Job Object and report what was enforced.

    `danger-full-access` deliberately skips the job: the whole point of that
    mode is that no additional containment applies, and pretending otherwise
    would make ``enforced`` lie.

    ``acl_sandbox=True`` opts into the Windows ACL backend instead of the Job
    Object (workspace-write and read-only only). It is fail-closed: if the
    restricted token cannot be built, this raises ``JobSandboxUnavailable``;
    if the host grants cannot be prepared it raises ``SandboxPreparationError``.
    Neither path ever runs the command unrestricted. ``workspace_root`` names
    the directory granted write access (defaults to ``cwd``); the executor
    materialises the caller's ``WRITE_OWNER`` right there before granting.
    ``acl_temp_parent`` is the parent of the sandbox's private temp directory
    (defaults to the ambient OS temp).

    ``shell_command`` is a raw ``cmd /d /s /c`` line, valid only with
    ``acl_sandbox=True``; it exists because a quoted redirect cannot survive
    argv re-quoting. The result's ``diagnosis`` carries the structured denial
    report for a settled ACL child.

    ``env=None`` is not "inherit the host verbatim": the child is started with
    :func:`atlas.engine.tools.child_process_env.child_process_env` (the same
    policy the command tools use), so the gateway/model API keys do not leak
    into a sandboxed command. Pass an explicit mapping to override individual
    variables.
    """
    if mode not in MODES:
        raise ValueError(f"unknown sandbox mode: {mode!r}")
    if shell_command is not None:
        if not isinstance(shell_command, str):
            raise ValueError("shell_command must be a string")
        if not acl_sandbox:
            raise ValueError("shell_command requires acl_sandbox=True")
        if mode not in ("read-only", "workspace-write"):
            raise ValueError("shell_command requires a confining ACL mode")
    if cwd is not None:
        cwd_path = os.fspath(cwd)
        if not is_execution_world_path(cwd_path):
            raise ValueError(
                "sandbox cwd must be an absolute execution-world path "
                "without NUL bytes"
            )

    started = time.monotonic()

    env_was_none = env is None
    if env_was_none:
        # The sandbox is often the last boundary between model-driven code and
        # the host's credentials. Default to the scrubbed child environment
        # rather than handing the child every ATLAS_API_KEY/OPENAI_API_KEY the
        # backend process happens to hold.
        from atlas.engine.tools.child_process_env import child_process_env

        env = child_process_env(None)

    if acl_sandbox and mode in ("read-only", "workspace-write"):
        # Ordering: the ambient cwd check above still runs first, and the ACL
        # branch never falls back to an unsandboxed child.
        return await asyncio.to_thread(
            _run_in_acl_job,
            list(argv),
            mode=mode,
            cwd=cwd,
            timeout=timeout,
            env=env,
            workspace_root=workspace_root,
            temp_parent=acl_temp_parent,
            started=started,
            shell_command=shell_command,
        )

    if mode == "danger-full-access":
        # No job: this mode means no additional containment. Reporting
        # `enforced: False` is the point — a caller must be able to tell this
        # apart from a sandboxed run.
        proc = subprocess.Popen(
            argv, cwd=str(cwd) if cwd else None,
            env=dict(env or {}) if env_was_none else {**os.environ, **(env or {})},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(
                asyncio.to_thread(proc.communicate), timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            out, err = await asyncio.to_thread(proc.communicate)
            return JobSandboxResult(
                None, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
                True, False, int((time.monotonic() - started) * 1000), mode, False,
                "danger-full-access applies no job containment by design",
            )
        return JobSandboxResult(
            proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
            False, False, int((time.monotonic() - started) * 1000), mode, False,
            "danger-full-access applies no job containment by design",
        )

    if sys.platform != "win32":
        raise JobSandboxUnavailable("Job Objects are Windows-only")
    try:
        import pywintypes
        import win32api
        import win32con
        import win32job
    except ImportError as exc:
        raise JobSandboxUnavailable(f"pywin32 unavailable: {exc}") from exc

    job = win32job.CreateJobObject(None, _new_job_name(started))
    _apply_limits(job, win32job, memory_bytes=memory_bytes,
                  active_processes=active_processes)

    # subprocess owns the pipes and the exit wait; the job owns containment.
    # Creating the process here rather than through win32process keeps stdout
    # and stderr readable, which CreateProcess alone cannot provide.
    proc = subprocess.Popen(
        argv, cwd=str(cwd) if cwd else None,
        env=dict(env or {}) if env_was_none else {**os.environ, **(env or {})},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=win32con.CREATE_NEW_PROCESS_GROUP,
    )
    enforced = False
    detail = "job object was created but the child was not assigned"
    try:
        try:
            handle = win32api.OpenProcess(
                win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
                False, proc.pid,
            )
        except (pywintypes.error, OSError, AttributeError, TypeError, ValueError) as exc:  # report, never pretend
            detail = f"could not open the child to assign a job: {exc}"
        else:
            try:
                win32job.AssignProcessToJobObject(job, handle)
                enforced = True
                detail = "job object containment applied to the process tree"
            except (pywintypes.error, OSError, AttributeError, TypeError, ValueError) as exc:
                detail = f"job assignment failed: {exc}"
            finally:
                win32api.CloseHandle(handle)
    except Exception:
        proc.kill()
        raise

    try:
        out, err = await asyncio.wait_for(
            asyncio.to_thread(proc.communicate), timeout=timeout,
        )
    except TimeoutError:
        # KILL_ON_JOB_CLOSE was set, so closing the job takes the whole tree.
        win32job.TerminateJobObject(job, 1)
        proc.kill()
        try:
            out, err = await asyncio.wait_for(
                asyncio.to_thread(proc.communicate), timeout=5,
            )
        except (TimeoutError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            out, err = b"", b""
        return JobSandboxResult(
            None, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
            True, True, int((time.monotonic() - started) * 1000), mode, enforced,
            f"job object terminated the process tree after {timeout:.0f}s; "
            f"assignment: {detail}",
        )
    finally:
        try:
            win32api.CloseHandle(job)
        except (pywintypes.error, OSError, TypeError, ValueError):
            pass

    return JobSandboxResult(
        proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
        False, False,
        int((time.monotonic() - started) * 1000), mode, enforced, detail,
    )



# --- reusable kill-on-close Job handles (pure ctypes) -----------------------
#
# The per-call executor above owns a Job for one blocking command.  Managed
# background processes (``LocalExecutionRuntime``) need the same primitive
# attached to a live ``asyncio`` child instead: create one Job per process,
# assign the child immediately, and terminate/close it when the call times out
# or is cancelled.  These helpers are the production form of that contract and
# work without pywin32 so a host without the wheel still gets tree containment.

_CREATE_JOB_SUPPORTED = sys.platform == "win32"

if _CREATE_JOB_SUPPORTED:  # pragma: no branch - import-time platform guard
    from ctypes import wintypes as _wt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):  # noqa: N801 - Win32 ABI name
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", _wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", _wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", _wt.DWORD),
            ("SchedulingClass", _wt.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):  # noqa: N801
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, _wt.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = _wt.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        _wt.HANDLE, ctypes.c_int, ctypes.c_void_p, _wt.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = _wt.BOOL
    _kernel32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _kernel32.OpenProcess.restype = _wt.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [_wt.HANDLE, _wt.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = _wt.BOOL
    _kernel32.TerminateJobObject.argtypes = [_wt.HANDLE, _wt.UINT]
    _kernel32.TerminateJobObject.restype = _wt.BOOL
    _kernel32.CloseHandle.argtypes = [_wt.HANDLE]
    _kernel32.CloseHandle.restype = _wt.BOOL

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001


def _require_job_support() -> None:
    if not _CREATE_JOB_SUPPORTED:
        raise JobSandboxUnavailable("Job Objects are Windows-only")


def _win32_error(api: str, code: int, detail: str = "") -> OSError:
    message = f"{api} failed with Win32 error {code}"
    if detail:
        message += f" ({detail})"
    error = OSError(code, message)
    error.winerror = code  # type: ignore[attr-defined]
    return error


class WindowsJob(AbstractContextManager["WindowsJob"]):
    """One kill-on-close Job Object with a caller-owned handle."""

    def __init__(
        self,
        name: str | None = None,
        *,
        memory_bytes: int | None = None,
        active_processes: int | None = None,
    ) -> None:
        _require_job_support()
        handle = int(_kernel32.CreateJobObjectW(None, name) or 0)
        if not handle:
            raise _win32_error("CreateJobObjectW", ctypes.get_last_error())
        self._handle = handle
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_bytes:
            info.ProcessMemoryLimit = int(memory_bytes)
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
        if active_processes:
            info.BasicLimitInformation.ActiveProcessLimit = int(active_processes)
            flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.LimitFlags = flags
        if not _kernel32.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info), ctypes.sizeof(info),
        ):
            code = ctypes.get_last_error()
            _kernel32.CloseHandle(handle)
            self._handle = 0
            raise _win32_error("SetInformationJobObject", code, "kill-on-job-close")

    @property
    def handle(self) -> int:
        return self._handle

    @property
    def closed(self) -> bool:
        return not self._handle

    def assign(self, pid: int) -> None:
        """Put the process (and everything it already spawned) in this Job."""
        _require_job_support()
        if not self._handle:
            raise RuntimeError("Job Object is closed")
        process = int(_kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid),
        ) or 0)
        if not process:
            raise _win32_error("OpenProcess", ctypes.get_last_error(), f"pid {pid}")
        try:
            if not _kernel32.AssignProcessToJobObject(self._handle, process):
                raise _win32_error(
                    "AssignProcessToJobObject", ctypes.get_last_error(), f"pid {pid}"
                )
        finally:
            _kernel32.CloseHandle(process)

    def terminate(self, exit_code: int = 1) -> bool:
        """Kill every process in the Job; returns whether the call succeeded."""
        if not self._handle:
            return False
        return bool(_kernel32.TerminateJobObject(self._handle, int(exit_code)))

    def close(self) -> None:
        """Close the Job handle (KILL_ON_JOB_CLOSE reaps remaining children)."""
        handle, self._handle = self._handle, 0
        if handle:
            _kernel32.CloseHandle(handle)

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def create_job_object(
    name: str | None = None,
    *,
    memory_bytes: int | None = None,
    active_processes: int | None = None,
) -> WindowsJob:
    """Create a kill-on-close Job Object for one managed child."""
    return WindowsJob(name, memory_bytes=memory_bytes, active_processes=active_processes)


def assign_process_to_job(job: WindowsJob | int, pid: int) -> None:
    """Assign *pid* to *job* (a :class:`WindowsJob` or a raw handle)."""
    if isinstance(job, WindowsJob):
        job.assign(pid)
        return
    _require_job_support()
    process = int(_kernel32.OpenProcess(
        _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid),
    ) or 0)
    if not process:
        raise _win32_error("OpenProcess", ctypes.get_last_error(), f"pid {pid}")
    try:
        if not _kernel32.AssignProcessToJobObject(int(job), process):
            raise _win32_error(
                "AssignProcessToJobObject", ctypes.get_last_error(), f"pid {pid}"
            )
    finally:
        _kernel32.CloseHandle(process)


def terminate_job(job: WindowsJob | int, exit_code: int = 1) -> bool:
    """Terminate every process in *job*; ``False`` means it had no handle."""
    handle = job.handle if isinstance(job, WindowsJob) else int(job)
    if not handle:
        return False
    _require_job_support()
    return bool(_kernel32.TerminateJobObject(handle, int(exit_code)))


def close_job(job: WindowsJob | int) -> None:
    """Close *job*'s handle, reaping its remaining children."""
    if isinstance(job, WindowsJob):
        job.close()
        return
    handle = int(job)
    if handle:
        _kernel32.CloseHandle(handle)
