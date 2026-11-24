"""W5-4 execution wiring: the sandbox modules on the real tool path.

Acceptance for Wave 5 §4.3, exercised through
:meth:`atlas.tools.local_execution.LocalExecutionRuntime.call_tool` (the entry
``atlas.agent.tool_node`` dispatches every ``local_*`` tool through):

1. ``fs_sandbox`` denies an out-of-workspace write and a real NTFS junction
   escape;
2. ``patch_text`` applies a hunk, and a context conflict publishes nothing;
3. a high-risk shell command goes precheck -> ApprovalService -> reject/allow,
   with execution happening only after an allow;
4. a timed-out process group leaves no surviving child process.

Windows-only cases skip on other hosts; the filesystem fence cases run
everywhere with the platform's path dialect.
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from atlas.safety.approval_service import ApprovalService
from atlas.tools.local_execution import LocalExecutionRuntime

pytestmark = pytest.mark.unit

workspace_only = pytest.mark.skipif(
    sys.platform != "win32", reason="the confined-execution / junction cases are Windows-only"
)


def _runtime() -> LocalExecutionRuntime:
    return LocalExecutionRuntime()


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / f"ws-{uuid.uuid4().hex[:6]}"
    workspace.mkdir()
    return workspace


def _isolated_workspace_args(workspace: Path, **extra: object) -> dict[str, object]:
    """Workspace-write with no ambient temp grant (so siblings are outside)."""
    return {
        "_atlas_workspace": str(workspace),
        "_atlas_sandbox_mode": "workspace-write",
        "_atlas_temp_roots": [],
        **extra,
    }


class _ServiceApproval:
    """A real ``ApprovalService`` as the runtime's approval hook.

    ``decision`` may be a string (settle every ask the same way) or a mapping
    whose keys are the ask ``operation`` (``sandbox_precheck`` /
    ``sandbox_escalation``).
    """

    def __init__(self, decision: dict[str, str] | str) -> None:
        self.decision = decision
        self.records: list[dict] = []
        self.service = ApprovalService(
            default_policy="ask", audit=self.records.append,
        )
        self.session_id = f"w5-{uuid.uuid4().hex}"

    def _answer(self, operation: str) -> str:
        if isinstance(self.decision, str):
            return self.decision
        return self.decision.get(operation, "deny")

    async def __call__(
        self, kind: str, tool: str, arguments: dict, reason: str, risk: str, operation: str,
    ) -> str:
        answer = self._answer(operation)

        async def settle() -> None:
            for _ in range(500):
                pending = self.service.pending_ids(self.session_id)
                if pending:
                    await self.service.decide(pending[0], answer)
                    return
                await asyncio.sleep(0.005)

        settler = asyncio.create_task(settle())
        try:
            outcome = await self.service.request(
                tool_name=tool,
                session_id=self.session_id,
                call_id=f"{kind}:{tool}:{uuid.uuid4().hex[:6]}",
                reason=reason,
                timeout=5,
                operation=operation,
                risk=risk,
                arguments=arguments,
            )
        finally:
            settler.cancel()
            await asyncio.gather(settler, return_exceptions=True)
        return str(outcome)


# --- 1. filesystem fence through the real tool entry ------------------------


@pytest.mark.asyncio
async def test_fs_sandbox_denies_an_out_of_workspace_write(tmp_path: Path):
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "escaped.txt"
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "write", "path": str(target), "content": "escaped",
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()

    assert result["is_error"] is True
    assert result["data"]["sandbox_denied"] is True
    assert result["data"]["can_escalate"] is True
    assert result["data"]["sandbox_diagnosis"]["category"] == "policy_denial"
    assert "[sandbox: file access denied under workspace-write mode]" in result["content"][0]["text"]
    assert not target.exists()


@pytest.mark.asyncio
@workspace_only
async def test_fs_sandbox_denies_a_real_junction_escape(tmp_path: Path):
    workspace = _workspace(tmp_path)
    outside = tmp_path / "junction-target"
    outside.mkdir()
    link = workspace / "link"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if created.returncode != 0 or not link.exists():
        pytest.skip(f"cannot create a directory junction here: {created.stderr or created.stdout}")

    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "write", "path": str(link / "via-junction.txt"), "content": "nope",
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()

    assert result["is_error"] is True
    assert result["data"]["sandbox_denied"] is True
    assert not (outside / "via-junction.txt").exists()
    # The denial names the resolved target, not the innocent spelling.
    assert str(outside).casefold() in str(
        result["data"]["sandbox_diagnosis"]["blocked_path"]
    ).casefold()


@pytest.mark.asyncio
async def test_reads_stay_available_outside_the_workspace(tmp_path: Path):
    workspace = _workspace(tmp_path)
    outside = tmp_path / "readable.txt"
    outside.write_text("readable", encoding="utf-8")
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "read", "path": str(outside),
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()
    assert result["is_error"] is False
    assert "readable" in result["data"]["content"]


# --- 2. patch_text ----------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_text_applies_a_unified_hunk_atomically(tmp_path: Path):
    workspace = _workspace(tmp_path)
    target = workspace / "note.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    patch = (
        "--- a/note.txt\n"
        "+++ b/note.txt\n"
        "@@ -1,3 +1,4 @@\n"
        " alpha\n"
        "-beta\n"
        "+BETA\n"
        " gamma\n"
        "+delta\n"
    )
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "patch", "path": str(target), "patch": patch,
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()

    assert result["is_error"] is False, result
    assert result["data"]["hunks_applied"] == 1
    assert result["data"]["lines_added"] == 2
    assert result["data"]["lines_removed"] == 1
    assert target.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\ndelta\n"
    # No sibling temp file survived the atomic publish.
    assert [item.name for item in workspace.iterdir() if ".atlas-fs-" in item.name] == []


@pytest.mark.asyncio
async def test_patch_text_accepts_line_number_drift(tmp_path: Path):
    workspace = _workspace(tmp_path)
    target = workspace / "drift.txt"
    target.write_text("zero\nalpha\nbeta\ngamma\n", encoding="utf-8")
    # The hunk claims line 1, but the context lives at line 2.
    patch = "@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n"
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "patch", "path": str(target), "patch": patch,
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()
    assert result["is_error"] is False, result
    assert result["data"]["drifted_hunks"] == 1
    assert target.read_text(encoding="utf-8") == "zero\nalpha\nBETA\ngamma\n"


@pytest.mark.asyncio
async def test_patch_text_context_conflict_leaves_the_file_untouched(tmp_path: Path):
    workspace = _workspace(tmp_path)
    target = workspace / "conflict.txt"
    original = "alpha\nbeta\ngamma\n"
    target.write_text(original, encoding="utf-8")
    patch = "@@ -2,2 +2,2 @@\n not-beta\n-not-gamma\n+changed\n"
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_file", {
            "action": "patch", "path": str(target), "patch": patch,
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()

    assert result["is_error"] is True
    assert "FsPatchError" in result["data"]["error"]
    assert target.read_text(encoding="utf-8") == original


# --- 3. precheck -> ApprovalService ----------------------------------------


def _encoded_powershell(script: str) -> str:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return f"powershell -NoProfile -EncodedCommand {encoded}"


@pytest.mark.asyncio
async def test_high_risk_shell_precheck_routes_through_approval_service(tmp_path: Path):
    # -EncodedCommand is one of the static precheck labels; the script itself is
    # benign (it only writes a marker inside the call's cwd).
    marker = tmp_path / "ran.txt"
    script = f"Set-Content -LiteralPath '{str(marker).replace(chr(92), '/')}' -Value ran"
    command = _encoded_powershell(script)
    runtime = _runtime()
    approval = _ServiceApproval({"sandbox_precheck": "deny"})
    try:
        denied = await runtime.call_tool(
            "local_shell",
            {"shell": "cmd", "command": command, "cwd": str(tmp_path)},
            approval=approval,
        )
    finally:
        await runtime.shutdown()

    assert denied["is_error"] is True
    assert denied["data"]["sandbox_approval_outcome"] == "rejected"
    assert "encoded_execution" in str(denied["data"]["sandbox_precheck"]["labels"])
    assert not marker.exists()
    asks = [record for record in approval.records if record.get("event") == "requested"]
    assert asks, approval.records
    assert asks[0]["operation"] == "sandbox_precheck"
    assert asks[0]["tool"] == "local_shell"
    assert asks[0]["risk"] in {"high", "critical"}

    runtime = _runtime()
    approval = _ServiceApproval({"sandbox_precheck": "allow"})
    try:
        allowed = await runtime.call_tool(
            "local_shell",
            {"shell": "cmd", "command": command, "cwd": str(tmp_path)},
            approval=approval,
        )
    finally:
        await runtime.shutdown()

    assert allowed["is_error"] is False, allowed
    assert allowed["data"]["exit_code"] == 0
    assert marker.exists()
    assert marker.read_text(encoding="utf-8").strip() == "ran"


@pytest.mark.asyncio
@workspace_only
async def test_workspace_write_shell_denies_an_escape_and_reports_it(tmp_path: Path):
    from atlas.safety.windows_acl_sandbox import windows_acl_available

    if not windows_acl_available():
        pytest.skip("this host cannot build a write-restricted token")
    workspace = _workspace(tmp_path)
    outside = tmp_path / "shell-outside"
    outside.mkdir()
    target = outside / "shell-escape.txt"
    runtime = _runtime()
    try:
        result = await runtime.call_tool(
            "local_shell",
            {
                "shell": "powershell",
                "command": f"Set-Content -LiteralPath '{target}' -Value escaped",
                "cwd": str(workspace),
                **_isolated_workspace_args(workspace),
            },
            approval=None,
        )
    finally:
        await runtime.shutdown()

    assert result["is_error"] is True, result
    assert result["data"].get("sandbox_denied") is True
    assert result["data"]["sandbox_diagnosis"]["category"] == "policy_denial"
    assert result["data"]["sandbox_permissions"] == "workspace-write"
    assert not target.exists()


# --- 4. process-tree termination -------------------------------------------


def _pid_is_alive(pid: int) -> bool:
    if sys.platform == "win32":
        completed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False,
        )
        output = (completed.stdout or "").strip()
        # Locale-independent: a live row carries the quoted pid column; a dead
        # pid yields an empty result or a localized "no tasks" INFO line.
        return f'"{pid}"' in output
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.mark.asyncio
async def test_timeout_terminates_the_process_tree_without_orphans(tmp_path: Path):
    marker = tmp_path / "child-survived.txt"
    child_code = (
        "import time,pathlib; time.sleep(4); "
        f"pathlib.Path({str(marker)!r}).write_text('alive')"
    )
    parent_code = (
        "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c',"
        f"{child_code!r}]); print('child-pid=' + str(p.pid), flush=True); time.sleep(60)"
    )
    runtime = _runtime()
    started = await runtime.call_tool(
        "local_process",
        {
            "action": "start", "executable": sys.executable,
            "args": ["-u", "-c", parent_code], "cwd": str(tmp_path),
            "detached": True, "keep_stdin": True,
        },
        run_id="w5-tree",
    )
    execution_id = started["data"]["execution_id"]
    child_pid = None
    for _ in range(100):
        output = await runtime.call_tool(
            "local_process",
            {"action": "read", "execution_id": execution_id, "stream": "stdout"},
            run_id="w5-tree",
        )
        text = output["data"]["text"]
        if "child-pid=" in text:
            child_pid = int(text.split("child-pid=")[1].split()[0])
            break
        await asyncio.sleep(0.05)
    assert child_pid is not None
    assert _pid_is_alive(child_pid)
    if sys.platform == "win32":
        # The tree is held by a real kill-on-close Job, not only a process group.
        record = runtime._processes[execution_id]
        assert record.job_handle is not None
        assert record.job_handle.closed is False

    timed_out = await runtime.call_tool(
        "local_process",
        {"action": "wait", "execution_id": execution_id, "timeout": 0.5},
        run_id="w5-tree",
    )
    assert timed_out["data"]["timed_out"] is True
    assert timed_out["data"]["state"] == "timed_out"

    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline and _pid_is_alive(child_pid):
        await asyncio.sleep(0.1)
    await runtime.shutdown()

    assert _pid_is_alive(child_pid) is False
    assert marker.exists() is False
    if sys.platform == "win32":
        assert runtime._processes[execution_id].job_handle is None


@pytest.mark.asyncio
@workspace_only
async def test_msys_bash_reports_its_unconfined_boundary_instead_of_lying(tmp_path: Path):
    """Git Bash cannot run under the restricted token; the result must fail closed.

    R1-3 turned the old "run it unconfined and attach a sandbox_note" behaviour
    into an explicit refusal, so the boundary can no longer be silently bypassed.
    """
    from atlas.tools.local_execution import _find_git_bash

    if _find_git_bash() is None:
        pytest.skip("Git Bash is not installed on this host")
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_shell", {
            "shell": "bash", "command": "echo bash-ok", "cwd": str(tmp_path),
            **_isolated_workspace_args(tmp_path),
        })
    finally:
        await runtime.shutdown()
    assert result["is_error"] is True, result
    detail = str(result.get("data", {}).get("error") or result)
    assert "bash" in detail and "powershell" in detail.lower()
    assert "danger-full-access" in detail


# --- tool_node wiring facts -------------------------------------------------


class _WriteFileMCP:
    """Minimal MCP seam: dispatches ``write_file`` onto the real local runtime."""

    def __init__(self, runtime: LocalExecutionRuntime) -> None:
        self.runtime = runtime
        self.calls: list[str] = []

    def get_tool(self, name: str):
        return None

    def get_tools_for_llm(self):
        return []

    async def call_tool(self, name: str, arguments: dict):
        self.calls.append(name)
        return await self.runtime.call_tool("local_file", {
            "action": "write",
            "path": str(arguments["path"]),
            "content": str(arguments.get("content", "")),
        })


@pytest.mark.asyncio
async def test_write_file_is_gated_by_ask_writes_and_writes_only_after_allow(tmp_path: Path):
    """The agent-facing ``write_file`` must ask under ``ask_writes``.

    Before this gate existed, ``ask_writes`` skipped
    ``APPROVAL_REQUIRED_TOOLS`` and ``write_file`` was absent from ``is_write``,
    so the write executed with no approval at all.  This drives the real
    ``execute_tools_node`` approval gate with a real ``ApprovalService``.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from langchain_core.messages import AIMessage

    from atlas.agent import AgentOrchestrator, AgentRunContext

    async def run_once(decision: str) -> tuple[bool, list[str]]:
        target = tmp_path / f"write-{decision}.txt"
        runtime = LocalExecutionRuntime()
        mcp = _WriteFileMCP(runtime)
        models = SimpleNamespace(current_model="fake", current_litellm_model="fake")
        agent = AgentOrchestrator(
            models, MagicMock(), mcp_client=mcp, local_execution=runtime,
            trajectory_reviewer=SimpleNamespace(reviewer=None),
        )
        approval = _ServiceApproval(decision)
        ctx = AgentRunContext(
            workspace=str(tmp_path), run_id=f"run-{decision}",
            conversation_id=f"conv-{decision}", approval_service=approval.service,
            approval_session_id=approval.session_id, permission_mode="ask_writes",
        )
        message = AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": str(target), "content": "hello"},
            "id": f"call-{decision}", "type": "tool_call",
        }])
        state = {
            "messages": [message], "pending_events": [], "tool_rounds": 0,
            "cancelled": False, "runtime": ctx,
        }
        node = asyncio.create_task(agent._execute_tools_node(state))
        # Settle the pending ask the moment the gate registers it.
        for _ in range(600):
            pending = approval.service.pending_ids(approval.session_id)
            if pending:
                await approval.service.decide(pending[0], decision)
                break
            await asyncio.sleep(0.005)
        try:
            await asyncio.wait_for(node, timeout=30)
        finally:
            await runtime.shutdown()
        return target.exists(), list(mcp.calls)

    denied_exists, denied_calls = await run_once("deny")
    allowed_exists, allowed_calls = await run_once("allow")

    assert denied_exists is False
    assert denied_calls == []
    assert allowed_exists is True
    assert allowed_calls == ["write_file"]


