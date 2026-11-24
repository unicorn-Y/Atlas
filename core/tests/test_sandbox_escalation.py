"""The escalation vocabulary and the three-way failure diagnosis must be exact.

The property under test is not "an error is raised": it is that an agent can
tell **why** a sandbox refused, because the wrong answer causes the wrong next
move.  A *policy denial* is retry-able once with a wider mode; a *runner spawn
failure* and an *ACL preparation failure* are host faults that the same retry
cannot fix, so they must never be reported as denials.

Every negative case below is a counterexample that would pass a sloppier
implementation: an input file the child could not open, a command that failed
on its own, a runner failure whose stderr also looks like a denial, a denial
under a non-confining mode.
"""

from __future__ import annotations

import errno
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.safety import sandbox_escalation as se
from atlas.safety.sandbox_policy import SandboxExecutionPolicy

pytestmark = pytest.mark.unit


# --- escalation vocabulary -------------------------------------------------


def test_wider_modes_is_the_strictly_wider_ladder():
    assert se.WIDER_MODES["read-only"] == ("workspace-write", "danger-full-access")
    assert se.WIDER_MODES["workspace-write"] == ("danger-full-access",)
    assert se.WIDER_MODES["danger-full-access"] == ()
    assert se.ESCALATION_TARGETS == ("workspace-write", "danger-full-access")
    # Nothing escalates TO the floor.
    assert "read-only" not in se.ESCALATION_TARGETS


def test_validate_escalation_args_requires_the_pair():
    se.validate_escalation_args(None, None)  # no escalation asked
    se.validate_escalation_args("workspace-write", "needs the build cache")
    with pytest.raises(se.SandboxEscalationError) as missing_reason:
        se.validate_escalation_args("workspace-write", None)
    assert missing_reason.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"
    assert "requires a justification" in str(missing_reason.value)

    with pytest.raises(se.SandboxEscalationError) as orphan_reason:
        se.validate_escalation_args(None, "why not")
    assert orphan_reason.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"
    assert "only valid together with sandbox_permissions" in str(orphan_reason.value)

    with pytest.raises(se.SandboxEscalationError) as blank:
        se.validate_escalation_args("workspace-write", "   \n\t")
    assert blank.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"
    assert "non-empty sentence" in str(blank.value)


def test_validate_escalation_mode_is_strictly_wider():
    assert se.validate_escalation_mode("workspace-write", "workspace-write") == \
        "workspace-write"  # repeating the effective mode needs no approval
    assert se.validate_escalation_mode("danger-full-access", "read-only") == \
        "danger-full-access"
    with pytest.raises(se.SandboxEscalationError) as narrower:
        se.validate_escalation_mode("read-only", "workspace-write")
    assert narrower.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"
    assert "not strictly wider" in str(narrower.value)
    with pytest.raises(se.SandboxEscalationError):
        se.validate_escalation_mode("workspace-write", "danger-full-access")


def test_escalation_request_and_approval_payload_are_one_shot():
    request = se.escalation_request_from_arguments(
        {"sandbox_permissions": "workspace-write", "justification": "build output"},
        effective_mode="read-only",
    )
    assert request is not None
    assert request.requested_mode == "workspace-write"
    assert se.escalation_request_from_arguments({}, effective_mode="read-only") is None

    payload = se.escalation_approval_payload(
        request, tool_name="local_shell", call_id="call-1"
    )
    assert payload["_approval_no_always"] is True
    assert payload["_approval_reason"] == "escalate sandbox to workspace-write: build output"
    assert payload["sandbox_permissions"] == "workspace-write"
    assert payload["display_reason"]["zh"].startswith("允许本次操作使用 workspace-write 权限")
    assert payload["display_reason"]["en"].startswith("Allow this operation")

    with pytest.raises(se.SandboxEscalationError) as malformed:
        se.escalation_request_from_arguments(
            {"sandbox_permissions": 3}, effective_mode="read-only"
        )
    assert malformed.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"


def test_resolve_escalation_outcome_grants_only_allow_once():
    request = se.EscalationRequest("workspace-write", "build", "read-only")
    assert se.resolve_escalation_outcome(request, "allow") == "workspace-write"
    assert se.resolve_escalation_outcome(request, "allowed-once") == "workspace-write"

    with pytest.raises(se.SandboxEscalationError) as rejected:
        se.resolve_escalation_outcome(request, "deny")
    assert rejected.value.code == "SANDBOX_ESCALATION_REJECTED"
    assert "stays denied" in str(rejected.value)

    with pytest.raises(se.SandboxEscalationError) as cancelled:
        se.resolve_escalation_outcome(request, "cancelled")
    assert cancelled.value.code == "SANDBOX_ESCALATION_CANCELLED"

    with pytest.raises(se.SandboxEscalationError) as unavailable:
        se.resolve_escalation_outcome(request, None)
    assert unavailable.value.code == "SANDBOX_ESCALATION_UNAVAILABLE"


