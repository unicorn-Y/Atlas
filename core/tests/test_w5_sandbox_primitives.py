"""W5-4 sandbox public primitives and provider contract tests.

Every name here is a Wave-5 P0 row from
``F08-P0-remaining.tsv``.  The tests exercise the *production* functions, not
private copies: the ACL module's private helpers delegate to these primitives
and the runner/provider call them on real execution paths.

Windows-only sections skip on other platforms; the cross-platform provider /
escalation vocabulary tests run everywhere.
"""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from atlas.safety import sandbox_escalation as se
from atlas.safety.sandbox_policy import SandboxExecutionPolicy

pytestmark = pytest.mark.unit


# --- escalation vocabulary + approveEscalation ------------------------------


def test_sandbox_escalation_error_constructor_codes():
    error = se.SandboxEscalationError("boom", se.ESCALATION_REJECTED)
    assert error.code == "SANDBOX_ESCALATION_REJECTED"
    assert "boom" in str(error)
    with pytest.raises(ValueError):
        se.SandboxEscalationError("boom", "NOT_A_CODE")


def test_sandbox_preparation_error_constructor_code_and_cause():
    cause = OSError(5, "access denied")
    error = se.SandboxPreparationError(
        "grant failed", se.SANDBOX_INVALID_TEMP_ROOT, cause=cause,
    )
    assert error.code == "SANDBOX_INVALID_TEMP_ROOT"
    assert error.cause is cause
    with pytest.raises(ValueError):
        se.SandboxPreparationError("x", "BAD_CODE")


def test_sandbox_invalid_root_error_constructor_fields():
    error = se.SandboxInvalidRootError(
        r"C:\link", "use the physical directory", subject="workspace root",
    )
    assert error.code == "SANDBOX_INVALID_ROOT"
    assert error.path == r"C:\link"
    assert "Invalid workspace root" in str(error)


class _Approver:
    def __init__(self, outcome: str | None = None, record: list | None = None) -> None:
        self.outcome = outcome
        self.calls = record if record is not None else []

    async def request(self, payload):
        self.calls.append(payload)
        return self.outcome


def _request(target: str, effective: str = "workspace-write") -> se.EscalationRequest:
    return se.EscalationRequest(
        requested_mode=target,
        justification="the build needs this directory",
        effective_mode=effective,
        subject="operation",
    )


@pytest.mark.asyncio
async def test_approve_escalation_grants_only_on_allowed_once():
    approver = _Approver("allowed-once")
    granted = await se.approve_escalation(
        _request("danger-full-access"), approver=approver, agent=object(),
        call_id="call-1", tool_name="local_file",
    )
    assert granted == "danger-full-access"
    payload = approver.calls[0]
    assert payload["sandbox_permissions"] == "danger-full-access"
    assert payload["risk"] == "critical"
    assert payload["operation"] == "sandbox_escalation"
    assert "escalate sandbox" in payload["reason"]


@pytest.mark.asyncio
async def test_approve_escalation_rejects_every_non_grant():
    with pytest.raises(se.SandboxEscalationError) as rejected:
        await se.approve_escalation(
            _request("danger-full-access"), approver=_Approver("rejected"), agent=object(),
        )
    assert rejected.value.code == "SANDBOX_ESCALATION_REJECTED"

    with pytest.raises(se.SandboxEscalationError) as cancelled:
        await se.approve_escalation(
            _request("danger-full-access"), approver=_Approver("cancelled"), agent=object(),
        )
    assert cancelled.value.code == "SANDBOX_ESCALATION_CANCELLED"

    with pytest.raises(se.SandboxEscalationError) as unavailable:
        await se.approve_escalation(
            _request("danger-full-access"), approver=_Approver("unavailable"), agent=object(),
        )
    assert unavailable.value.code == "SANDBOX_ESCALATION_UNAVAILABLE"


@pytest.mark.asyncio
async def test_approve_escalation_requires_approver_and_agent():
    with pytest.raises(se.SandboxEscalationError) as no_approver:
        await se.approve_escalation(_request("danger-full-access"), approver=None, agent=object())
    assert no_approver.value.code == "SANDBOX_ESCALATION_UNAVAILABLE"
    with pytest.raises(se.SandboxEscalationError) as no_agent:
        await se.approve_escalation(
            _request("danger-full-access"), approver=_Approver("allowed-once"), agent=None,
        )
    assert no_agent.value.code == "SANDBOX_ESCALATION_UNAVAILABLE"


@pytest.mark.asyncio
async def test_approve_escalation_repeating_effective_mode_needs_no_approval():
    approver = _Approver("rejected", record=[])
    granted = await se.approve_escalation(
        _request("workspace-write"), approver=approver, agent=None,
    )
    assert granted == "workspace-write"
    assert approver.calls == []


