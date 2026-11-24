"""W9-5 part 1 acceptance: persistent stateful shell sessions on real Windows shells.

Every test spawns actual Git bash / PowerShell processes and tears them down in
the fixture, asserting with psutil that no pid survived the close.
"""

from __future__ import annotations

import dataclasses
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil
import pytest

from atlas.tools.persistent_shell import (
    PersistentShellError,
    PersistentShellManager,
    ShellCommandDenied,
    ShellCommandResult,
    ShellSessionLimitError,
    ShellTimeoutError,
    ShellUnavailableError,
)

pytestmark = pytest.mark.unit

_GIT_BASH_FALLBACK = Path(r"C:\Program Files\Git\bin\bash.exe")


def _bash_path() -> str:
    found = shutil.which("bash")
    if found:
        return found
    assert _GIT_BASH_FALLBACK.is_file(), "W9-5 requires Git bash on this host"
    return str(_GIT_BASH_FALLBACK)


def _pwsh_path() -> str:
    found = shutil.which("pwsh") or shutil.which("powershell")
    assert found, "W9-5 requires PowerShell on this host"
    return found


def _pid_running(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _assert_pids_dead(pids: list[int], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_pid_running(pid) for pid in pids):
            return
        time.sleep(0.05)
    running = [pid for pid in pids if _pid_running(pid)]
    assert not running, f"persistent shell orphans still running: {running}"


def _session_pids(manager: PersistentShellManager) -> list[int]:
    return [entry["pid"] for entry in manager.list_sessions()]


@pytest.fixture(scope="session")
def shell_paths() -> dict[str, str]:
    return {"bash": _bash_path(), "pwsh": _pwsh_path()}


@pytest.fixture()
def manager_factory(
    shell_paths: dict[str, str],
) -> Callable[..., PersistentShellManager]:
    created: list[PersistentShellManager] = []

    def make(**kwargs: Any) -> PersistentShellManager:
        kwargs.setdefault("shell_paths", shell_paths)
        manager = PersistentShellManager(**kwargs)
        created.append(manager)
        return manager

    yield make

    for manager in created:
        pids = [entry["pid"] for entry in manager.list_sessions()]
        manager.close_all()
        for pid in pids:
            assert not _pid_running(pid), f"orphan persistent shell pid {pid} after teardown"


class _ManualClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_public_contract() -> None:
    for exc_type in (
        ShellSessionLimitError,
        ShellTimeoutError,
        ShellUnavailableError,
        ShellCommandDenied,
    ):
        assert issubclass(exc_type, PersistentShellError)
    denied = ShellCommandDenied("policy says no")
    assert denied.detail == "policy says no"
    assert str(denied) == "policy says no"
    expected = {
        "session_key",
        "shell_kind",
        "stdout",
        "stderr",
        "exit_code",
        "cwd",
        "duration_ms",
        "timed_out",
    }
    assert set(ShellCommandResult.__dataclass_fields__) == expected
    result = ShellCommandResult(
        session_key="k",
        shell_kind="bash",
        stdout="",
        stderr="",
        exit_code=0,
        cwd="C:\\",
        duration_ms=1.0,
        timed_out=False,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.exit_code = 1


def test_bash_persists_env_cwd_and_functions(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    first = manager.exec_command("main", "export ATLAS_WS=hello", shell_kind="bash")
    assert first.exit_code == 0
    assert first.timed_out is False

    echoed = manager.exec_command("main", 'echo "$ATLAS_WS"', shell_kind="bash")
    assert echoed.stdout.strip() == "hello"

    subdir = tmp_path / "sub dir"
    subdir.mkdir()
    cd_path = str(subdir).replace("\\", "/")
    moved = manager.exec_command("main", f'cd "{cd_path}"', shell_kind="bash")
    assert moved.exit_code == 0

    where = manager.exec_command("main", "pwd", shell_kind="bash")
    assert Path(where.cwd) == subdir
    assert where.stdout.strip().replace("/", "\\").lower().endswith("sub dir")

    defined = manager.exec_command("main", 'atlas_greet() { echo "hi-$1"; }', shell_kind="bash")
    assert defined.exit_code == 0
    called = manager.exec_command("main", "atlas_greet there", shell_kind="bash")
    assert called.stdout.strip() == "hi-there"

    pids = _session_pids(manager)
    assert len(pids) == 1
    assert manager.close_all() == 1
    _assert_pids_dead(pids)


def test_bash_preserves_exit_code_and_separates_stderr(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    failed = manager.exec_command("b", "bash -c 'exit 3'", shell_kind="bash")
    assert failed.exit_code == 3
    assert failed.timed_out is False

    mixed = manager.exec_command("b", "echo to-stdout; echo to-stderr >&2", shell_kind="bash")
    assert mixed.stdout.strip() == "to-stdout"
    assert mixed.stderr.strip() == "to-stderr"

    pids = _session_pids(manager)
    manager.close_all()
    _assert_pids_dead(pids)


def test_reset_closes_one_session_and_clears_its_state(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    manager.exec_command("keep", "echo keep", shell_kind="bash")
    manager.exec_command("drop", "export ATLAS_TMP=1", shell_kind="bash")
    pids = {entry["session_key"]: entry["pid"] for entry in manager.list_sessions()}
    assert set(pids) == {"keep", "drop"}

    assert manager.reset("keep", shell_kind="pwsh") is False
    assert manager.reset("drop") is True
    _assert_pids_dead([pids["drop"]])
    assert _pid_running(pids["keep"])
    assert manager.reset("drop") is False
    assert [entry["session_key"] for entry in manager.list_sessions()] == ["keep"]

    recreated = manager.exec_command("drop", "echo $ATLAS_TMP", shell_kind="bash")
    assert recreated.stdout.strip() == ""
    new_pid = next(
        entry["pid"] for entry in manager.list_sessions() if entry["session_key"] == "drop"
    )
    assert new_pid != pids["drop"]

    remaining = _session_pids(manager)
    manager.close_all()
    _assert_pids_dead([pids["drop"], *remaining])


def test_bash_timeout_kills_tree_and_next_exec_recovers(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    ready = manager.exec_command("slow", "echo ready", shell_kind="bash")
    assert ready.exit_code == 0
    pids = _session_pids(manager)
    assert len(pids) == 1

    started = time.monotonic()
    timed = manager.exec_command("slow", "bash -c 'sleep 5'", shell_kind="bash", timeout=0.5)
    elapsed = time.monotonic() - started
    assert timed.timed_out is True
    assert timed.exit_code == -1
    assert elapsed < 4.0
    _assert_pids_dead(pids)
    assert manager.list_sessions() == []

    recovered = manager.exec_command("slow", "echo recovered", shell_kind="bash")
    assert recovered.stdout.strip() == "recovered"
    new_pids = _session_pids(manager)
    assert len(new_pids) == 1
    assert new_pids[0] != pids[0]
    manager.close_all()
    _assert_pids_dead(pids + new_pids)


def test_pwsh_persists_env_and_location(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    first = manager.exec_command("ps", "$env:ATLAS_WS='hello'", timeout=20)
    assert first.exit_code == 0
    assert first.timed_out is False

    echoed = manager.exec_command("ps", "Write-Output $env:ATLAS_WS", timeout=20)
    assert echoed.stdout.strip() == "hello"

    subdir = tmp_path / "ps sub"
    subdir.mkdir()
    moved = manager.exec_command("ps", f"Set-Location -LiteralPath '{subdir}'", timeout=20)
    assert moved.exit_code == 0

    where = manager.exec_command("ps", "Write-Output (Get-Location).Path", timeout=20)
    assert Path(where.stdout.strip()) == subdir
    assert Path(where.cwd) == subdir

    defined = manager.exec_command(
        "ps", "function Get-AtlasTag { param($v) return ('tag-' + $v) }", timeout=20
    )
    assert defined.exit_code == 0
    called = manager.exec_command("ps", "Get-AtlasTag go", timeout=20)
    assert called.stdout.strip() == "tag-go"

    pids = _session_pids(manager)
    assert len(pids) == 1
    manager.close_all()
    _assert_pids_dead(pids)


def test_pwsh_reports_native_exit_code_and_stderr(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    failed = manager.exec_command("ps", "cmd /c exit 7", timeout=20)
    assert failed.exit_code == 7
    assert failed.timed_out is False

    missing = manager.exec_command(
        "ps", "Get-ChildItem -LiteralPath 'C:\\__atlas_w9_5_missing__'", timeout=20
    )
    assert missing.exit_code == 1
    assert missing.stderr.strip()
    assert missing.stdout.strip() == ""

    pids = _session_pids(manager)
    manager.close_all()
    _assert_pids_dead(pids)


def test_pwsh_timeout_kills_tree_and_next_exec_recovers(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    ready = manager.exec_command("ps", "Write-Output ready", timeout=20)
    assert ready.exit_code == 0
    pids = _session_pids(manager)
    assert len(pids) == 1

    started = time.monotonic()
    timed = manager.exec_command("ps", "Start-Sleep -Seconds 5", timeout=0.5)
    elapsed = time.monotonic() - started
    assert timed.timed_out is True
    assert timed.exit_code == -1
    assert elapsed < 4.0
    _assert_pids_dead(pids)
    assert manager.list_sessions() == []

    recovered = manager.exec_command("ps", "Write-Output recovered", timeout=20)
    assert recovered.stdout.strip() == "recovered"
    new_pids = _session_pids(manager)
    assert len(new_pids) == 1
    assert new_pids[0] != pids[0]
    manager.close_all()
    _assert_pids_dead(pids + new_pids)


def test_session_limit_rejects_new_shell_without_evicting(tmp_path, manager_factory) -> None:
    manager = manager_factory(max_sessions=1, workspace_root=tmp_path)
    first = manager.exec_command("one", "echo one", shell_kind="bash")
    assert first.exit_code == 0
    pids = _session_pids(manager)
    assert len(pids) == 1

    with pytest.raises(ShellSessionLimitError) as caught:
        manager.exec_command("two", "echo two", shell_kind="bash")
    message = str(caught.value)
    assert "limit" in message.lower()
    assert "'one'" in message
    assert "'two'" in message

    assert _session_pids(manager) == pids
    assert _pid_running(pids[0])
    manager.close_all()
    _assert_pids_dead(pids)


def test_idle_ttl_reaps_sessions_with_injected_clock(tmp_path, manager_factory) -> None:
    clock = _ManualClock()
    manager = manager_factory(idle_ttl_seconds=30.0, clock=clock, workspace_root=tmp_path)
    manager.exec_command("ttl", "echo alive", shell_kind="bash")
    pids = _session_pids(manager)
    assert len(pids) == 1

    clock.now += 29.0
    sessions = manager.list_sessions()
    assert len(sessions) == 1
    assert 28.0 <= sessions[0]["idle_seconds"] <= 30.0

    clock.now += 2.0
    assert manager.list_sessions() == []
    _assert_pids_dead(pids)

    respawned = manager.exec_command("ttl", "echo fresh", shell_kind="bash")
    assert respawned.exit_code == 0
    new_pids = _session_pids(manager)
    assert len(new_pids) == 1
    assert new_pids[0] != pids[0]
    manager.close_all()
    _assert_pids_dead(pids + new_pids)


def test_workspace_boundary_and_missing_cwd_are_denied(tmp_path, manager_factory) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    manager = manager_factory(workspace_root=workspace)

    with pytest.raises(ShellCommandDenied) as boundary:
        manager.exec_command("w", "echo nope", shell_kind="bash", cwd=str(outside))
    assert "outside" in boundary.value.detail.lower()
    assert manager.list_sessions() == []

    with pytest.raises(ShellCommandDenied) as missing:
        manager.exec_command("w", "echo nope", shell_kind="bash", cwd=str(workspace / "gone"))
    assert "existing directory" in missing.value.detail
    assert manager.list_sessions() == []

    inside = workspace / "inner"
    inside.mkdir()
    ok = manager.exec_command("w", "pwd", shell_kind="bash", cwd=str(inside))
    assert ok.exit_code == 0
    assert Path(ok.cwd) == inside

    pids = _session_pids(manager)
    manager.close_all()
    _assert_pids_dead(pids)


def test_validator_can_deny_and_allow(tmp_path, manager_factory) -> None:
    calls: list[tuple[str, str]] = []

    def validator(command: str, cwd: str) -> tuple[bool, str]:
        calls.append((command, cwd))
        if "forbidden" in command:
            return False, "forbidden by test policy"
        return True, ""

    manager = manager_factory(validator=validator, workspace_root=tmp_path)
    with pytest.raises(ShellCommandDenied) as caught:
        manager.exec_command("v", "echo forbidden", shell_kind="bash")
    assert caught.value.detail == "forbidden by test policy"
    assert manager.list_sessions() == []
    assert calls and calls[-1][0] == "echo forbidden"
    assert Path(calls[-1][1]) == Path(tmp_path).resolve()

    allowed = manager.exec_command("v", "echo allowed", shell_kind="bash")
    assert allowed.stdout.strip() == "allowed"
    pids = _session_pids(manager)
    manager.close_all()
    _assert_pids_dead(pids)

    def raising_validator(command: str, cwd: str) -> object:
        raise ShellCommandDenied("raised directly")

    raising_manager = manager_factory(validator=raising_validator)
    with pytest.raises(ShellCommandDenied) as raised:
        raising_manager.exec_command("r", "echo blocked", shell_kind="bash")
    assert raised.value.detail == "raised directly"
    assert raising_manager.list_sessions() == []


def test_default_validator_denies_destructive_command(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    with pytest.raises(ShellCommandDenied) as caught:
        manager.exec_command("guard", "rm -rf /", shell_kind="bash")
    assert caught.value.detail
    assert "delete" in caught.value.detail.lower()
    assert manager.list_sessions() == []


async def test_async_api_and_context_manager_close_everything(tmp_path, manager_factory) -> None:
    manager = manager_factory(workspace_root=tmp_path)
    async with manager as active:
        assert active is manager
        result = await active.aexec_command("async", "echo async-ok", shell_kind="bash")
        assert result.stdout.strip() == "async-ok"
        second = await active.aexec_command("async", "echo still-there", shell_kind="bash")
        assert second.stdout.strip() == "still-there"
        pids = _session_pids(active)
        assert len(pids) == 1

    assert manager.list_sessions() == []
    _assert_pids_dead(pids)
