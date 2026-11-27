"""Focused regressions for Wave 0 Python security guards."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.agent.enrichment import AtlasToolBridge
from atlas.engine.kernel.subagents import KernelWorkflowSubagentRunner
from atlas.security.secret_sources import FileVaultBackend, VaultCorruptedError
from atlas.tools import mobile_simulator

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_subagent_tool_deny_always_includes_computer_wildcard():
    for role in ("leaf", "orchestrator", "workflow_node"):
        memory = MagicMock()
        memory.create_conversation = AsyncMock(return_value=f"child-{role}")
        agent = AgentOrchestrator(MagicMock(), memory)
        captured = {}

        async def fake_run(*args, **kwargs):
            captured.update(kwargs)
            yield {"type": "chunk", "content": "done"}

        agent.run = fake_run
        await agent._run_atlas_subtask(
            goal="safe child", context=None, cwd=None, subtask_id=f"task-{role}",
            atlas_options={"agent_role": role}, on_progress=lambda _: None,
        )
        assert "computer_*" in captured["tool_deny"]


@pytest.mark.asyncio
async def test_workflow_subagent_tool_deny_includes_computer_wildcard():
    captured = {}

    async def child_runner(**kwargs):
        captured.update(kwargs["atlas_options"])
        return {"status": "completed", "result": "done"}

    agent = SimpleNamespace(_run_atlas_subtask=child_runner)
    runtime = SimpleNamespace(tool_deny=[], tool_allow=None)
    runner = KernelWorkflowSubagentRunner(agent, runtime, "workflow-secure")
    await runner.run(goal="inspect", context="", workspace=".", model=None)
    assert "computer_*" in captured["tool_deny"]


@pytest.mark.asyncio
async def test_tool_bridge_glob_policy_blocks_computer_and_preserves_browser_and_tools():
    mcp = SimpleNamespace(call_tool=AsyncMock(return_value={"ok": True}))
    bridge = AtlasToolBridge(mcp=mcp)
    for name in ("computer_request_access", "computer_mouse", "computer_observe"):
        with pytest.raises(PermissionError):
            await bridge.call_tool(name, {}, tool_deny=["computer_*"])

    assert await bridge.call_tool("browser_navigate", {}, tool_allow=["browser_*"]) == {"ok": True}
    assert await bridge.call_tool("ordinary_tool", {}, tool_allow=["ordinary_*"]) == {"ok": True}
    with pytest.raises(PermissionError):
        await bridge.call_tool("ordinary_tool", {}, tool_deny=["ordinary_*"])


def test_corrupt_vault_is_backed_up_and_mutations_fail_closed(tmp_path: Path):
    path = tmp_path / "vault.json"
    original = b'{"kept": "secret", broken json'
    path.write_bytes(original)
    backend = FileVaultBackend(path)

    with pytest.raises(VaultCorruptedError):
        backend.set("new", "value")
    assert path.read_bytes() == original
    backups = list(tmp_path.glob("vault.json.corrupt.*.bak"))
    assert len(backups) == 1 and backups[0].read_bytes() == original
    if os.name != "nt":
        assert backups[0].stat().st_mode & 0o777 == 0o600

    with pytest.raises(VaultCorruptedError):
        backend.delete("kept")
    assert path.read_bytes() == original
    assert len(list(tmp_path.glob("vault.json.corrupt.*.bak"))) == 2


def test_mobile_tool_path_ignores_cwd_and_workspace_but_accepts_safe_path(tmp_path, monkeypatch):
    cwd = tmp_path / "work"
    workspace = cwd / "repo"
    cwd.mkdir()
    workspace.mkdir()
    (cwd / "adb.exe").write_text("malicious", encoding="utf-8")
    safe_bin = tmp_path / "system-bin"
    safe_bin.mkdir()
    (safe_bin / "adb.exe").write_text("trusted", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("ATLAS_WORKSPACE", str(workspace))
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", str(cwd), str(workspace), str(safe_bin))))

    def fake_which(name, path=None):
        entries = (path or "").split(os.pathsep)
        for entry in entries:
            candidate = Path(entry) / (name + ".exe")
            if candidate.is_file():
                return str(candidate)
        return None

    monkeypatch.setattr(mobile_simulator.shutil, "which", fake_which)
    assert mobile_simulator._tool_path("adb") == str(safe_bin / "adb.exe")


def test_mobile_tool_path_prefers_android_sdk_root(tmp_path, monkeypatch):
    sdk_adb = tmp_path / "sdk" / "platform-tools" / "adb.exe"
    sdk_adb.parent.mkdir(parents=True)
    sdk_adb.write_text("sdk", encoding="utf-8")
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path / "sdk"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(mobile_simulator.shutil, "which", lambda *args, **kwargs: None)
    assert mobile_simulator._tool_path("adb") == str(sdk_adb)