@pytest.mark.asyncio
async def test_approve_escalation_rejects_a_narrower_target():
    with pytest.raises(se.SandboxEscalationError) as narrowed:
        await se.approve_escalation(
            _request("read-only", effective="workspace-write"), approver=_Approver("allowed-once"),
        )
    assert narrowed.value.code == "SANDBOX_ESCALATION_INVALID_ARGUMENT"


def test_denial_diagnosis_is_approval_ready():
    diagnosis = se.denial_diagnosis(
        mode="workspace-write",
        blocked_path=r"C:\outside\x.txt",
        detail="file access denied",
        subject="operation",
    )
    payload = diagnosis.as_dict()
    assert payload["category"] == se.POLICY_DENIAL
    assert payload["can_escalate"] is True
    assert payload["escalation_target"] == "danger-full-access"
    assert payload["blocked_path"] == r"C:\outside\x.txt"
    marker = se.sandbox_denial_marker("workspace-write")
    assert marker == "[sandbox: file access denied under workspace-write mode]"


# --- remote SSH policy (Windows-hosted workspace) ---------------------------


def test_normalize_remote_path_handles_drive_spellings():
    from atlas.safety.ssh_sandbox import normalize_remote_path

    assert normalize_remote_path("D:/Temp/x") == "/D:/Temp/x"
    assert normalize_remote_path("D:\\Temp\\x") == "/D:/Temp/x"
    assert normalize_remote_path("/D:/Temp/x") == "/D:/Temp/x"
    assert normalize_remote_path("d:/temp/x") == "/D:/temp/x"
    assert normalize_remote_path("/srv/project") == "/srv/project"
    assert normalize_remote_path("relative/x") == "relative/x"


def test_remote_policy_accepts_windows_drive_paths_but_not_bare_drives():
    from atlas.safety.ssh_sandbox import RemotePosixPathPolicy, validate_remote_workspace

    # The workspace manager's own spelling is the leading-slash drive form.
    policy = RemotePosixPathPolicy(
        mode="workspace-write", workspace_root="/D:/Temp/w5/ssh-remote-root",
    )
    assert policy.check_write("D:/Temp/w5/ssh-remote-root/a.txt") == \
        "/D:/Temp/w5/ssh-remote-root/a.txt"
    assert policy.check_write("D:\\Temp\\w5\\ssh-remote-root\\a.txt") == \
        "/D:/Temp/w5/ssh-remote-root/a.txt"
    # Windows-hosted paths compare case-insensitively.
    assert policy.check_write("d:/temp/w5/SSH-REMOTE-ROOT/a.txt")
    for blocked in ("/etc/passwd", "D:/Temp/w5/other/a.txt", "//server/share/x"):
        with pytest.raises(Exception) as denied:
            policy.check_write(blocked)
        assert type(denied.value).__name__ == "SshSandboxDenied"

    # Grant/root positions stay strict: a bare drive or UNC is not an absolute
    # POSIX execution-world path.
    for bad in ("C:\\work", "D:/work", "\\\\server\\share", "relative/work"):
        with pytest.raises(Exception):
            validate_remote_workspace(bad)
    assert validate_remote_workspace("/D:/work") == "/D:/work"


# --- provider facade + roots ------------------------------------------------


def test_additional_root_returns_the_physical_directory(tmp_path: Path):
    from atlas.safety.sandbox_provider import additional_root

    real = tmp_path / "real"
    real.mkdir()
    assert additional_root(str(real)) == os.path.realpath(real)
    assert additional_root(real) == os.path.realpath(real)


def test_additional_root_rejects_missing_relative_and_alias(tmp_path: Path):
    from atlas.safety.sandbox_provider import additional_root

    with pytest.raises(se.SandboxInvalidRootError):
        additional_root(str(tmp_path / "missing"))
    with pytest.raises(se.SandboxInvalidRootError):
        additional_root("relative/dir")
    if sys.platform == "win32":
        target = tmp_path / "target"
        target.mkdir()
        alias = tmp_path / "alias"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(target)],
            capture_output=True, check=False,
        )
        if alias.exists():
            with pytest.raises(se.SandboxInvalidRootError) as marker:
                additional_root(str(alias))
            assert "physical directory" in str(marker.value)


