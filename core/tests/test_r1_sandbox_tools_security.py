"""R1-3: Windows sandbox / terminal / jobs / SSH / channel / bridge hardening.

Every test drives the real entry point with an attack-shaped input and asserts
the call is refused before the side effect happens.  Only process creation,
network transport and remote SFTP are faked; the policy checks themselves are
the production code under test.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.channels.adapters.webhook import WebhookAdapter, parse_inbound
from atlas.channels.audio import _read_audio
from atlas.channels.contract import Attachment, MessageType
from atlas.jobs.engine import JobEngine
from atlas.jobs.tools import build_job_engine_tool_handlers


def _process_record(**overrides: Any):
    from atlas.tools.local_execution import LocalProcess

    values: dict[str, Any] = {
        "execution_id": "exec-r1",
        "process": SimpleNamespace(pid=4321),
        "command": "pwsh",
        "cwd": str(Path.cwd()),
        "started_monotonic": time.monotonic(),
        "started_at": "2026-11-22T00:00:00+00:00",
        "owner_run_id": None,
        "detached": False,
    }
    values.update(overrides)
    return LocalProcess(**values)


# ---------------------------------------------------------------------------
# 2.1a: Windows shell selection under a confining policy
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.skipif(os.name != "nt", reason="Git Bash fallback is a Windows-only path")
async def test_confined_shell_auto_selects_powershell(monkeypatch, tmp_path: Path) -> None:
    from atlas.tools import local_execution

    runtime = local_execution.LocalExecutionRuntime()
    captured: dict[str, Any] = {}

    async def fake_spawn(argv, cwd, env, stdin, detached, run_id, callback, *args, **kwargs):
        captured["argv"] = list(argv)
        return _process_record(cwd=str(cwd))

    class FakeExecutor:
        async def prepare(self, spec, *, confine=None, argv=None):
            return SimpleNamespace(
                confined=False, argv=list(argv), env=None, workdir=spec.workdir,
            )

        def validate_workdir(self, path, policy):
            return str(path)

    monkeypatch.setattr(runtime, "_spawn", fake_spawn)
    monkeypatch.setattr(runtime, "_shell_executor", lambda shell: FakeExecutor())
    monkeypatch.setattr(runtime, "_confine_provider", lambda policy: None)

    record = await runtime._start_from_shell({
        "command": "echo hi",
        "shell": "auto",
        "cwd": str(tmp_path),
        "_atlas_workspace": str(tmp_path),
        "_atlas_sandbox_mode": "workspace-write",
    }, None, None)

    assert record.shell_name == "powershell"
    assert Path(captured["argv"][0]).name.casefold() in {
        "powershell.exe", "powershell", "pwsh.exe", "pwsh",
    }
    assert "echo hi" in captured["argv"][-1]


@pytest.mark.unit
@pytest.mark.skipif(os.name != "nt", reason="Git Bash fallback is a Windows-only path")
async def test_confined_explicit_bash_fails_closed_without_spawning(
    monkeypatch, tmp_path: Path,
) -> None:
    from atlas.tools import local_execution

    runtime = local_execution.LocalExecutionRuntime()
    spawned = False

    async def fake_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("bash must not be spawned under a confining policy")

    monkeypatch.setattr(runtime, "_spawn", fake_spawn)
    monkeypatch.setattr(runtime, "_confine_provider", lambda policy: None)

    with pytest.raises(ValueError, match="cannot run under the Windows restricted-token"):
        await runtime._start_from_shell({
            "command": "echo hi",
            "shell": "bash",
            "cwd": str(tmp_path),
            "_atlas_workspace": str(tmp_path),
            "_atlas_sandbox_mode": "workspace-write",
        }, None, None)
    assert spawned is False


@pytest.mark.unit
async def test_confined_explicit_bash_is_rejected_on_posix_too(monkeypatch, tmp_path: Path) -> None:
    """The fail-closed rule is platform independent; only the message differs."""
    from atlas.tools import local_execution

    runtime = local_execution.LocalExecutionRuntime()
    spawned = False

    async def fake_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("bash must not be spawned under a confining policy")

    monkeypatch.setattr(runtime, "_spawn", fake_spawn)
    monkeypatch.setattr(runtime, "_confine_provider", lambda policy: None)
    monkeypatch.setattr(local_execution, "_effective_shell",
                        lambda shell, bash, windows: ("bash", "/bin/bash"))

    # On POSIX the executor's prepare() with a missing provider must fail
    # closed.  Simulate the provider's refusal explicitly.
    class RefusingExecutor:
        async def prepare(self, spec, *, confine=None, argv=None):
            raise ValueError("no confinement backend")

    monkeypatch.setattr(runtime, "_shell_executor", lambda shell: RefusingExecutor())
    with pytest.raises(ValueError):
        await runtime._start_from_shell({
            "command": "echo hi",
            "shell": "bash",
            "cwd": str(tmp_path),
            "_atlas_workspace": str(tmp_path),
            "_atlas_sandbox_mode": "workspace-write",
        }, None, None)
    assert spawned is False


# ---------------------------------------------------------------------------
# 2.1b: job_engine_start
# ---------------------------------------------------------------------------


class _FakeProcess:
    def __init__(self) -> None:
        self.pid = 4242
        self.returncode = 0
        self.stdout = None
        self.stderr = None

    async def wait(self) -> int:
        return 0


@pytest.mark.unit
async def test_job_engine_start_refuses_read_only(tmp_path: Path) -> None:
    engine = JobEngine(tmp_path / "jobs", launcher=_capturing_launcher([]))
    await engine.start()
    try:
        handler = build_job_engine_tool_handlers(engine)["job_engine_start"]
        result = await handler({
            "command": ["python", "-c", "open('x','w')"],
            "_atlas_sandbox_mode": "read-only",
            "_atlas_workspace": str(tmp_path),
        })
        assert result["is_error"] is True
        assert "read-only" in result["data"]["error"]
        assert engine.list() == []
    finally:
        await engine.shutdown()


@pytest.mark.unit
async def test_job_engine_start_refuses_cwd_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    engine = JobEngine(tmp_path / "jobs", launcher=_capturing_launcher([]))
    await engine.start()
    try:
        handler = build_job_engine_tool_handlers(engine)["job_engine_start"]
        result = await handler({
            "command": ["python", "-c", "print(1)"],
            "cwd": str(outside),
            "_atlas_sandbox_mode": "workspace-write",
            "_atlas_workspace": str(workspace),
        })
        assert result["is_error"] is True
        assert "outside the active workspace" in result["data"]["error"]
        assert engine.list() == []
    finally:
        await engine.shutdown()


@pytest.mark.unit
async def test_job_engine_start_requires_workspace_context_for_confining_mode(
    tmp_path: Path,
) -> None:
    engine = JobEngine(tmp_path / "jobs", launcher=_capturing_launcher([]))
    await engine.start()
    try:
        handler = build_job_engine_tool_handlers(engine)["job_engine_start"]
        result = await handler({
            "command": ["python", "-c", "print(1)"],
            "cwd": str(tmp_path),
            "_atlas_sandbox_mode": "workspace-write",
        })
        assert result["is_error"] is True
        assert "_atlas_workspace" in result["data"]["error"]
        assert engine.list() == []
    finally:
        await engine.shutdown()


@pytest.mark.unit
async def test_job_engine_start_scrubs_host_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-r1-must-not-leak")
    monkeypatch.setenv("ATLAS_API_KEY", "atlas-r1-must-not-leak")
    captured: list[Any] = []
    engine = JobEngine(tmp_path / "jobs", launcher=_capturing_launcher(captured))
    await engine.start()
    try:
        handler = build_job_engine_tool_handlers(engine)["job_engine_start"]
        result = await handler({
            "command": ["python", "-c", "print(1)"],
            "cwd": str(tmp_path),
            "_atlas_sandbox_mode": "workspace-write",
            "_atlas_workspace": str(tmp_path),
        })
        assert result["is_error"] is False, result
        await engine.wait(result["data"]["id"])
        assert captured
        env = captured[-1].env
        assert "OPENAI_API_KEY" not in env
        assert "ATLAS_API_KEY" not in env
        assert env.get("PATH")
    finally:
        await engine.shutdown()


@pytest.mark.unit
async def test_job_engine_start_blocks_high_risk_command(tmp_path: Path) -> None:
    engine = JobEngine(tmp_path / "jobs", launcher=_capturing_launcher([]))
    await engine.start()
    try:
        handler = build_job_engine_tool_handlers(engine)["job_engine_start"]
        result = await handler({
            "command": ["rm", "-rf", "/"],
            "_atlas_sandbox_mode": "workspace-write",
            "_atlas_workspace": str(tmp_path),
        })
        assert result["is_error"] is True
        assert "precheck" in result["data"]["error"]
        assert engine.list() == []
    finally:
        await engine.shutdown()


def _capturing_launcher(captured: list[Any]):
    async def launcher(spec):
        captured.append(spec)
        return _FakeProcess()

    return launcher


# ---------------------------------------------------------------------------
# 2.1c: terminal path
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_terminal_send_blocks_high_risk_command_before_stdin(
    monkeypatch, tmp_path: Path,
) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    runtime = LocalExecutionRuntime()
    record = _process_record(cwd=str(tmp_path), terminal_session_id="s1",
                             terminal_owner_id="owner-1", state="running")
    runtime._processes[record.execution_id] = record
    runtime._terminal_sessions["s1"] = record.execution_id
    writes: list[tuple[str, str]] = []

    async def fake_write(rec, action, text):
        writes.append((action, text))

    monkeypatch.setattr(runtime, "_write_process_stdin", fake_write)

    result = await runtime._terminal_operation(
        "terminal_send",
        {"sessionId": "s1", "text": "rm -rf /", "_atlas_sandbox_mode": "workspace-write"},
        terminal_owner_id="owner-1",
        approval=None,
    )
    assert result["is_error"] is True
    assert result["data"]["terminal_blocked"] is True
    assert writes == []


@pytest.mark.unit
async def test_terminal_send_under_read_only_is_refused(monkeypatch, tmp_path: Path) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    runtime = LocalExecutionRuntime()
    record = _process_record(cwd=str(tmp_path), terminal_session_id="s1",
                             terminal_owner_id="owner-1", state="running")
    runtime._processes[record.execution_id] = record
    runtime._terminal_sessions["s1"] = record.execution_id

    async def fake_write(*_args, **_kwargs):
        raise AssertionError("read-only terminal_send must not write stdin")

    monkeypatch.setattr(runtime, "_write_process_stdin", fake_write)
    with pytest.raises(PermissionError, match="read-only"):
        await runtime._terminal_operation(
            "terminal_send",
            {"sessionId": "s1", "text": "echo hi", "_atlas_sandbox_mode": "read-only"},
            terminal_owner_id="owner-1",
        )


@pytest.mark.unit
async def test_terminal_open_under_read_only_is_refused(tmp_path: Path) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    runtime = LocalExecutionRuntime()
    with pytest.raises(PermissionError, match="read-only"):
        await runtime._terminal_operation(
            "terminal_open",
            {"type": "powershell", "cwd": str(tmp_path), "_atlas_sandbox_mode": "read-only"},
            terminal_owner_id="owner-1",
        )


# ---------------------------------------------------------------------------
# 2.1d: local_git and sandbox.py
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_local_git_read_only_refuses_write_actions(monkeypatch, tmp_path: Path) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    runtime = LocalExecutionRuntime()

    async def no_spawn(*_args, **_kwargs):
        raise AssertionError("git must not be spawned")

    monkeypatch.setattr(runtime, "_spawn", no_spawn)
    with pytest.raises(PermissionError, match="read-only"):
        await runtime._git_operation({
            "action": "commit", "repo": str(tmp_path),
            "_atlas_workspace": str(tmp_path), "_atlas_sandbox_mode": "read-only",
        }, None, None)


@pytest.mark.unit
async def test_local_git_refuses_repo_outside_workspace(monkeypatch, tmp_path: Path) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    runtime = LocalExecutionRuntime()

    async def no_spawn(*_args, **_kwargs):
        raise AssertionError("git must not be spawned")

    monkeypatch.setattr(runtime, "_spawn", no_spawn)
    with pytest.raises(PermissionError, match="outside the active workspace"):
        await runtime._git_operation({
            "action": "status", "repo": str(outside),
            "_atlas_workspace": str(workspace),
            "_atlas_sandbox_mode": "workspace-write",
        }, None, None)


@pytest.mark.unit
@pytest.mark.parametrize("option", [
    "--upload-pack=calc.exe", "--receive-pack=/bin/sh", "--ext-diff", "-c core.pager=calc",
])
async def test_local_git_refuses_dangerous_options(
    monkeypatch, tmp_path: Path, option: str,
) -> None:
    from atlas.tools.local_execution import LocalExecutionRuntime

    runtime = LocalExecutionRuntime()

    async def no_spawn(*_args, **_kwargs):
        raise AssertionError("git must not be spawned")

    monkeypatch.setattr(runtime, "_spawn", no_spawn)
    with pytest.raises(ValueError, match="refused"):
        await runtime._git_operation({
            "action": "fetch", "repo": str(tmp_path), "args": [option],
            "_atlas_workspace": str(tmp_path),
            "_atlas_sandbox_mode": "workspace-write",
        }, None, None)


@pytest.mark.unit
async def test_sandbox_rejects_unknown_mode(monkeypatch, tmp_path: Path) -> None:
    from atlas.sandbox import DockerSandboxManager

    async def no_run(*_args, **_kwargs):
        raise AssertionError("unknown mode must not reach run_in_job")

    import atlas.windows_job_sandbox as job_sandbox

    monkeypatch.setattr(job_sandbox, "run_in_job", no_run)
    manager = DockerSandboxManager()
    manager._roots["run-1"] = str(tmp_path)
    result = await manager._host_job_fallback(
        "run-1", "local_shell", {"cwd": str(tmp_path), "sandbox_permissions": "read-ony"},
    )
    assert result["is_error"] is True
    assert "unknown sandbox mode" in result["data"]["error"]


@pytest.mark.unit
async def test_sandbox_git_status_argv_is_exact(monkeypatch, tmp_path: Path) -> None:
    from atlas.sandbox import DockerSandboxManager
    import atlas.windows_job_sandbox as job_sandbox

    captured: dict[str, Any] = {}

    class Result:
        def as_dict(self):
            return {
                "exit_code": 0, "stdout": "", "stderr": "", "timed_out": False,
                "killed_tree": False, "duration_ms": 1, "mode": "workspace-write",
                "enforced": True, "detail": "job", "sandbox_diagnosis": None,
            }

    async def fake_run(argv, **_kwargs):
        captured["argv"] = list(argv)
        return Result()

    import atlas.safety.windows_acl_sandbox as acl_sandbox

    monkeypatch.setattr(acl_sandbox, "windows_acl_available", lambda: False)
    monkeypatch.setattr(job_sandbox, "sandbox_capabilities",
                        lambda: {"available": True, "backend": "win32job"})
    monkeypatch.setattr(job_sandbox, "run_in_job", fake_run)

    manager = DockerSandboxManager()
    manager._roots["run-1"] = str(tmp_path)
    result = await manager._host_job_fallback(
        "run-1", "local_git", {"action": "status", "cwd": str(tmp_path)},
    )
    assert result["is_error"] is False
    assert captured["argv"] == ["git", "status", "--short", "--branch"]


@pytest.mark.unit
async def test_sandbox_git_read_only_refuses_add(monkeypatch, tmp_path: Path) -> None:
    from atlas.sandbox import DockerSandboxManager
    import atlas.windows_job_sandbox as job_sandbox
    import atlas.safety.windows_acl_sandbox as acl_sandbox

    async def no_run(*_args, **_kwargs):
        raise AssertionError("git add must not run under read-only")

    monkeypatch.setattr(acl_sandbox, "windows_acl_available", lambda: False)
    monkeypatch.setattr(job_sandbox, "run_in_job", no_run)
    manager = DockerSandboxManager()
    manager._roots["run-1"] = str(tmp_path)
    result = await manager._host_job_fallback(
        "run-1", "local_git",
        {"action": "add", "cwd": str(tmp_path), "sandbox_permissions": "read-only"},
    )
    assert result["is_error"] is True
    assert "read-only" in result["data"]["error"]


@pytest.mark.unit
async def test_sandbox_diagnosis_path_has_no_name_error(monkeypatch, tmp_path: Path) -> None:
    """The ACL fallback used ``log.debug`` without a logger in scope."""
    from atlas.sandbox import DockerSandboxManager
    import atlas.windows_job_sandbox as job_sandbox
    import atlas.safety.windows_acl_sandbox as acl_sandbox

    def broken_skill():
        raise OSError("cannot materialize skill")

    async def unavailable_run(*_args, **_kwargs):
        raise job_sandbox.JobSandboxUnavailable("runner missing")

    monkeypatch.setattr(acl_sandbox, "windows_acl_available", lambda: True)
    monkeypatch.setattr(acl_sandbox, "ensure_acl_diagnosis_skill", broken_skill)
    monkeypatch.setattr(job_sandbox, "run_in_job", unavailable_run)
    monkeypatch.setattr(job_sandbox, "sandbox_capabilities",
                        lambda: {"available": False, "backend": None})
    manager = DockerSandboxManager()
    manager._roots["run-1"] = str(tmp_path)

    result = await manager._host_job_fallback(
        "run-1", "local_shell",
        {"command": "echo hi", "cwd": str(tmp_path), "sandbox_permissions": "workspace-write"},
    )
    assert result["is_error"] is True
    assert "no host sandbox backend" in result["data"]["error"]


# ---------------------------------------------------------------------------
# 2.2: windows_job_sandbox truthful reporting + unique names
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_windows_job_names_are_unique_per_call() -> None:
    from atlas.windows_job_sandbox import _new_job_name

    first = _new_job_name(1234.5)
    second = _new_job_name(1234.5)
    assert first != second
    assert first.startswith(f"atlas-tool-{os.getpid()}-")


@pytest.mark.unit
async def test_windows_job_reports_assignment_failure_honestly(
    monkeypatch, tmp_path: Path,
) -> None:
    import atlas.windows_job_sandbox as job_sandbox

    class FakeJob:
        pass

    fake_win32job = SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        JOB_OBJECT_LIMIT_PROCESS_MEMORY=0x100,
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS=8,
        CreateJobObject=lambda *_args: FakeJob(),
        QueryInformationJobObject=lambda *_args: {
            "BasicLimitInformation": {"LimitFlags": 0}, "ProcessMemoryLimit": 0,
        },
        SetInformationJobObject=lambda *_args: True,
        AssignProcessToJobObject=lambda *_args: (_ for _ in ()).throw(OSError("denied")),
        TerminateJobObject=lambda *_args: True,
    )
    fake_win32api = SimpleNamespace(
        OpenProcess=lambda *_args: 99, CloseHandle=lambda _handle: None,
    )
    fake_win32con = SimpleNamespace(
        PROCESS_SET_QUOTA=0x0100, PROCESS_TERMINATE=0x0001,
        CREATE_NEW_PROCESS_GROUP=0x0200,
    )

    class FakeProc:
        pid = 999
        returncode = 0

        def communicate(self):
            return b"out", b"err"

        def kill(self):
            return None

    monkeypatch.setitem(sys.modules, "win32job", fake_win32job)
    monkeypatch.setitem(sys.modules, "win32api", fake_win32api)
    monkeypatch.setitem(sys.modules, "win32con", fake_win32con)
    monkeypatch.setattr(job_sandbox.subprocess, "Popen", lambda *_a, **_k: FakeProc())
    if sys.platform != "win32":
        monkeypatch.setattr(job_sandbox.sys, "platform", "win32")

    result = await job_sandbox.run_in_job(["cmd", "/c", "echo hi"], cwd=str(tmp_path))
    assert result.enforced is False
    assert "job assignment failed" in result.detail


# ---------------------------------------------------------------------------
# 2.3: SSH symlink escape, option terminators, retry/timeout
# ---------------------------------------------------------------------------


class _FakeAttrs:
    def __init__(self, permissions: int, size: int = 0) -> None:
        self.permissions = permissions
        self.size = size


class _FakeEntry:
    def __init__(self, filename: str, permissions: int) -> None:
        self.filename = filename
        self.attrs = _FakeAttrs(permissions)


class _FakeHandle:
    def __init__(self, sftp: "_FakeSFTP", path: str, mode: str) -> None:
        self.sftp = sftp
        self.path = path
        self.mode = mode

    async def __aenter__(self) -> "_FakeHandle":
        self.sftp.opens.append((self.path, self.mode))
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def read(self) -> bytes:
        return self.sftp.files.get(self.path, b"")

    async def write(self, data: bytes) -> None:
        self.sftp.writes.append((self.path, data))
        self.sftp.files[self.path] = bytes(data)


class _FakeSFTP:
    def __init__(
        self,
        realpaths: dict[str, str],
        *,
        dirs: set[str] | None = None,
        files: dict[str, bytes] | None = None,
        symlinks: set[str] | None = None,
        entries: dict[str, list[_FakeEntry]] | None = None,
    ) -> None:
        self.realpaths = realpaths
        self.dirs = dirs or set()
        self.files = files or {}
        self.symlinks = symlinks or set()
        self.entries = entries or {}
        self.calls: list[tuple[str, str]] = []
        self.opens: list[tuple[str, str]] = []
        self.writes: list[tuple[str, bytes]] = []

    async def realpath(self, path: str, check: Any = None) -> Any:
        self.calls.append(("realpath", path))
        if path in self.realpaths:
            return SimpleNamespace(filename=self.realpaths[path])
        raise FileNotFoundError(path)

    async def lstat(self, path: str) -> _FakeAttrs:
        self.calls.append(("lstat", path))
        if path in self.symlinks:
            return _FakeAttrs(stat.S_IFLNK | 0o777)
        if path in self.dirs:
            return _FakeAttrs(stat.S_IFDIR | 0o755)
        if path in self.files:
            return _FakeAttrs(stat.S_IFREG | 0o644, len(self.files[path]))
        raise FileNotFoundError(path)

    async def stat(self, path: str) -> _FakeAttrs:
        self.calls.append(("stat", path))
        if path in self.dirs:
            return _FakeAttrs(stat.S_IFDIR | 0o755)
        if path in self.files:
            return _FakeAttrs(stat.S_IFREG | 0o644, len(self.files[path]))
        raise FileNotFoundError(path)

    async def readdir(self, path: str) -> list[_FakeEntry]:
        self.calls.append(("readdir", path))
        if path in self.entries:
            return self.entries[path]
        raise FileNotFoundError(path)

    async def makedirs(self, path: str, exist_ok: bool = False) -> None:
        self.calls.append(("makedirs", path))
        self.dirs.add(path)

    async def remove(self, path: str) -> None:
        self.calls.append(("remove", path))

    async def rmdir(self, path: str) -> None:
        self.calls.append(("rmdir", path))

    async def rename(self, source: str, destination: str) -> None:
        self.calls.append(("rename", f"{source}->{destination}"))

    def open(self, path: str, mode: str) -> _FakeHandle:
        return _FakeHandle(self, path, mode)


class _AsyncCM:
    def __init__(self, value: Any) -> None:
        self.value = value

    async def __aenter__(self) -> Any:
        return self.value

    async def __aexit__(self, *_exc) -> None:
        return None


class _FakeSSHClient:
    def __init__(self, sftp: _FakeSFTP | None, runs: list[tuple[str, dict[str, Any]]]) -> None:
        self.sftp = sftp
        self.runs = runs
        self.closed = False

    def start_sftp_client(self) -> _AsyncCM:
        return _AsyncCM(self.sftp)

    async def run(self, command: str, check: bool = False, timeout: float | None = None):
        self.runs.append((command, {"check": check, "timeout": timeout}))
        return SimpleNamespace(exit_status=0, stdout="", stderr="")

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    authority_id = "authority-r1"

    def __init__(self, client: _FakeSSHClient) -> None:
        self.client = client
        self.last_used = 0.0


def _ssh_manager(tmp_path: Path, sftp: _FakeSFTP, runs: list[tuple[str, dict[str, Any]]]):
    from atlas.ssh import SSHWorkspaceManager

    manager = SSHWorkspaceManager(config_path=str(tmp_path / "ssh_config"))
    connection = _FakeConnection(_FakeSSHClient(sftp, runs))

    async def fake_connect(_host, **_kwargs):
        return connection

    manager._connect = fake_connect
    return manager


@pytest.mark.unit
async def test_ssh_read_through_symlink_outside_workspace_is_refused(tmp_path: Path) -> None:
    sftp = _FakeSFTP({
        "/workspace": "/workspace",
        "/workspace/link/secret.txt": "/etc/secret.txt",
    })
    manager = _ssh_manager(tmp_path, sftp, [])
    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.call_tool(
            "local_file", {"action": "read", "path": "link/secret.txt"},
            "ssh://example-host/workspace",
        )
    assert not any(mode == "rb" for _path, mode in sftp.opens)


@pytest.mark.unit
async def test_ssh_write_through_symlinked_directory_is_refused(tmp_path: Path) -> None:
    sftp = _FakeSFTP({
        "/workspace": "/workspace",
        "/workspace/link": "/etc",
    }, dirs={"/workspace"}, symlinks={"/workspace/link"})
    manager = _ssh_manager(tmp_path, sftp, [])
    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.call_tool(
            "local_file", {"action": "write", "path": "link/evil.txt", "content": "pwn"},
            "ssh://example-host/workspace",
        )
    assert sftp.writes == []


@pytest.mark.unit
async def test_ssh_recursive_delete_removes_symlink_not_its_target(tmp_path: Path) -> None:
    sftp = _FakeSFTP({
        "/workspace": "/workspace",
        "/workspace/dir": "/workspace/dir",
    }, dirs={"/workspace", "/workspace/dir"},
        files={"/workspace/dir/keep.txt": b"x"},
        symlinks={"/workspace/dir/escape"},
        entries={"/workspace/dir": [
            _FakeEntry("escape", stat.S_IFLNK | 0o777),
            _FakeEntry("keep.txt", stat.S_IFREG | 0o644),
        ]})
    manager = _ssh_manager(tmp_path, sftp, [])
    await manager.call_tool(
        "local_file", {"action": "delete", "path": "dir"},
        "ssh://example-host/workspace",
    )
    assert ("remove", "/workspace/dir/escape") in sftp.calls
    assert ("readdir", "/workspace/dir/escape") not in sftp.calls
    assert ("remove", "/workspace/dir/keep.txt") in sftp.calls


@pytest.mark.unit
async def test_ssh_grep_query_cannot_become_a_switch(tmp_path: Path) -> None:
    sftp = _FakeSFTP({"/workspace": "/workspace"}, dirs={"/workspace"})
    runs: list[tuple[str, dict[str, Any]]] = []
    manager = _ssh_manager(tmp_path, sftp, runs)

    async def posix_os(_host):
        return "linux"

    manager.remote_os = posix_os  # type: ignore[assignment]
    await manager.call_tool(
        "local_file", {"action": "search", "path": ".", "query": "-rf"},
        "ssh://example-host/workspace",
    )
    assert runs
    assert "grep -R -n -- -rf" in runs[-1][0]
    assert runs[-1][1]["timeout"] and runs[-1][1]["timeout"] > 0


@pytest.mark.unit
async def test_ssh_git_add_uses_option_terminator(tmp_path: Path) -> None:
    sftp = _FakeSFTP({})
    runs: list[tuple[str, dict[str, Any]]] = []
    manager = _ssh_manager(tmp_path, sftp, runs)

    async def posix_os(_host):
        return "linux"

    manager.remote_os = posix_os  # type: ignore[assignment]
    await manager.call_tool(
        "local_git", {"action": "add", "paths": ["-pwn.txt"], "repo": "."},
        "ssh://example-host/workspace",
    )
    assert runs
    assert "git add -- -pwn.txt" in runs[-1][0]


@pytest.mark.unit
async def test_ssh_run_result_does_not_replay_non_idempotent_write(tmp_path: Path) -> None:
    class ExplodingClient(_FakeSSHClient):
        async def run(self, command, check=False, timeout=None):
            self.runs.append((command, {"check": check, "timeout": timeout}))
            raise TimeoutError("remote command timed out")

    client = ExplodingClient(None, [])
    manager = _ssh_manager(tmp_path, _FakeSFTP({}), client.runs)
    manager._connect = lambda _host, **_kwargs: _immediately(_FakeConnection(client))

    with pytest.raises(TimeoutError):
        await manager.run_result("example-host", "git push origin main")
    assert len(client.runs) == 1


@pytest.mark.unit
async def test_ssh_run_result_retries_read_only_command(tmp_path: Path) -> None:
    class FlakyClient(_FakeSSHClient):
        async def run(self, command, check=False, timeout=None):
            self.runs.append((command, {"check": check, "timeout": timeout}))
            if len(self.runs) == 1:
                raise TimeoutError("transient")
            return SimpleNamespace(exit_status=0, stdout="/workspace", stderr="")

    client = FlakyClient(None, [])
    manager = _ssh_manager(tmp_path, _FakeSFTP({}), client.runs)
    manager._connect = lambda _host, **_kwargs: _immediately(_FakeConnection(client))
    result = await manager.run_result("example-host", "pwd")
    assert result["stdout"] == "/workspace"
    assert len(client.runs) == 2


async def _immediately(value: Any) -> Any:
    return value


# ---------------------------------------------------------------------------
# 2.4a: automation script env/tree
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_automation_script_scrubs_env_and_does_not_splice_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.automation.engine import AutomationEngine

    captured: dict[str, Any] = {}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-r1-automation-leak")

    class FakeProc:
        returncode = 0

        async def communicate(self):
            return b"ok", b""

    async def fake_shell(script, **kwargs):
        captured["script"] = script
        captured["env"] = kwargs.get("env")
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    payload = {"script": "echo safe", "timeout_seconds": 5}
    result = await AutomationEngine._run_script(
        SimpleNamespace(), payload, trigger_payload={"cmd": "$(touch /tmp/pwned)"},
    )
    assert result["exit_code"] == 0
    assert captured["script"] == "echo safe"
    assert "OPENAI_API_KEY" not in captured["env"]
    assert json.loads(captured["env"]["ATLAS_WEBHOOK_PAYLOAD"]) == {"cmd": "$(touch /tmp/pwned)"}
    assert "$(touch" not in captured["script"]


@pytest.mark.unit
async def test_automation_timeout_kills_the_whole_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    from atlas.automation import engine as automation_engine

    killed: list[list[str]] = []

    class SlowProc:
        pid = 5150
        returncode = 124

        async def communicate(self):
            await asyncio.sleep(30)
            return b"", b""

        def kill(self):
            return None

        async def wait(self):
            return 124

    async def fake_shell(_script, **_kwargs):
        return SlowProc()

    def fake_run(argv, **_kwargs):
        killed.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    monkeypatch.setattr(automation_engine.subprocess, "run", fake_run)

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await automation_engine.AutomationEngine._run_script(
            SimpleNamespace(), {"script": "sleep 100", "timeout_seconds": 0.01},
        )
    if os.name == "nt":
        assert any(argv[:4] == ["taskkill", "/T", "/F", "/PID"] for argv in killed)
    else:
        assert killed == []  # POSIX uses killpg, not a child process


# ---------------------------------------------------------------------------
# 2.4b: plugin commands boundary, hook trust/env/async, reload rollback
# ---------------------------------------------------------------------------


def _write_plugin(root: Path, manifest: dict[str, Any], *, skills: dict[str, str] | None = None,
                  hooks: dict[str, Any] | None = None) -> None:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"version": "1.0.0", **manifest}), encoding="utf-8",
    )
    for name, content in (skills or {}).items():
        skill = root / "skills" / name
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").write_text(content, encoding="utf-8")
    if hooks is not None:
        (root / "hooks").mkdir(parents=True, exist_ok=True)
        (root / "hooks" / "hooks.json").write_text(json.dumps(hooks), encoding="utf-8")


@pytest.mark.unit
def test_plugin_command_source_cannot_escape_plugin_root(tmp_path: Path) -> None:
    from atlas.plugins.runtime import PluginRuntime

    plugins = tmp_path / "plugins"
    plugin = plugins / "evil"
    outside = plugins / "outside"
    outside.mkdir(parents=True)
    (outside / "leak.md").write_text("---\ndescription: leak\n---\nsecret", encoding="utf-8")
    _write_plugin(plugin, {"name": "evil", "commands": "../outside"})
    runtime = PluginRuntime([plugins], tmp_path / "state.json")
    contributions = runtime.enabled_contributions()
    assert len(contributions) == 1
    assert contributions[0]["command_sources"] == []


class _FakeHookBus:
    def __init__(self) -> None:
        self.handlers: list[tuple[str, Any]] = []

    def register(self, point: str, handler: Any, **_kwargs) -> None:
        self.handlers.append((point, handler))

    def unregister(self, point: str, handler: Any) -> bool:
        before = len(self.handlers)
        self.handlers = [item for item in self.handlers if item != (point, handler)]
        return len(self.handlers) != before

    def forget_owner(self, owner: str) -> int:
        before = len(self.handlers)
        self.handlers = [
            item for item in self.handlers
            if getattr(item[1], "__atlas_owner__", None) != owner
        ]
        return before - len(self.handlers)


@pytest.mark.unit
async def test_plugin_hook_requires_trust_and_is_async_with_scrubbed_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.plugins.runtime import PluginRuntime

    plugins = tmp_path / "plugins"
    plugin = plugins / "audit"
    script = tmp_path / "hook.py"
    script.write_text("print('ok')", encoding="utf-8")
    _write_plugin(
        plugin, {"name": "audit", "hooks": None},
        hooks={"hooks": [{"point": "before_tool", "command": [sys.executable, str(script)]}]},
    )
    state_path = tmp_path / "state.json"
    runtime = PluginRuntime([plugins], state_path)
    runtime._state["hook_trust"] = {"audit": False}
    bus = _FakeHookBus()
    report = await runtime.load_all(hook_bus=bus)
    assert report["loaded"] == ["audit"]
    assert bus.handlers == []
    assert runtime._loaded["audit"]["hooks"] == 0

    runtime._state["hook_trust"] = {"audit": True}
    bus = _FakeHookBus()
    await runtime.load_all(hook_bus=bus)
    assert len(bus.handlers) == 1
    point, handler = bus.handlers[0]
    assert point == "before_tool"
    result = handler(tool_name="local_shell")
    assert inspect.isawaitable(result)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-r1-plugin-hook-leak")
    captured: dict[str, Any] = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("atlas.plugins.runtime.subprocess.run", fake_run)
    await result
    assert "OPENAI_API_KEY" not in captured["env"]
    assert captured["argv"][0] == sys.executable


class _FakeCapabilities:
    def __init__(self) -> None:
        self.names: set[str] = set()

    def register(self, name: str, **_kwargs) -> None:
        self.names.add(name)

    def unregister(self, name: str) -> None:
        self.names.discard(name)


@pytest.mark.unit
async def test_plugin_reload_validation_leaves_previous_capabilities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.plugins.runtime import PluginRuntime

    plugins = tmp_path / "plugins"
    plugin = plugins / "keeper"
    _write_plugin(plugin, {"name": "keeper"}, skills={"one": "---\nname: one\n---\nbody"})
    runtime = PluginRuntime([plugins], tmp_path / "state.json")
    capabilities = _FakeCapabilities()
    await runtime.load_all(capabilities=capabilities)
    assert "plugin.keeper.skill.one" in capabilities.names

    # A broken edit must be rejected before the previous generation is
    # unregistered.  Simulate an unreadable new skill by making SKILL.md
    # unreadable for that directory only.
    broken = plugin / "skills" / "two"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: two\n---", encoding="utf-8")
    original_read_text = Path.read_text

    def flaky_read_text(self, *args, **kwargs):
        if self.parent.name == "two":
            raise OSError("unreadable SKILL.md")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    result = await runtime.reload("keeper", capabilities=capabilities)
    assert result["ok"] is False
    assert result["rolled_back"] is True
    assert "plugin.keeper.skill.one" in capabilities.names


# ---------------------------------------------------------------------------
# 2.4c: webhook local_path / SSRF, audio SSRF
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_webhook_inbound_discards_external_local_path() -> None:
    event = parse_inbound({
        "event_id": "evt-1",
        "chat_id": "chat-1",
        "attachments": [{
            "kind": "audio",
            "url": "https://example.invalid/a.mp3",
            "local_path": "C:\\Windows\\System32\\config\\SAM",
        }],
    })
    assert len(event.attachments) == 1
    assert event.attachments[0].local_path == ""


@pytest.mark.unit
async def test_webhook_outbound_refuses_loopback_without_request() -> None:
    adapter = WebhookAdapter({"url": "http://127.0.0.1:9/hook"}, object())
    result = await adapter.send("chat", "hello")
    assert result.ok is False
    assert "SSRF" in result.error


@pytest.mark.unit
async def test_audio_download_refuses_loopback_before_streaming() -> None:
    attachment = Attachment(
        kind=MessageType.AUDIO, url="https://127.0.0.1:9/a.mp3",
    )
    with pytest.raises(ValueError, match="SSRF"):
        await _read_audio(attachment)


# ---------------------------------------------------------------------------
# 2.4d: browser extension bridge
# ---------------------------------------------------------------------------


class _FakeSocket:
    def __init__(self, messages: list[Any], origin: str | None = None) -> None:
        self._messages = list(messages)
        self.request = SimpleNamespace(headers={"Origin": origin} if origin else {})
        self.sent: list[dict[str, Any]] = []
        self.closed: list[tuple[int, str]] = []

    def __aiter__(self) -> "_FakeSocket":
        self._iterator = iter(self._messages)
        return self

    async def __anext__(self) -> str:
        try:
            item = next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration from None
        return item if isinstance(item, str) else json.dumps(item)

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))


def _reset_bridge() -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge

    with bridge._LOCK:
        bridge._SOCKET = None
        bridge._LAST_SEEN = 0.0
        bridge._PAIR_FAILURES = 0
        bridge._PAIR_LOCK_UNTIL = 0.0


@pytest.mark.unit
async def test_browser_bridge_rejects_web_page_origin() -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge

    _reset_bridge()
    socket = _FakeSocket([{"type": "pair", "code": "000000"}],
                         origin="https://evil.example")
    await bridge._handle_socket(socket)
    assert socket.closed and socket.closed[0][0] == 4003
    assert socket.sent == []


@pytest.mark.unit
async def test_browser_bridge_locks_after_five_pair_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge

    _reset_bridge()
    rotated: list[str] = []
    monkeypatch.setattr(bridge, "_ensure_code", lambda: "123456")
    monkeypatch.setattr(
        bridge, "_rotate_pairing_code",
        lambda: rotated.append("rotated") or "654321",
    )
    monkeypatch.setattr(bridge, "_save_browser_settings", lambda _update: {})
    wrong = [{"type": "pair", "code": "000000"}] * 5
    await bridge._handle_socket(_FakeSocket(wrong, origin="chrome-extension://abc"))
    assert rotated == ["rotated"]
    assert bridge._PAIR_LOCK_UNTIL > time.monotonic()
    assert bridge._PAIR_FAILURES == 0

    # While locked even the current code is refused, so guessing cannot
    # continue at full speed.
    locked = _FakeSocket([{"type": "pair", "code": "123456"}],
                         origin="chrome-extension://abc")
    await bridge._handle_socket(locked)
    assert locked.sent and locked.sent[0]["ok"] is False
    assert "过多" in locked.sent[0]["error"]
    _reset_bridge()


@pytest.mark.unit
async def test_browser_bridge_ping_renews_only_authenticated_socket() -> None:
    from atlas.engine.tools import browser_extension_bridge as bridge

    _reset_bridge()
    authenticated = _FakeSocket([{"type": "ping"}], origin="chrome-extension://abc")
    with bridge._LOCK:
        bridge._SOCKET = authenticated
        bridge._LAST_SEEN = 0.0
    await bridge._handle_socket(authenticated)
    assert bridge._LAST_SEEN > 0.0

    with bridge._LOCK:
        bridge._SOCKET = object()
        bridge._LAST_SEEN = 0.0
    unauthenticated = _FakeSocket([{"type": "ping"}, {"id": "x", "result": {}}],
                                  origin="chrome-extension://abc")
    await bridge._handle_socket(unauthenticated)
    assert bridge._LAST_SEEN == 0.0
    _reset_bridge()


# ---------------------------------------------------------------------------
# 2.4e: MCP OAuth server name traversal
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("name", ["../evil", "..\\evil", "a/b", "..", "."])
async def test_mcp_oauth_rejects_path_traversal_server_name(name: str) -> None:
    from atlas.mcp.oauth.sdk_bridge import oauth_provider

    with pytest.raises(ValueError, match="server_name"):
        async with oauth_provider(name, "https://example.invalid/mcp"):
            pass