"""Per-call Windows sandbox: the boundary must be real and the report honest.

The ledger's E14 says Atlas only had a whole-run Docker container plus a prompt
instruction, so on a host without Docker a "read-only" call could still write.
A Windows Job Object gives the native primitive: the child and everything it
spawns live in the job, and closing the job terminates the tree.

Two things these tests insist on:
- the containment is actually applied (``enforced`` is True only after a real
  AssignProcessToJobObject succeeded), and
- ``danger-full-access`` reports ``enforced: False`` rather than pretending.
"""

from __future__ import annotations

import asyncio
import sys

import pytest

from atlas.windows_job_sandbox import (
    MODES,
    JobSandboxUnavailable,
    run_in_job,
    sandbox_capabilities,
)

pytestmark = pytest.mark.unit


def test_capabilities_never_claim_a_filesystem_boundary():
    caps = sandbox_capabilities()
    assert caps["backend"] == "win32job"
    assert "read-only" not in caps["modes"], (
        "a Job Object cannot enforce a filesystem ACL, so read-only must not be advertised"
    )
    assert "docker" in caps["detail"].lower() or "filesystem" in caps["detail"].lower()


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        asyncio.run(run_in_job(["cmd", "/c", "echo"], mode="sandbox-ish"))


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
def test_command_runs_inside_the_job_and_reports_enforcement():
    result = asyncio.run(run_in_job(["cmd", "/c", "echo hello-from-job"],
                                    mode="workspace-write", timeout=30))
    assert result.exit_code == 0
    assert "hello-from-job" in result.stdout
    assert result.enforced is True
    assert result.timed_out is False


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
def test_timeout_terminates_the_whole_tree():
    result = asyncio.run(run_in_job(["cmd", "/c", "ping -n 20 127.0.0.1"],
                                    mode="workspace-write", timeout=2))
    assert result.timed_out is True
    assert result.killed_tree is True
    assert result.enforced is True


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
def test_danger_full_access_reports_no_enforcement():
    result = asyncio.run(run_in_job(["cmd", "/c", "echo full"],
                                    mode="danger-full-access", timeout=30))
    assert result.exit_code == 0
    assert result.enforced is False, "full access must not claim containment"


def test_modes_are_the_closed_set_the_ledger_names():
    assert MODES == ("read-only", "workspace-write", "danger-full-access")


# --- integration with the sandbox manager -----------------------------------