def test_provider_roots_are_the_workspace_and_explicit_grants(tmp_path: Path):
    from atlas.safety.sandbox_provider import provider_roots

    workspace = tmp_path / "ws"
    extra = tmp_path / "extra"
    workspace.mkdir()
    extra.mkdir()
    policy = SandboxExecutionPolicy(
        mode="workspace-write",
        workspace_root=str(workspace),
        additional_writable_roots=(str(extra),),
    )
    roots = provider_roots(policy)
    assert os.path.realpath(str(workspace)) in roots
    assert os.path.realpath(str(extra)) in roots
    read_only = SandboxExecutionPolicy(mode="read-only", workspace_root=str(workspace))
    assert provider_roots(read_only) == ()


@pytest.mark.asyncio
async def test_provider_confine_contracts(tmp_path: Path):
    from atlas.safety.sandbox_provider import (
        DangerFullAccessProvider,
        HostAclSandboxProvider,
        SandboxProvider,
        UnavailableSandboxProvider,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    policy = SandboxExecutionPolicy(mode="workspace-write", workspace_root=str(workspace))

    assert isinstance(HostAclSandboxProvider(), SandboxProvider)
    provider = HostAclSandboxProvider()
    assert provider.name == "windows-acl"
    confined = await provider.confine(("cmd", "/c", "echo ok"), policy)
    argv = list(confined.argv)
    assert argv[0:3] == [sys.executable, "-m", "atlas.safety.windows_acl_sandbox"]
    assert argv[argv.index("--workspace") + 1] == os.path.realpath(workspace)
    assert argv[argv.index("--mode") + 1] == "workspace-write"
    assert argv[argv.index("--") + 1:] == ["cmd", "/c", "echo ok"]
    assert confined.enforcement == "full"

    full = DangerFullAccessProvider()
    full_policy = SandboxExecutionPolicy(mode="danger-full-access", workspace_root=str(workspace))
    assert (await full.confine(("echo", "x"), full_policy)).argv == ("echo", "x")

    with pytest.raises(Exception) as unavailable:
        await UnavailableSandboxProvider().confine(("echo", "x"), policy)
    assert type(unavailable.value).__name__ == "SandboxUnavailableError"


def test_resolve_sandbox_provider_names_the_backend(tmp_path: Path):
    from atlas.safety.sandbox_provider import resolve_sandbox_provider

    workspace = tmp_path / "ws"
    workspace.mkdir()
    policy = SandboxExecutionPolicy(mode="workspace-write", workspace_root=str(workspace))
    assert resolve_sandbox_provider(policy, available=lambda: True).provider_name == "windows-acl"
    assert resolve_sandbox_provider(policy, available=lambda: False).provider_name == "unavailable"
    full = SandboxExecutionPolicy(mode="danger-full-access", workspace_root=str(workspace))
    assert resolve_sandbox_provider(full).provider_name == "danger-full-access"


# --- Windows ACL primitives -------------------------------------------------

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 ACL primitives")


@win_only
def test_ffi_types_and_invalid_handle():
    from atlas.safety import windows_acl_sandbox as acl

    types = acl.ffi_types()
    assert {"HANDLE", "DWORD", "PVOID", "PPVOID", "OVERLAPPED"} <= set(types)
    assert acl.is_invalid_handle(None) is True
    assert acl.is_invalid_handle(0) is True
    assert acl.is_invalid_handle(-1) is True
    assert acl.is_invalid_handle(2**64 - 1) is True
    assert acl.is_invalid_handle(1234) is False


@win_only
def test_encode_and_decode_uint32_round_trip():
    from atlas.safety import windows_acl_sandbox as acl

    slot = acl.alloc_bytes(4)
    try:
        acl.encode_uint32(slot, 0xDEADBEEF)
        assert acl.decode_uint32_at(slot, 0) == 0xDEADBEEF
        with pytest.raises(ValueError):
            acl.encode_uint32(slot, 2**32)
    finally:
        acl._local_free(slot, "encode slot")


@win_only
def test_alloc_overlapped_is_zeroed_and_ptr_address_normalizes():
    from atlas.safety import windows_acl_sandbox as acl

    pointer = acl.alloc_overlapped()
    try:
        assert acl.ptr_address(pointer) == pointer
        for offset in range(0, 32, 4):
            assert acl.decode_uint32_at(pointer, offset) == 0
        assert acl.decode_ptr_at(pointer, 0) is None
    finally:
        acl._local_free(pointer, "overlapped")


@win_only
def test_same_sid_at_compares_all_fields():
    from atlas.safety import windows_acl_sandbox as acl

    left = acl._parse_sid("S-1-5-21-100-200-300")
    right = acl._parse_sid("S-1-5-21-100-200-300")
    other = acl._parse_sid("S-1-5-21-100-200-301")
    try:
        assert acl.same_sid_at(left, 0, right, 0) is True
        assert acl.same_sid_at(left, 0, other, 0) is False
        # The byte-buffer form (used by ACL parsing) agrees with the live form.
        raw = acl._sid_bytes(left)
        assert raw is not None
        assert acl.same_sid_at(raw, 0, right, 0) is True
        assert acl.same_sid_at(raw, 0, other, 0) is False
    finally:
        for pointer in (left, right, other):
            acl._local_free(pointer, "sid compare")


@win_only
def test_has_exact_entry_matches_acl_shape():
    from atlas.safety import windows_acl_sandbox as acl

    sid = acl._parse_sid("S-1-5-21-7-8-9")
    other = acl._parse_sid("S-1-5-18")
    try:
        sid_bytes = acl._sid_bytes(sid)
        assert sid_bytes is not None
        ace_size = 8 + len(sid_bytes)
        ace = bytes([acl.ACCESS_ALLOWED_ACE_TYPE, 0x03]) + \
            ace_size.to_bytes(2, "little") + \
            acl.GRANT_MASK.to_bytes(4, "little") + sid_bytes
        header = bytes([2, 0]) + (8 + len(ace)).to_bytes(2, "little") + \
            (1).to_bytes(2, "little") + b"\x00\x00"
        acl_raw = header + ace
        assert acl.has_exact_entry(
            acl_raw, acl.ACCESS_ALLOWED_ACE_TYPE, 0x03, acl.GRANT_MASK, sid,
        )
        assert not acl.has_exact_entry(
            acl_raw, acl.ACCESS_ALLOWED_ACE_TYPE, 0x03, acl.GRANT_MASK, other,
        )
        assert acl.has_exact_grant(acl_raw, sid)
    finally:
        acl._local_free(sid, "acl entry sid")
        acl._local_free(other, "acl other sid")


@win_only
def test_build_restricting_sids_and_token_construction_contract():
    from atlas.safety import windows_acl_sandbox as acl

    world = acl.make_well_known_sid(acl.WinWorldSid)
    low = acl.make_well_known_sid(acl.WinLowLabelSid)
    logon = 0
    try:
        array = acl.build_restricting_sids([world, low])
        assert len(array) == 2
        assert acl.ptr_address(array[0].Sid) == world
        with pytest.raises(ValueError):
            acl.build_restricting_sids([0])

        token = acl.open_current_process_token()
        try:
            logon = acl.find_logon_sid(token)
            restricted = acl.create_restricted_token(
                token, logon, [world], acl._RestrictingSidSet(world=world), "workspace-write",
            )
            assert restricted
            acl._close_best_effort(restricted)
            with pytest.raises(ValueError):
                acl.create_restricted_token(token, logon, [], acl._RestrictingSidSet(world), "workspace-write")
        finally:
            acl._close_best_effort(token)
    finally:
        acl._local_free(world, "world sid")
        acl._local_free(low, "low sid")
        acl._local_free(logon, "logon sid")


@win_only
def test_get_temp_path_and_require_directory(tmp_path: Path):
    from atlas.safety import windows_acl_sandbox as acl

    assert os.path.isdir(acl.get_temp_path())
    assert acl.require_directory("dir", str(tmp_path)) == str(tmp_path)
    with pytest.raises(ValueError):
        acl.require_directory("dir", str(tmp_path / "missing"))
    seen: list[str] = []
    with pytest.raises(ValueError):
        acl.require_directory("dir", str(tmp_path / "missing"), on_failure=seen.append)
    assert seen and "missing" in seen[0]


@win_only
def test_bindings_and_win32_are_cached_and_async_compatible():
    from atlas.safety import windows_acl_sandbox as acl

    first = acl.bindings()
    assert acl.win32_sync() is first
    assert asyncio.run(acl.win32()) is first
    assert callable(first.create_job_object)
    assert first.types["HANDLE"] is not None


@win_only
def test_free_sid_best_effort_reports_failures_without_raising():
    from atlas.safety import windows_acl_sandbox as acl

    sid = acl._parse_sid("S-1-5-18")
    failures: list[BaseException] = []
    acl.free_sid_best_effort(sid, "test sid", failures)
    assert failures == []
    acl.free_sid_best_effort(0, "null sid", failures)
    assert failures == []


@win_only
def test_parse_args_and_fail_contract():
    from atlas.safety import windows_acl_sandbox as acl

    parsed = acl.parse_args([
        "--workspace", r"C:\ws", "--temp", r"C:\tmp", "--mode", "read-only",
        "--", "cmd", "/c", "echo hi",
    ])
    assert parsed.workspace == r"C:\ws"
    assert parsed.temp == r"C:\tmp"
    assert parsed.mode == "read-only"
    assert parsed.command == "cmd"
    assert parsed.args == ("/c", "echo hi")
    assert parsed.seam_managed is False

    for raw in (
        ["--workspace", r"C:\ws"],
        ["--workspace", r"C:\ws", "--temp", r"C:\tmp", "--mode", "bogus", "--", "cmd"],
        ["--workspace", r"C:\ws", "--temp", r"C:\tmp", "--mode", "read-only", "--"],
        ["--unknown", "x"],
    ):
        with pytest.raises(acl.RunnerFailure):
            acl.parse_args(raw)


@win_only
def test_runner_main_confines_a_real_child(tmp_path: Path):
    from atlas.safety import windows_acl_sandbox as acl

    workspace = tmp_path / "ws"
    workspace.mkdir()
    temp_root = Path(tempfile.mkdtemp(prefix="w5-runner-temp-", dir=str(tmp_path)))
    acl.ensure_caller_write_owner(str(workspace))
    code = "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('runner-ok'); print('child-ran')"
    exit_code = acl.main([
        "--workspace", str(workspace),
        "--temp", str(temp_root),
        "--mode", "workspace-write",
        "--", sys.executable, "-c", code, str(workspace / "evidence.txt"),
    ])
    assert exit_code == 0
    assert (workspace / "evidence.txt").read_text(encoding="utf-8") == "runner-ok"


@win_only
def test_spawn_sandboxed_inherited_and_wait_for_exit_real_child(tmp_path: Path):
    from atlas.safety import windows_acl_sandbox as acl

    workspace = tmp_path / "ws"
    workspace.mkdir()
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    sandbox = acl.AclSandbox(
        writable_dirs=[str(workspace)],
        mode="workspace-write",
        temp_parent=str(temp_root),
        write_sid=acl.workspace_write_sid(os.path.realpath(workspace)),
    )
    api = acl.win32_sync()
    acl.ensure_caller_write_owner(str(workspace))
    sandbox.init()
    try:
        spawned = acl.spawn_sandboxed_inherited(
            api, sandbox._token,
            command=sys.executable, args=["-c", "import sys; sys.exit(0)"],
            cwd=str(workspace),
        )
        assert spawned.pid > 0 and spawned.process and spawned.job
        settled = acl.wait_for_exit(api, spawned.process, timeout=20)
        assert settled.exit_code == 0 and settled.timed_out is False
    finally:
        sandbox.dispose()


@win_only
def test_acl_sandbox_child_wait_uses_wait_for_exit(tmp_path: Path):
    from atlas.safety import windows_acl_sandbox as acl

    workspace = tmp_path / "ws"
    workspace.mkdir()
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    sandbox = acl.AclSandbox(
        writable_dirs=[str(workspace)],
        mode="workspace-write",
        temp_parent=str(temp_root),
        write_sid=acl.workspace_write_sid(os.path.realpath(workspace)),
    )
    acl.ensure_caller_write_owner(str(workspace))
    sandbox.init()
    try:
        child = sandbox.spawn(
            sys.executable, ["-c", "print('piped-ok')"], cwd=str(workspace),
        )
        settled = child.wait(20)
        assert settled.exit_code == 0
        assert b"piped-ok" in settled.stdout
        inherited = sandbox.spawn(
            sys.executable, ["-c", "pass"], cwd=str(workspace), stdio="inherit",
        )
        assert inherited.wait(20).exit_code == 0
    finally:
        sandbox.dispose()


# --- bundled diagnosis skill ------------------------------------------------


def test_parse_skill_and_register_acl_diagnosis_skill(tmp_path: Path):
    from atlas.safety.windows_acl_sandbox import (
        ACL_DIAGNOSIS_SKILL,
        parse_skill,
        register_acl_diagnosis_skill,
    )

    document = parse_skill(
        "---\nname: x\ndescription: diagnose it\n---\n\nBody text\n", "<inline>",
    )
    assert document.description == "diagnose it"
    assert document.content == "Body text"
    with pytest.raises(ValueError):
        parse_skill("no frontmatter", "<bad>")
    with pytest.raises(ValueError):
        parse_skill("---\nname: x\n---\nbody", "<bad>")

    registration = register_acl_diagnosis_skill(str(tmp_path))
    try:
        assert registration.name == ACL_DIAGNOSIS_SKILL
        assert os.path.isfile(registration.locator)
        assert os.path.isfile(registration.script)
        candidate = registration.as_candidate()
        assert candidate["resource_base"]["kind"] == "directory"
        assert "diagnose" in registration.content.lower()
    finally:
        registration.dispose()
    assert not os.path.isdir(registration.resource_dir)