@pytest.mark.asyncio
@workspace_only
async def test_confined_exec_preserves_the_callers_working_directory(tmp_path: Path):
    """A nested cwd must survive the ACL runner (app-server gate regression).

    The runner is launched with the target cwd; its child must inherit that cwd
    instead of being pinned to the workspace root.
    """
    from atlas.safety.windows_acl_sandbox import windows_acl_available

    if not windows_acl_available():
        pytest.skip("this host cannot build a write-restricted token")
    workspace = _workspace(tmp_path)
    selected = workspace / "nested" / "selected"
    selected.mkdir(parents=True)
    runtime = _runtime()
    try:
        result = await runtime.call_tool("local_exec", {
            "executable": sys.executable,
            "args": [
                "-c",
                "from pathlib import Path; Path('cwd-marker.txt').write_text('cwd-ok')",
            ],
            "cwd": str(selected),
            **_isolated_workspace_args(workspace),
        })
    finally:
        await runtime.shutdown()

    assert result["is_error"] is False, result
    assert result["data"]["sandbox_enforced"] is True
    assert (selected / "cwd-marker.txt").read_text(encoding="utf-8") == "cwd-ok"
    assert not (workspace / "cwd-marker.txt").exists()


def test_tool_node_derives_the_sandbox_mode_from_the_permission_preset():
    from types import SimpleNamespace

    from atlas.agent.tool_node import _execution_sandbox_mode

    assert _execution_sandbox_mode(SimpleNamespace(read_only=False), "full_access") == \
        "danger-full-access"
    assert _execution_sandbox_mode(SimpleNamespace(read_only=True), "full_access") == \
        "read-only"
    assert _execution_sandbox_mode(SimpleNamespace(read_only=False), "read_only") == \
        "read-only"
    assert _execution_sandbox_mode(SimpleNamespace(read_only=False), "ask_writes") == \
        "workspace-write"
    assert _execution_sandbox_mode(SimpleNamespace(read_only=False), "auto_file") == \
        "workspace-write"


