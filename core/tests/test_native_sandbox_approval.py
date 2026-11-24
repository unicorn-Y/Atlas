from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from atlas.tools.local_execution import LocalExecutionRuntime


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt" or not shutil.which("git"), reason="Requires Windows ACL and Git")
async def test_native_git_permission_request_is_scoped_to_one_call(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    args = {
        "action": "status",
        "repo": str(tmp_path),
        "_atlas_workspace": str(tmp_path),
        "_atlas_sandbox_mode": "read-only",
    }
    request = {
        **args,
        "sandbox_permissions": "workspace-write",
        "justification": "Check the repository status using the workspace policy.",
    }
    approvals = []
    outcomes = iter(["rejected", "allowed-once"])

    async def approve(kind, tool, arguments, reason, risk, operation):
        approvals.append((kind, tool, arguments, reason, risk, operation))
        return next(outcomes)

    runtime = LocalExecutionRuntime()
    try:
        denied = await runtime.call_tool("local_git", request, approval=approve)
        assert denied["is_error"]
        assert "rejected" in denied["data"]["error"]

        authorized = await runtime.call_tool("local_git", request, approval=approve)
        assert not authorized["is_error"], authorized
        assert authorized["data"]["sandbox_permissions"] == "workspace-write"
        assert authorized["data"]["sandbox_enforced"] is True
        assert len(approvals) == 2
        assert approvals[1][2]["action"] == "status"
        assert approvals[1][2]["_approval_no_always"] is True
        assert approvals[1][4:] == ("critical", "sandbox_escalation")

        ordinary = await runtime.call_tool("local_git", args)
        assert not ordinary["is_error"], ordinary
        assert ordinary["data"]["sandbox_permissions"] == "read-only"
        assert ordinary["data"]["sandbox_enforced"] is True
    finally:
        await runtime.shutdown()