def test_denial_marker_and_hint_are_the_dsh_strings():
    assert se.sandbox_denial_marker("read-only") == \
        "[sandbox: file access denied under read-only mode]"
    assert se.sandbox_denial_marker("workspace-write") == \
        "[sandbox: file access denied under workspace-write mode]"
    hint = se.escalation_hint_marker("command")
    assert hint.startswith("[sandbox: escalation available")
    assert "the narrowest wider mode" in hint
    assert se.sandbox_permissions_description("operation").startswith(
        "The narrowest wider sandbox mode for a one-shot retry of the exact operation"
    )


# --- spawn-vs-denial attribution -------------------------------------------


def test_workdir_usability_is_checked_without_raising(tmp_path: Path):
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("x", encoding="utf-8")

    assert se.is_usable_workdir(str(tmp_path)) is True
    assert se.is_usable_workdir(tmp_path) is True
    assert se.is_usable_workdir(str(tmp_path / "missing")) is False
    assert se.is_usable_workdir(str(regular_file)) is False
    assert se.is_usable_workdir(None) is False
    assert se.is_usable_workdir("") is False


def test_spawn_failure_must_name_the_runner(tmp_path: Path):
    workdir = tmp_path
    runner = str(workdir / "acl-runner.exe")
    missing_runner = FileNotFoundError(errno.ENOENT, "no such file", runner)

    assert se.is_runner_spawn_failure(missing_runner, runner, str(workdir)) is True
    # A missing input file the *child* tried to open is not a runner failure.
    missing_input = FileNotFoundError(errno.ENOENT, "no such file", str(workdir / "in.txt"))
    assert se.is_runner_spawn_failure(missing_input, runner, str(workdir)) is False
    # Same error, but the cwd itself is unusable: attribution is refused.
    assert se.is_runner_spawn_failure(missing_runner, runner, str(workdir / "gone")) is False
    # A denial-shaped error code is not a spawn code.
    denied = PermissionError(errno.EACCES, "denied", runner)
    assert se.is_runner_spawn_failure(denied, runner, str(workdir)) is True
    permission_elsewhere = PermissionError(errno.EACCES, "denied", str(workdir / "ws"))
    assert se.is_runner_spawn_failure(permission_elsewhere, runner, str(workdir)) is False
    # ENOTDIR / EISDIR / a generic failure never qualify.
    assert se.is_runner_spawn_failure(OSError(errno.ENOTDIR, "x", runner), runner,
                                     str(workdir)) is False
    assert se.is_runner_spawn_failure(RuntimeError("boom"), runner, str(workdir)) is False
    assert se.is_runner_spawn_failure(None, runner, str(workdir)) is False
    assert se.is_runner_spawn_failure(missing_runner, None, str(workdir)) is False


def test_node_shaped_spawn_evidence_keeps_the_same_rules(tmp_path: Path):
    runner = "bwrap"
    ok = {"code": "ENOENT", "path": runner, "syscall": "spawn"}
    assert se.is_runner_spawn_failure(ok, runner, str(tmp_path)) is True
    assert se.is_runner_spawn_failure(
        {"code": "ENOENT", "syscall": f"spawn {runner}"}, runner, str(tmp_path)
    ) is True
    assert se.is_runner_spawn_failure(
        {"code": "ENOENT", "path": runner, "syscall": "open"}, runner, str(tmp_path)
    ) is False
    assert se.is_runner_spawn_failure(
        {"code": "ENOENT", "path": "elsewhere", "syscall": "spawn"}, runner, str(tmp_path)
    ) is False
    assert se.is_runner_spawn_failure(
        {"code": "EIO", "path": runner, "syscall": "spawn"}, runner, str(tmp_path)
    ) is False