@pytest.mark.asyncio
async def test_ssh_sandbox_guard_refuses_paths_outside_the_remote_workspace():
    from atlas.agent.tool_node import _ssh_sandbox_guard

    workspace = "ssh://build-host/srv/project"
    inside = await _ssh_sandbox_guard(
        "local_file", {"action": "write", "path": "/srv/project/src/x.py"},
        workspace, "workspace-write",
    )
    assert inside is None

    outside = await _ssh_sandbox_guard(
        "local_file", {"action": "write", "path": "/etc/passwd"},
        workspace, "workspace-write",
    )
    assert outside is not None
    assert outside["data"]["sandbox_denied"] is True
    assert outside["data"]["sandbox_provider"] == "ssh"

    traversal = await _ssh_sandbox_guard(
        "local_edit", {"path": "/srv/project/../escape.txt"},
        workspace, "workspace-write",
    )
    assert traversal is not None

    read_only = await _ssh_sandbox_guard(
        "local_file", {"action": "write", "path": "/srv/project/src/x.py"},
        workspace, "read-only",
    )
    assert read_only is not None
    assert read_only["data"]["sandbox_permissions"] == "read-only"


@pytest.mark.asyncio
async def test_ssh_sandbox_guard_accepts_windows_drive_paths_of_a_windows_host():
    """A Windows-hosted SSH workspace spells paths with a drive letter.

    Model/tool sentences use ``D:/...`` or ``D:\\...`` while the workspace URI
    parses to ``/D:/...``; both must be accepted.  Paths outside the drive
    grant, POSIX system paths and ``..`` escapes stay denied.  A ``cwd`` that
    is the full ``ssh://`` URI must not be mistaken for a remote path.
    """
    from atlas.agent.tool_node import _ssh_sandbox_guard

    workspace = "ssh://c1loop/D:/Temp/w5/ssh-remote-root"
    for path in (
        "D:/Temp/w5/ssh-remote-root/src/x.py",
        "D:\\Temp\\w5\\ssh-remote-root\\src\\x.py",
        "/D:/Temp/w5/ssh-remote-root/src/x.py",
    ):
        verdict = await _ssh_sandbox_guard(
            "local_file", {"action": "write", "path": path, "cwd": workspace},
            workspace, "workspace-write",
        )
        assert verdict is None, (path, verdict)

    for path in (
        "/etc/passwd",
        "D:/Temp/w5/other/x.py",
        "D:/Temp/w5/ssh-remote-root/../escape.txt",
        "//server/share/x.py",
    ):
        verdict = await _ssh_sandbox_guard(
            "local_file", {"action": "write", "path": path, "cwd": workspace},
            workspace, "workspace-write",
        )
        assert verdict is not None, path
        assert verdict["data"]["sandbox_denied"] is True

    shell = await _ssh_sandbox_guard(
        "local_exec", {"cwd": workspace}, workspace, "workspace-write",
    )
    assert shell is None