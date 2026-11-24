"""W9-5: persistent-shell kernel tools and shutdown reclamation."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from atlas.engine.kernel.w9_tools import (
    aclose_persistent_shell_manager,
    dispatch_w9_tool,
    get_persistent_shell_manager,
    set_persistent_shell_manager,
)
from atlas.tools.persistent_shell import PersistentShellManager


def _runtime(workspace: str = "", **overrides):
    values = {
        "conversation_id": "conv-1",
        "run_id": "run-1",
        "workspace": workspace,
        "tool_allow": None,
        "tool_deny": [],
        "read_only": False,
        "mode": "act",
        "tool_mode": "native",
        "cancel_event": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.unit
async def test_shell_exec_persists_state_and_reset_closes(tmp_path: Path) -> None:
    manager = PersistentShellManager(command_timeout=20, idle_ttl_seconds=60)
    set_persistent_shell_manager(manager)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bash = shutil.which("bash") or "C:/Program Files/Git/bin/bash.exe"
    try:
        first = await dispatch_w9_tool(
            "persistent_shell_exec",
            {"command": "export ATLAS_W9=hello", "shell": "bash", "session": "s1"},
            runtime=_runtime(str(workspace)), event_queue=asyncio.Queue(),
        )
        assert first is not None and not first.get("is_error"), first
        second = await dispatch_w9_tool(
            "persistent_shell_exec",
            {"command": "echo $ATLAS_W9", "shell": "bash", "session": "s1"},
            runtime=_runtime(str(workspace)), event_queue=asyncio.Queue(),
        )
        assert second is not None and "hello" in second["data"]["stdout"]
        sessions = await dispatch_w9_tool(
            "persistent_shell_list", {}, runtime=_runtime(str(workspace)),
            event_queue=asyncio.Queue(),
        )
        assert sessions is not None and sessions["data"]["sessions"]
        pid = sessions["data"]["sessions"][0]["pid"]
        assert psutil.Process(pid).is_running()
        reset = await dispatch_w9_tool(
            "persistent_shell_reset",
            {"session": "s1", "shell": "bash"},
            runtime=_runtime(str(workspace)), event_queue=asyncio.Queue(),
        )
        assert reset is not None and reset["data"]["closed"] is True
        assert not psutil.pid_exists(pid)
        assert bash
    finally:
        await manager.aclose_all()
        set_persistent_shell_manager(None)


@pytest.mark.unit
async def test_shell_denied_outside_workspace_and_read_only(tmp_path: Path) -> None:
    manager = PersistentShellManager(command_timeout=20)
    set_persistent_shell_manager(manager)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    try:
        escaped = await dispatch_w9_tool(
            "persistent_shell_exec",
            {"command": "cd ..", "shell": "bash", "session": "escape"},
            runtime=_runtime(str(workspace)), event_queue=asyncio.Queue(),
        )
        assert escaped is not None and escaped.get("is_error") is True
        assert escaped.get("outcome") == "denied"
        read_only = await dispatch_w9_tool(
            "persistent_shell_exec",
            {"command": "echo nope", "shell": "bash"},
            runtime=_runtime(str(workspace), read_only=True), event_queue=asyncio.Queue(),
        )
        assert read_only is not None and read_only.get("outcome") == "denied"
    finally:
        await manager.aclose_all()
        set_persistent_shell_manager(None)


@pytest.mark.unit
async def test_shutdown_closer_reclaims_all_sessions() -> None:
    manager = PersistentShellManager(command_timeout=20)
    set_persistent_shell_manager(manager)
    try:
        result = manager.exec_command("s1", "echo ready", shell_kind="bash")
        assert result.exit_code == 0
        pids = [item["pid"] for item in manager.list_sessions()]
        assert pids
        closed = await aclose_persistent_shell_manager()
        assert closed >= 1
        for pid in pids:
            assert not psutil.pid_exists(pid)
    finally:
        set_persistent_shell_manager(None)


@pytest.mark.unit
def test_no_manager_created_on_shutdown_when_unused(monkeypatch) -> None:
    import atlas.engine.kernel.w9_tools as tools

    monkeypatch.setattr(tools, "_shell_manager", None)
    assert asyncio.run(aclose_persistent_shell_manager()) == 0
    assert get_persistent_shell_manager() is not None
    set_persistent_shell_manager(None)