def test_runner_failure_rules_gate_on_exit_code_and_exclude_informational_lines():
    rule = se.RunnerFailureRule(
        fatal_signatures=("windows-acl-run: ", "  "),
        allowed_exit_codes=(127,),
        informational_lines=("WINDOWS-ACL-RUN: PARTIAL ENFORCEMENT",),
    )
    assert se.classify_runner_failure(0, "windows-acl-run: x", (rule,)) is None
    assert se.classify_runner_failure(None, "windows-acl-run: x", (rule,)) is None
    assert se.classify_runner_failure(1, "windows-acl-run: x", (rule,)) is None
    match = se.classify_runner_failure(127, "noise\nWINDOWS-ACL-RUN: token failed", (rule,))
    assert match is not None and match.detail == "WINDOWS-ACL-RUN: token failed"
    # The informational line is excluded by exact equality, not substring.
    assert se.classify_runner_failure(
        127, "windows-acl-run: partial enforcement", (rule,)
    ) is None
    # A rule with no signatures is not evidence, even with a valid exit code.
    assert se.classify_runner_failure(
        127, "windows-acl-run: x", (se.RunnerFailureRule(("   ",)),)
    ) is None


def test_matches_signature_needs_a_nonzero_exit():
    signatures = ("access is denied",)
    assert se.matches_signature(1, "ACCESS IS DENIED.", signatures) is True
    assert se.matches_signature(0, "access is denied", signatures) is False
    assert se.matches_signature(None, "access is denied", signatures) is False
    assert se.matches_signature(1, "file not found", signatures) is False


# --- the three-way diagnosis -----------------------------------------------


def test_policy_denial_is_retry_able_and_names_the_next_mode():
    diagnosis = se.diagnose_policy_denial(
        1, 'Access is denied.\r\n', mode="read-only", blocked_path=r"C:\ws\out.txt"
    )
    assert diagnosis is not None
    assert diagnosis.category == se.POLICY_DENIAL
    assert diagnosis.can_escalate is True
    assert diagnosis.escalation_target == "workspace-write"
    assert diagnosis.blocked_path == r"C:\ws\out.txt"
    assert "sandbox_permissions=workspace-write" in diagnosis.suggested_fix
    assert diagnosis.as_dict()["category"] == "policy_denial"

    at_ww = se.diagnose_policy_denial(
        1, "Access to the path 'x' is denied.", mode="workspace-write"
    )
    assert at_ww is not None and at_ww.escalation_target == "danger-full-access"


def test_a_plain_command_failure_is_not_a_policy_denial():
    """Counterexample: exit 1 without a denial signature stays undiagnosed."""
    assert se.diagnose_policy_denial(1, "file not found", mode="read-only") is None
    assert se.diagnose_policy_denial(1, "", mode="read-only") is None
    assert se.diagnose_policy_denial(0, "Access is denied.", mode="read-only") is None
    assert se.diagnose_policy_denial(None, "Access is denied.", mode="read-only") is None


@pytest.mark.parametrize(
    "stderr",
    [
        "拒绝访问。",  # cmd on a Chinese Windows
        "对路径“C:/ws/x.txt”的访问被拒绝。",  # .NET FileStream
        "Zugriff verweigert.",
        "Accès refusé.",
    ],
)
def test_localized_windows_denials_are_recognized(stderr):
    """cmd/.NET localize their denial text; the boundary must stay classifiable."""
    diagnosis = se.diagnose_process_result(1, stderr, mode="read-only")
    assert diagnosis is not None
    assert diagnosis.category == se.POLICY_DENIAL
    assert diagnosis.can_escalate is True


def test_danger_full_access_cannot_produce_a_sandbox_denial():
    """Counterexample: with no sandbox applied, 'Access is denied' is the command's own."""
    assert se.diagnose_policy_denial(
        1, "Access is denied.", mode="danger-full-access"
    ) is None


def test_runner_failure_outranks_a_denial_looking_stderr():
    """The load-bearing ordering: command never ran, so it is not a denial.

    A runner that prints `windows-acl-run: ...` and *also* says "access is
    denied" must be classified as runner failure; reporting a denial here makes
    the model retry an escalation that cannot work.
    """
    stderr = "windows-acl-run: CreateRestrictedToken failed: Access is denied.\n"
    diagnosis = se.diagnose_process_result(127, stderr, mode="read-only")
    assert diagnosis is not None
    assert diagnosis.category == se.RUNNER_SPAWN_FAILURE
    assert diagnosis.can_escalate is False
    assert diagnosis.escalation_target is None
    assert "cannot fix it" in diagnosis.suggested_fix
    # The very same stderr on a non-runner exit code IS a denial.
    denied = se.diagnose_process_result(1, stderr, mode="read-only")
    assert denied is not None and denied.category == se.POLICY_DENIAL