@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
async def test_docker_manager_falls_back_to_the_host_boundary(tmp_path):
    """With no container for the run, the manager must contain the command, not run bare.

    The host boundary is the write-restricted ACL layer from the single truth
    source (``atlas.safety.windows_acl_sandbox``) when the host can build one,
    and the Job Object otherwise; which one ran is reported, not guessed.
    """
    from atlas.safety.windows_acl_sandbox import windows_acl_available
    from atlas.sandbox import DockerSandboxManager

    manager = DockerSandboxManager()
    manager._roots["run-1"] = str(tmp_path)
    result = await manager.call_tool(
        "run-1", "local_shell",
        {"command": "echo host-fallback", "cwd": str(tmp_path),
         "sandbox_permissions": "workspace-write"},
    )
    expected = "win32acl" if windows_acl_available() else "win32job"
    assert result["data"]["sandbox_backend"] == expected
    assert result["sandbox_enforced"] is True
    assert "host-fallback" in result["content"][0]["text"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
async def test_read_only_never_writes_the_workspace(tmp_path):
    """read-only either refuses (Job backend) or enforces a real write boundary."""
    from atlas.sandbox import DockerSandboxManager

    target = tmp_path / "should-not-exist.txt"
    manager = DockerSandboxManager()
    manager._roots["run-2"] = str(tmp_path)
    result = await manager.call_tool(
        "run-2", "local_shell",
        {"command": f'echo should-not-run> "{target}"', "cwd": str(tmp_path),
         "sandbox_permissions": "read-only"},
    )
    assert not target.exists(), "a read-only call must not write the workspace"
    if result["data"].get("sandbox_backend") == "win32job":
        assert result["is_error"] is True
        assert result["data"]["sandbox_enforced"] is False
    else:
        assert result["sandbox_enforced"] is True


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
async def test_acl_denial_is_reported_as_a_retry_able_policy_denial(tmp_path):
    """The real boundary produces a structured ``policy_denial`` diagnosis.

    A confined child that writes outside its grant is *not* a runner failure:
    confinement worked. The diagnosis must say so and offer exactly one wider
    mode, otherwise the agent cannot tell this apart from a broken backend.
    """
    from atlas.safety.windows_acl_sandbox import windows_acl_available

    if not windows_acl_available():
        pytest.skip("this host cannot build a write-restricted token")
    from atlas.sandbox import DockerSandboxManager

    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    escaped = outside / "escaped.txt"

    manager = DockerSandboxManager()
    manager._roots["run-3"] = str(workspace)
    result = await manager.call_tool(
        "run-3", "local_shell",
        {"command": f'echo escaped> "{escaped}"', "cwd": str(workspace),
         "sandbox_permissions": "read-only"},
    )

    assert not escaped.exists()
    assert result["is_error"] is True
    assert result["data"]["sandbox_backend"] == "win32acl"
    diagnosis = result["data"]["sandbox_diagnosis"]
    assert diagnosis is not None
    assert diagnosis["category"] == "policy_denial"
    assert diagnosis["can_escalate"] is True
    assert diagnosis["escalation_target"] == "workspace-write"
    assert "sandbox_permissions=workspace-write" in diagnosis["suggested_fix"]
    # The model-facing vocabulary reaches text-only consumers too.
    text = result["content"][0]["text"]
    assert "[sandbox: file access denied under read-only mode]" in text
    assert "sandbox_permissions=workspace-write" in text


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are Windows-only")
async def test_acl_shell_command_keeps_a_quoted_redirect_verbatim(tmp_path):
    """``cmd /d /s /c`` needs the raw line; argv re-quoting breaks quoted paths.

    This is why ``run_in_job`` carries ``shell_command``: the path has a space,
    so ``list2cmdline`` would escape its quotes and cmd would write the wrong
    file (or fail). The command must run AND the exact file must appear.
    """
    from atlas.safety.windows_acl_sandbox import windows_acl_available

    if not windows_acl_available():
        pytest.skip("this host cannot build a write-restricted token")

    workspace = tmp_path / "space dir"
    workspace.mkdir()
    target = workspace / "quoted target.txt"

    result = await run_in_job(
        [], mode="workspace-write", cwd=str(workspace), timeout=60,
        acl_sandbox=True, workspace_root=str(workspace),
        shell_command=f'echo quoted-ok> "{target}"',
    )
    assert result.enforced is True
    assert result.exit_code == 0, result.stderr
    assert target.read_text().strip() == "quoted-ok"
    assert result.diagnosis is None


def test_shell_command_requires_the_acl_backend():
    with pytest.raises(ValueError, match="shell_command requires acl_sandbox=True"):
        asyncio.run(run_in_job(["cmd", "/c", "echo"], shell_command="echo"))
    with pytest.raises(ValueError, match="confining ACL mode"):
        asyncio.run(run_in_job(
            [], mode="danger-full-access", acl_sandbox=True, shell_command="echo",
        ))


def test_acl_preparation_failure_never_falls_back_to_a_weaker_backend(
    tmp_path, monkeypatch
):
    """A grant failure is a hard, structured ``acl_prep_failure`` -- no silent Job run.

    Falling back would quietly replace a filesystem boundary with process-tree
    containment; the agent must see the weaker boundary and the fix instead.
    """
    import atlas.safety.sandbox_escalation as escalation
    import atlas.windows_job_sandbox as job_module

    def fake_acl_job(argv, **_kwargs):
        raise escalation.SandboxPreparationError(
            "sandbox-local: windows-acl workspace grant failed: access denied",
            "SANDBOX_PREPARATION_FAILED",
            cause=OSError(5, "access denied"),
        )

    monkeypatch.setattr(job_module, "_run_in_acl_job", fake_acl_job)
    monkeypatch.setattr(
        "atlas.safety.windows_acl_sandbox.windows_acl_available", lambda: True
    )

    from atlas.sandbox import DockerSandboxManager

    manager = DockerSandboxManager()
    manager._roots["run-4"] = str(tmp_path)
    result = asyncio.run(manager.call_tool(
        "run-4", "local_shell",
        {"command": "echo nope", "cwd": str(tmp_path),
         "sandbox_permissions": "workspace-write"},
    ))

    assert result["is_error"] is True
    assert result["data"]["sandbox_backend"] == "win32acl"
    assert result["data"]["sandbox_enforced"] is False
    diagnosis = result["data"]["sandbox_diagnosis"]
    assert diagnosis["category"] == "acl_prep_failure"
    assert diagnosis["can_escalate"] is False
    assert "WRITE_OWNER" in diagnosis["suggested_fix"]


def test_unavailable_acl_runner_falls_back_but_reports_the_runner_failure(
    tmp_path, monkeypatch
):
    """A broken runner is *not* a denial: the Job backend runs and says so.

    The workspace-write capability survives (Job containment), but
    ``sandbox_diagnosis`` must report ``runner_spawn_failure`` with
    ``can_escalate=False``, so the model does not retry an escalation that
    would select the same broken runner.
    """
    import atlas.windows_job_sandbox as job_module

    if not job_module.sandbox_capabilities().get("available"):
        pytest.skip("this host has no Job Object backend either")

    def unavailable_runner(argv, **_kwargs):
        raise job_module.JobSandboxUnavailable("AclSandbox requires win32")

    monkeypatch.setattr(job_module, "_run_in_acl_job", unavailable_runner)
    monkeypatch.setattr(
        "atlas.safety.windows_acl_sandbox.windows_acl_available", lambda: True
    )

    from atlas.sandbox import DockerSandboxManager

    manager = DockerSandboxManager()
    manager._roots["run-5"] = str(tmp_path)
    result = asyncio.run(manager.call_tool(
        "run-5", "local_shell",
        {"command": "echo fallback-ran", "cwd": str(tmp_path),
         "sandbox_permissions": "workspace-write"},
    ))

    assert result["data"]["sandbox_backend"] == "win32job"
    assert "fallback-ran" in result["content"][0]["text"]
    diagnosis = result["data"]["sandbox_diagnosis"]
    assert diagnosis["category"] == "runner_spawn_failure"
    assert diagnosis["can_escalate"] is False
    assert "AclSandbox requires win32" in diagnosis["detail"]


def test_read_only_refuses_when_the_runner_is_unavailable(tmp_path, monkeypatch):
    """No ACL runner -> read-only is refused, never run unconfined."""
    import atlas.windows_job_sandbox as job_module

    def unavailable_runner(argv, **_kwargs):
        raise job_module.JobSandboxUnavailable("AclSandbox requires win32")

    monkeypatch.setattr(job_module, "_run_in_acl_job", unavailable_runner)
    monkeypatch.setattr(
        "atlas.safety.windows_acl_sandbox.windows_acl_available", lambda: True
    )

    from atlas.sandbox import DockerSandboxManager

    target = tmp_path / "read-only-must-not-exist.txt"
    manager = DockerSandboxManager()
    manager._roots["run-6"] = str(tmp_path)
    result = asyncio.run(manager.call_tool(
        "run-6", "local_shell",
        {"command": f'echo nope> "{target}"', "cwd": str(tmp_path),
         "sandbox_permissions": "read-only"},
    ))

    assert not target.exists()
    assert result["is_error"] is True
    assert result["data"]["sandbox_enforced"] is False
    assert result["data"]["sandbox_diagnosis"]["category"] == "runner_spawn_failure"