def test_spawn_failure_vs_denial_is_exact(tmp_path: Path):
    runner = str(tmp_path / "bwrap")
    missing = FileNotFoundError(errno.ENOENT, "no such file", runner)
    runner_diag = se.diagnose_runner_spawn_failure(
        missing, runner_program=runner, workdir=str(tmp_path), mode="read-only"
    )
    assert runner_diag is not None
    assert runner_diag.category == se.RUNNER_SPAWN_FAILURE
    assert runner_diag.blocked_path == runner
    assert runner_diag.can_escalate is False

    input_diag = se.diagnose_runner_spawn_failure(
        FileNotFoundError(errno.ENOENT, "no such file", str(tmp_path / "in.txt")),
        runner_program=runner, workdir=str(tmp_path), mode="read-only",
    )
    assert input_diag is None


def test_acl_preparation_failure_is_not_retry_able_and_keeps_the_cause():
    cause = OSError(5, "Access is denied", r"C:\ws")
    error = se.acl_preparation_failure("workspace grant", cause)
    assert isinstance(error, se.SandboxPreparationError)
    assert error.code == "SANDBOX_PREPARATION_FAILED"
    assert error.cause is cause
    assert "The command did not run" in str(error)
    assert "danger-full-access" in str(error)

    diagnosis = se.diagnose_acl_preparation_failure(error, mode="workspace-write",
                                                   blocked_path=r"C:\ws")
    assert diagnosis.category == se.ACL_PREP_FAILURE
    assert diagnosis.can_escalate is False
    assert "WRITE_OWNER" in diagnosis.suggested_fix
    assert diagnosis.as_dict()["blocked_path"] == r"C:\ws"

    group = se.acl_preparation_failure(
        "temp grant materialization", cause, [OSError(32, "in use")]
    )
    assert isinstance(group.cause, ExceptionGroup)
    assert "cleanup also failed" in str(group)


def test_classify_sandbox_error_routes_the_three_categories(tmp_path: Path):
    prep = se.acl_preparation_failure("workspace grant", OSError(5, "denied"))
    assert se.classify_sandbox_error(prep).category == se.ACL_PREP_FAILURE

    unavailable = se.SandboxUnavailableError("workspace-write", "bwrap missing")
    routed = se.classify_sandbox_error(unavailable, mode="workspace-write")
    assert routed is not None and routed.category == se.RUNNER_SPAWN_FAILURE
    assert "bwrap missing" in routed.detail

    runner = str(tmp_path / "runner")
    spawn = FileNotFoundError(errno.ENOENT, "no such file", runner)
    assert se.classify_sandbox_error(
        spawn, runner_program=runner, workdir=str(tmp_path)
    ).category == se.RUNNER_SPAWN_FAILURE
    # A foreign error is not a sandbox category at all.
    assert se.classify_sandbox_error(RuntimeError("boom"), runner_program=runner,
                                     workdir=str(tmp_path)) is None


def test_diagnosis_dict_carries_the_four_contract_fields():
    diagnosis = se.diagnose_policy_denial(1, "Access is denied.", mode="read-only")
    payload = diagnosis.as_dict() if diagnosis else {}
    assert {"category", "blocked_path", "can_escalate", "suggested_fix"} <= set(payload)
    assert payload["can_escalate"] is True


# --- profiles and probes ----------------------------------------------------


def test_workspace_writable_roots_are_canonical_and_deduplicated(tmp_path: Path):
    extra = tmp_path / "extra"
    extra.mkdir()
    policy = SandboxExecutionPolicy(
        "workspace-write", str(tmp_path), (str(tmp_path), str(extra))
    )
    roots = se.workspace_writable_roots(policy)
    assert roots[0] == se.canonical_path(str(tmp_path))
    assert se.canonical_path(str(extra)) in roots
    assert len(roots) == len(set(roots))
    assert se.workspace_writable_roots(
        SandboxExecutionPolicy("read-only", str(tmp_path))
    ) == []


def test_symlinked_additional_root_is_rejected(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create directory symlinks")
    policy = SandboxExecutionPolicy("workspace-write", str(real), (str(link),))
    with pytest.raises(se.SandboxInvalidRootError):
        se.workspace_writable_roots(policy)


def test_additional_root_alias_is_rejected_even_without_symlink_privilege(
    tmp_path: Path, monkeypatch
):
    spelled = tmp_path / "spelled"
    physical = tmp_path / "physical"
    spelled.mkdir()
    physical.mkdir()

    def aliasing_canonical(path):
        return str(physical) if str(path) == str(spelled) else str(path)

    monkeypatch.setattr(se, "canonical_path", aliasing_canonical)
    with pytest.raises(se.SandboxInvalidRootError, match="physical directory path"):
        se.workspace_writable_roots(
            SandboxExecutionPolicy("workspace-write", str(tmp_path), (str(spelled),))
        )


def test_only_confining_modes_can_deny():
    assert se.is_confined_mode("read-only") is True
    assert se.is_confined_mode("workspace-write") is True
    assert se.is_confined_mode("danger-full-access") is False
    assert se.is_confined_mode("sandbox-ish") is False
    assert se.next_escalation_target("read-only") == "workspace-write"
    assert (
        se.next_escalation_target("read-only", "danger-full-access")
        == "danger-full-access"
    )
    assert se.next_escalation_target("danger-full-access") is None


def test_bwrap_profile_applies_the_read_only_bind_and_workspace_binds(tmp_path: Path):
    read_only = se.bwrap_profile_args(SandboxExecutionPolicy("read-only", str(tmp_path)))
    assert read_only[:2] == ["--ro-bind", "/"]
    assert "--bind" not in read_only
    assert "--die-with-parent" in read_only

    writable = se.bwrap_profile_args(
        SandboxExecutionPolicy("workspace-write", str(tmp_path))
    )
    bind_at = writable.index("--bind")
    assert writable[bind_at + 1:bind_at + 3] == [
        se.canonical_path(str(tmp_path)), se.canonical_path(str(tmp_path))
    ]
    assert "--tmpfs" in writable


def test_seatbelt_profile_denies_writes_then_allows_the_roots(tmp_path: Path):
    args = se.seatbelt_profile_args(
        SandboxExecutionPolicy("workspace-write", str(tmp_path))
    )
    assert args[0] == "-p"
    profile = args[1]
    assert "(deny file-write*)" in profile
    assert '(literal "/dev/null")' in profile
    assert se.canonical_path(str(tmp_path)).replace("\\", "\\\\") in profile
    assert "(subpath " in profile


def test_probe_bwrap_reports_unusable_on_a_missing_binary():
    def spawn(*_args, **_kwargs):
        raise FileNotFoundError(errno.ENOENT, "no bwrap")

    assert se.probe_bwrap(spawn=spawn) is False


def test_probe_bwrap_and_seatbelt_use_the_real_profile_and_degrade_safely():
    seen: list[list[str]] = []

    def ok(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    assert se.probe_bwrap(spawn=ok) is True
    assert seen[0][0] == "bwrap"
    assert seen[0][-2:] == ["--", "true"]
    assert "--ro-bind" in seen[0]

    assert se.probe_seatbelt("/opt/sandbox-exec", spawn=ok) is True
    assert seen[1][0] == "/opt/sandbox-exec"
    assert seen[1][1] == "-p"

    def failing(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1)

    assert se.probe_bwrap(spawn=failing) is False
    assert se.probe_seatbelt(spawn=failing) is False


def test_probe_windows_acl_external_runner_shape():
    seen: list[list[str]] = []

    def ok(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    assert se.probe_windows_acl(["node", "runner.js"], 1234, spawn=ok) is True
    argv = seen[0]
    assert argv[:2] == ["node", "runner.js"]
    assert argv[argv.index("--mode") + 1] == "read-only"
    assert argv[-4:] == ["cmd", "/c", "exit", "0"]
    # Infinite/zero/NaN bounds are rejected instead of meaning "no timeout".
    with pytest.raises(ValueError):
        se.probe_windows_acl(["node"], 0, spawn=ok)
    with pytest.raises(ValueError):
        se.probe_bwrap(float("inf"), spawn=ok)
    assert se.probe_windows_acl([], spawn=ok) is False


@pytest.mark.skipif(sys.platform != "win32", reason="the ACL probe is Windows-only")
def test_probe_windows_acl_runs_a_real_restricted_child():
    """The in-process probe spawns a real token-restricted `cmd` and exits 0."""
    assert se.probe_windows_acl() is True


@pytest.mark.skipif(sys.platform == "win32", reason="only non-Windows hosts lack the ACL backend")
def test_probe_windows_acl_is_false_off_windows():
    assert se.probe_windows_acl() is False


def test_runner_dialect_constants_match_dsh():
    assert se.WINDOWS_ACL_RUNNER_FAILURE_EXIT == 127
    assert "windows-acl-run: " in se.WINDOWS_ACL_RUNNER_FAILURE_RULES[0].fatal_signatures
    assert se.WINDOWS_ACL_RUNNER_FAILURE_RULES[0].allowed_exit_codes == (127,)
    assert "access is denied" in se.WINDOWS_ACL_DENIAL_SIGNATURES
    assert se.BWRAP_DENIAL_SIGNATURES == ("read-only file system",)
    assert se.SEATBELT_DENIAL_SIGNATURES == ("operation not permitted",)

