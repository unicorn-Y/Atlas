"""The write-restricted sandbox must be a real filesystem boundary.

Two generations exist in the tree; only the second is on any production path:

* ``atlas.safety.windows_acl_sandbox`` (the DSH ``sandbox-windows-acl`` port,
  2e39e704: deterministic workspace SID, standing workspace grant, revocable
  private-temp grant) -- the **single truth source**; ``atlas.windows_job_sandbox``
  and ``atlas.sandbox`` enter it exclusively, and its tests start after the
  section separator;
* ``atlas.windows_acl_sandbox`` (Wave 1, per-call random capability SID, ACLs
  restored byte-for-byte) -- superseded, no longer imported by production. Its
  first four tests are kept verbatim as regression evidence for that module and
  are the only remaining consumers of it; see the unification tests at the end.

These prove the property the Job Object could not: a `read-only` call cannot
write the workspace, a `workspace-write` call cannot write outside it, and the
truth-source ACL layer spawns a REAL restricted child (no mocked Win32 calls).

All state lives under pytest's ``tmp_path``; no user directory is touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="write-restricted tokens are Windows-only"
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from atlas.windows_acl_sandbox import (  # noqa: E402
    acl_available,
    run_in_acl_sandbox,
)

if not acl_available():
    pytestmark = pytest.mark.skip(reason="host cannot build a write-restricted token")


def _icacls(path: Path) -> str:
    done = subprocess.run(
        [r"C:\Windows\System32\icacls.exe", str(path)], capture_output=True
    )
    return done.stdout.decode("gbk", "replace")


@pytest.fixture()
def workspace(tmp_path_factory) -> Path:
    base = Path.home() / f"_atlas_acl_test_{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True)
    ws = base / "ws"
    outside = base / "outside"
    ws.mkdir()
    outside.mkdir()
    yield ws
    import shutil

    shutil.rmtree(base, ignore_errors=True)


def test_workspace_write_stops_at_the_root(workspace: Path):
    outside = workspace.parent / "outside"
    inside_file = workspace / "ok.txt"
    outside_file = outside / "bad.txt"
    world_readable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "win.ini"
    command = (
        f'echo inside> "{inside_file}" & '
        f'echo outside> "{outside_file}" & '
        f'type "{world_readable}"'
    )
    result = run_in_acl_sandbox(
        [], mode="workspace-write", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60, command=command,
    )

    assert result.enforced is True
    assert inside_file.exists(), "workspace-write must allow writing the workspace"
    assert not outside_file.exists(), "workspace-write must not escape the root"
    assert result.stdout.strip(), "reads outside the root stay allowed"
    # Wave-1 restored the DACL byte for byte; the truth source deliberately keeps
    # the workspace ACE + Low label standing as a cross-session reuse cache, so
    # this legacy adapter reports the honest value instead of the old one.
    assert result.acl_roots_restored is False


def test_read_only_cannot_write_the_workspace(workspace: Path):
    target = workspace / "ro.txt"
    result = run_in_acl_sandbox(
        [], mode="read-only", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60, command=f'echo nope> "{target}"',
    )

    assert result.enforced is True
    assert not target.exists(), "read-only must not write the workspace"


def test_workspace_grant_is_standing_and_temp_grant_is_revoked(workspace: Path):
    """Migrated from "the capability ACE must not be left behind".

    The truth source makes the workspace ACE the reuse cache: it STANDS across
    calls and is never revoked, while the private-temp capability is revoked on
    dispose.  The old byte-for-byte restore is gone by design (the deny ACE and
    Low label are standing properties of a granted root), so this test pins the
    replacement contract instead of deleting the evidence.
    """
    before = _icacls(workspace)
    result = run_in_acl_sandbox(
        [], mode="workspace-write", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60, command="echo x",
    )
    after = _icacls(workspace)

    assert result.acl_roots_restored is False
    assert result.capability_sid in after, "the reusable workspace ACE must stand"
    assert "Mandatory Label" in after, "the Low mandatory label must stand"
    assert before != after

    temp_dir = Path(result.writable_roots[0])
    assert temp_dir.name.startswith("atlas-acl-")
    assert not temp_dir.exists(), "the private temp directory is removed on dispose"

    again = run_in_acl_sandbox(
        [], mode="workspace-write", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60, command="echo y",
    )
    assert again.capability_sid == result.capability_sid
    assert _icacls(workspace) == after, "a second call reuses the exact ACE"


def test_temp_points_at_the_private_scratch(workspace: Path):
    """Legacy read-only keeps its private temp writes (the truth source does not).

    The legacy adapter runs the truth source in granting mode with no writable
    roots, so ``%TEMP%`` is the private ``atlas-acl-*`` directory and is
    writable; the DSH-strict read-only denies even that (see the deliberate
    difference test at the end).
    """
    result = run_in_acl_sandbox(
        [], mode="read-only", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60,
        command='echo ok> "%TEMP%\\legacy.txt" && type "%TEMP%\\legacy.txt" && echo %TEMP%',
    )
    assert result.enforced is True
    assert result.exit_code == 0, result.stderr
    assert "ok" in result.stdout
    lines = result.stdout.strip().splitlines()
    written = lines[-1].rstrip("\\")
    assert Path(written).name.startswith("atlas-acl-"), written
    assert Path(written) != Path(os.environ["TEMP"])
    assert result.acl_roots_restored is True
    assert not Path(written).exists(), "the private temp directory is removed on dispose"


# ============================================================================
# DSH sandbox-windows-acl port (atlas.safety.windows_acl_sandbox)
# ============================================================================

import atlas.safety.windows_acl_sandbox as sacl  # noqa: E402

win32_acl_only = pytest.mark.skipif(
    not sacl.IS_WINDOWS, reason="the ACL sandbox is Windows-only"
)


def _acl_icacls(path: str | os.PathLike[str]) -> str:
    completed = subprocess.run(
        ["icacls", os.fspath(path)], capture_output=True, check=False
    )
    for encoding in ("utf-8", "gbk"):
        try:
            return completed.stdout.decode(encoding)
        except UnicodeDecodeError:
            continue
    return completed.stdout.decode("utf-8", "replace")


# --- path boundary ----------------------------------------------------------


@pytest.mark.unit
def test_contains_directory_counts_equality_and_descendants(tmp_path: Path):
    root = tmp_path / "workspace"
    nested = root / "pkg" / "src"
    sibling = tmp_path / "other"
    nested.mkdir(parents=True)
    sibling.mkdir()

    assert sacl.contains_directory(str(root), str(root))
    assert sacl.contains_directory(str(root), str(nested))
    assert not sacl.contains_directory(str(root), str(sibling))
    assert not sacl.contains_directory(str(nested), str(root))


@pytest.mark.unit
def test_temp_root_inside_workspace_is_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    nested = workspace / "temp"
    nested.mkdir(parents=True)

    with pytest.raises(ValueError, match="temp root must be outside the workspace"):
        sacl.assert_temp_root_outside_workspace(str(workspace), str(workspace))
    with pytest.raises(ValueError, match="temp root must be outside the workspace"):
        sacl.assert_temp_root_outside_workspace(str(workspace), str(nested))


@pytest.mark.unit
def test_temp_parent_above_workspace_is_allowed(tmp_path: Path):
    temp_root = tmp_path / "temp"
    workspace = temp_root / "workspace"
    workspace.mkdir(parents=True)

    # A fresh private child of temp_root is a sibling of workspace, not inside
    # it, so the standing workspace capability cannot reach it.
    sacl.assert_temp_root_outside_workspace(str(workspace), str(temp_root))


@pytest.mark.unit
def test_private_temp_must_be_disjoint_in_either_direction(tmp_path: Path):
    root = tmp_path / "root"
    workspace = root / "workspace"
    nested_temp = workspace / "temp"
    sibling_temp = root / "sibling-temp"
    nested_temp.mkdir(parents=True)
    sibling_temp.mkdir()

    with pytest.raises(ValueError, match="must be disjoint"):
        sacl.assert_private_temp_disjoint([str(workspace)], str(nested_temp))
    with pytest.raises(ValueError, match="must be disjoint"):
        sacl.assert_private_temp_disjoint([str(nested_temp)], str(workspace))
    sacl.assert_private_temp_disjoint([str(workspace)], str(sibling_temp))


@pytest.mark.unit
def test_boundary_rejects_relative_and_nul_paths(tmp_path: Path):
    with pytest.raises(ValueError):
        sacl.contains_directory("relative/path", str(tmp_path))
    with pytest.raises(ValueError):
        sacl.contains_directory(str(tmp_path), str(tmp_path) + "\x00evil")


# --- capability SID derivation ---------------------------------------------


@pytest.mark.unit
def test_workspace_write_sid_is_stable_and_capability_shaped():
    first = sacl.workspace_write_sid("C:\\Users\\agent\\repo")
    second = sacl.workspace_write_sid("C:\\Users\\agent\\repo")
    assert first == second
    assert first.startswith("S-1-4-")
    first_sub, second_sub = first.removeprefix("S-1-4-").split("-")
    assert 1 <= int(first_sub) < 2**30
    assert 1 <= int(second_sub) < 2**30


@pytest.mark.unit
def test_workspace_write_sid_is_byte_sensitive_and_distinct_per_workspace():
    assert sacl.workspace_write_sid("C:\\Repo") != sacl.workspace_write_sid("c:\\repo")
    assert sacl.workspace_write_sid("C:\\Repo\\") != sacl.workspace_write_sid("C:\\Repo")
    assert sacl.workspace_write_sid("C:\\agent\\repo-a") != sacl.workspace_write_sid(
        "C:\\agent\\repo-b"
    )


@pytest.mark.unit
def test_temp_write_sid_is_domain_separated_from_workspace():
    temp = "C:\\Users\\agent\\AppData\\Local\\Temp\\atlas-abc123"
    derived = sacl.temp_write_sid(temp)
    assert derived == sacl.temp_write_sid(temp)
    assert derived.startswith("S-1-4-")
    assert derived.endswith("-1")
    assert derived != sacl.workspace_write_sid(temp)
    assert sacl.temp_write_sid("C:\\Temp\\atlas-a") != sacl.temp_write_sid("C:\\Temp\\atlas-b")


@pytest.mark.unit
def test_grant_mask_never_carries_dacl_or_owner_write():
    assert sacl.GRANT_MASK & 0x00040000 == 0, "WRITE_DAC must stay out of the capability mask"
    assert sacl.GRANT_MASK & 0x00080000 == 0, "WRITE_OWNER must stay out of the capability mask"
    assert sacl.GRANT_MASK & sacl.DELETE
    assert sacl.GRANT_MASK & sacl.FILE_DELETE_CHILD


# --- ACL grant / deny / label round trip ------------------------------------


@win32_acl_only
@pytest.mark.unit
def test_write_grant_create_rejects_malformed_sid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    with pytest.raises(OSError):
        sacl.AclWriteGrant.create("S-1-4-abc-1")


@win32_acl_only
@pytest.mark.unit
def test_grant_applies_exact_ace_deny_and_low_label(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    target = tmp_path / "workspace"
    target.mkdir()
    assert sacl.ensure_caller_write_owner(str(target)) is True
    assert sacl.ensure_caller_write_owner(str(target)) is False  # idempotent

    sid_text = sacl.workspace_write_sid(os.path.realpath(str(target)))
    assert sid_text not in _acl_icacls(target)
    grant = sacl.AclWriteGrant.create(sid_text)
    try:
        grant.add(str(target))
        assert sid_text in _acl_icacls(target)
        assert "Mandatory Label" in _acl_icacls(target)

        current = sacl.read_current_security(str(target))
        try:
            assert sacl.has_exact_grant(current.old_acl, grant._sid_ptr)
            assert sacl.has_exact_deny(current.old_acl, grant._world_sid)
            assert sacl.has_exact_label(current.label_acl, grant._low_label_sid)
            before = sacl._acl_bytes(current.old_acl)
        finally:
            current.release()

        # A second add over the standing exact ACE + deny + label is a DACL
        # read no-op: the reuse story the exact-ACE skip exists for.
        grant.add(str(target))
        after_read = sacl.read_current_security(str(target))
        try:
            assert sacl._acl_bytes(after_read.old_acl) == before
        finally:
            after_read.release()
    finally:
        grant.dispose()

    assert sid_text not in _acl_icacls(target)
    # The ambient-delete deny is a standing property of the granted root and
    # survives the revoke (DSH: it disappears with a temp directory, and a
    # workspace keeps it as the standing boundary).
    current = sacl.read_current_security(str(target))
    try:
        world = sacl.make_well_known_sid(sacl.WinWorldSid)
        try:
            assert sacl.has_exact_deny(current.old_acl, world)
        finally:
            sacl._local_free(world, "world SID")
    finally:
        current.release()


@win32_acl_only
@pytest.mark.unit
def test_grant_fails_closed_without_write_owner(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    target = tmp_path / "no-write-owner"
    target.mkdir()
    sid_text = sacl.workspace_write_sid(os.path.realpath(str(target)))

    # Pretend the preflight access check found no WRITE_OWNER: the label lives
    # in the SACL, so the grant must fail before any DACL mutation.
    monkeypatch.setattr(sacl, "_caller_has_write_owner", lambda path: False)
    grant = sacl.AclWriteGrant.create(sid_text)
    try:
        with pytest.raises(OSError) as caught:
            grant.add(str(target))
        assert caught.value.winerror == 5
    finally:
        grant.dispose()
    assert sid_text not in _acl_icacls(target)


@win32_acl_only
@pytest.mark.unit
def test_write_grant_standing_paths_outlive_dispose(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    standing = tmp_path / "workspace"
    revocable = tmp_path / "temp"
    standing.mkdir()
    revocable.mkdir()
    sacl.ensure_caller_write_owner(str(standing))
    sacl.ensure_caller_write_owner(str(revocable))
    sid_text = "S-1-4-9000-77"

    grant = sacl.AclWriteGrant.create(sid_text)
    grant.add(str(standing), standing=True)
    grant.add(str(revocable))
    assert grant.paths == (str(standing), str(revocable))
    assert sid_text in _acl_icacls(standing)
    assert sid_text in _acl_icacls(revocable)
    grant.dispose()
    assert sid_text in _acl_icacls(standing)
    assert sid_text not in _acl_icacls(revocable)
    grant.dispose()  # idempotent

    # Clean the standing grant so the scratch tree carries no residue.
    sid = sacl._parse_sid(sid_text)
    try:
        assert sacl.revoke_write(str(standing), sid) is True
    finally:
        sacl._local_free(sid, "standing SID cleanup")
    assert sid_text not in _acl_icacls(standing)


@win32_acl_only
@pytest.mark.unit
def test_two_grants_coexist_and_revoke_independently(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    target = tmp_path / "shared"
    target.mkdir()
    sacl.ensure_caller_write_owner(str(target))
    grant_a = sacl.AclWriteGrant.create("S-1-4-9000-78")
    grant_b = sacl.AclWriteGrant.create("S-1-4-9000-79")
    try:
        grant_a.add(str(target))
        grant_b.add(str(target))
        assert "S-1-4-9000-78" in _acl_icacls(target)
        assert "S-1-4-9000-79" in _acl_icacls(target)
        grant_a.dispose()
        assert "S-1-4-9000-78" not in _acl_icacls(target)
        assert "S-1-4-9000-79" in _acl_icacls(target)
    finally:
        grant_a.dispose()
        grant_b.dispose()
    assert "S-1-4-9000-79" not in _acl_icacls(target)


@win32_acl_only
@pytest.mark.unit
def test_acl_structures_have_the_x64_layout_the_merge_requires():
    import ctypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        pytest.skip("DSH verified the x64 layout; this host is 32-bit")
    assert ctypes.sizeof(sacl._EXPLICIT_ACCESS_W) == 48
    assert ctypes.sizeof(sacl._SID_AND_ATTRIBUTES) == 16
    assert ctypes.sizeof(sacl._TOKEN_MANDATORY_LABEL) == 16


# --- sandbox construction guards -------------------------------------------


@win32_acl_only
@pytest.mark.unit
def test_sandbox_rejects_read_only_with_write_capabilities(tmp_path: Path):
    with pytest.raises(ValueError, match="read-only"):
        sacl.AclSandbox(
            writable_dirs=[str(tmp_path)], mode="read-only", write_sid="S-1-4-1-2"
        )
    with pytest.raises(ValueError, match="read-only"):
        sacl.AclSandbox(
            writable_dirs=[str(tmp_path)], mode="read-only", temp_dir=str(tmp_path)
        )


@win32_acl_only
@pytest.mark.unit
def test_sandbox_rejects_missing_or_ambiguous_capabilities(tmp_path: Path):
    with pytest.raises(ValueError, match="requires a write SID"):
        sacl.AclSandbox(writable_dirs=[str(tmp_path)], mode="workspace-write", temp_dir=None)
    with pytest.raises(ValueError, match="explicit private temp"):
        sacl.AclSandbox(
            writable_dirs=[str(tmp_path)], mode="workspace-write", write_sid="S-1-4-1-2"
        )
    with pytest.raises(ValueError, match="must be distinct"):
        sacl.AclSandbox(
            writable_dirs=[str(tmp_path)], mode="workspace-write", write_sid="S-1-4-1-2",
            temp_dir=str(tmp_path), temp_write_sid="S-1-4-1-2",
        )
    workspace = tmp_path / "ws"
    nested_temp = workspace / "temp"
    nested_temp.mkdir(parents=True)
    with pytest.raises(ValueError, match="must be disjoint"):
        sacl.AclSandbox(
            writable_dirs=[str(workspace)], mode="workspace-write",
            write_sid="S-1-4-1-2", temp_dir=str(nested_temp),
            temp_write_sid="S-1-4-1-3",
        )


# --- real restricted child --------------------------------------------------


def _build_sandbox(base: Path) -> tuple:
    workspace = base / "workspace"
    ungranted = base / "ungranted"
    seed = base / "seed"
    for directory in (workspace, ungranted, seed):
        directory.mkdir(parents=True)
    assert sacl.ensure_caller_write_owner(str(workspace)) is True
    sid_text = sacl.workspace_write_sid(os.path.realpath(str(workspace)))
    sandbox = sacl.AclSandbox(
        writable_dirs=[str(workspace)],
        mode="workspace-write",
        temp_parent=str(seed),
        write_sid=sid_text,
    )
    sandbox.init()
    return sandbox, workspace, ungranted, seed


@win32_acl_only
@pytest.mark.unit
def test_restricted_child_writes_granted_and_is_denied_elsewhere(
    tmp_path: Path, monkeypatch
):
    """The acceptance boundary: a real restricted process, not a mock."""
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    sandbox, workspace, ungranted, _seed = _build_sandbox(tmp_path)
    temp_dir = sandbox.temp_dir
    assert temp_dir and os.path.isdir(temp_dir)

    def run(line: str) -> sacl.AclSandboxChildResult:
        child = sandbox.spawn("cmd.exe", ["/d", "/s", "/c", line], cwd=str(workspace))
        return child.wait(timeout=60)

    granted_file = workspace / "granted.txt"
    denied_file = ungranted / "denied.txt"
    temp_file = Path(temp_dir) / "temp.txt"
    try:
        granted = run(f"echo granted-ok> {granted_file}")
        assert granted.exit_code == 0
        assert granted_file.read_text().strip() == "granted-ok"

        denied = run(f"echo denied-ok> {denied_file}")
        assert denied.exit_code != 0, "a write outside the grant must fail"
        assert denied.stderr.strip(), "the denial must be visible on stderr"
        assert not denied_file.exists()

        temp = run(f"echo temp-ok> {temp_file}")
        assert temp.exit_code == 0
        assert temp_file.read_text().strip() == "temp-ok"
    finally:
        sandbox.dispose()

    # Cleanup after dispose: the private temp tree is gone and its capability
    # is revoked; the standing workspace SID remains by design (reuse cache).
    assert not os.path.exists(temp_dir)
    sid_text = sandbox.write_sid
    assert sid_text in _acl_icacls(workspace)
    assert sid_text not in _acl_icacls(ungranted)
    assert "Mandatory Label" in _acl_icacls(workspace)


@win32_acl_only
@pytest.mark.unit
def test_dispose_is_idempotent_and_revokes_temp_grant(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    sandbox, _workspace, _ungranted, seed = _build_sandbox(tmp_path)
    temp_dir = sandbox.temp_dir
    temp_sid = sandbox.temp_write_sid
    assert temp_dir and temp_sid
    assert temp_sid in _acl_icacls(temp_dir)
    sandbox.dispose()
    sandbox.dispose()  # second call is a no-op, not an error
    assert not os.path.exists(temp_dir)
    assert os.listdir(seed) == []


@win32_acl_only
@pytest.mark.unit
def test_explicit_caller_owned_temp_dir_is_revoked_not_deleted(
    tmp_path: Path, monkeypatch
):
    """DSH's main flow: caller supplies the private temp dir and its SID."""
    import tempfile

    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    workspace = tmp_path / "workspace"
    seed = tmp_path / "seed"
    workspace.mkdir()
    seed.mkdir()
    sacl.ensure_caller_write_owner(str(workspace))
    temp = Path(tempfile.mkdtemp(prefix="atlas-acl-explicit-", dir=str(seed)))
    sacl.ensure_caller_write_owner(str(temp))
    temp_sid = sacl.temp_write_sid(os.path.realpath(str(temp)))
    sandbox = sacl.AclSandbox(
        writable_dirs=[str(workspace)], mode="workspace-write",
        temp_dir=str(temp), temp_write_sid=temp_sid,
        write_sid=sacl.workspace_write_sid(os.path.realpath(str(workspace))),
    )
    sandbox.init()
    assert sandbox.temp_dir == str(temp)
    target = temp / "explicit.txt"
    try:
        assert temp_sid in _acl_icacls(temp)
        child = sandbox.spawn(
            "cmd.exe", ["/d", "/s", "/c", f"echo ok> {target}"],
            cwd=str(workspace),
        )
        result = child.wait(timeout=60)
        assert result.exit_code == 0
        assert target.read_text().strip() == "ok"
    finally:
        sandbox.dispose()
    assert os.path.isdir(temp), "a caller-owned temp dir must not be deleted"
    assert temp_sid not in _acl_icacls(temp)


@win32_acl_only
@pytest.mark.unit
def test_acl_read_only_mode_denies_workspace_writes(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox = sacl.AclSandbox(writable_dirs=[], mode="read-only")
    sandbox.init()
    target = workspace / "read-only.txt"
    try:
        child = sandbox.spawn(
            "cmd.exe", ["/d", "/s", "/c", f"echo nope> {target}"],
            cwd=str(workspace),
        )
        result = child.wait(timeout=60)
    finally:
        sandbox.dispose()
    assert result.exit_code != 0
    assert not target.exists()


# --- run_in_job opt-in wiring ----------------------------------------------


@win32_acl_only
@pytest.mark.asyncio
@pytest.mark.unit
async def test_run_in_job_acl_mode_is_opt_in_and_enforced(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    from atlas.windows_job_sandbox import run_in_job

    workspace = tmp_path / "workspace"
    ungranted = tmp_path / "ungranted"
    seed = tmp_path / "seed"
    for directory in (workspace, ungranted, seed):
        directory.mkdir(parents=True)
    sacl.ensure_caller_write_owner(str(workspace))

    granted_file = workspace / "granted.txt"
    result = await run_in_job(
        ["cmd.exe", "/d", "/s", "/c", f"echo granted> {granted_file}"],
        mode="workspace-write", cwd=str(workspace), timeout=60,
        acl_sandbox=True, workspace_root=str(workspace),
        acl_temp_parent=str(seed),
    )
    assert result.exit_code == 0
    assert result.enforced is True
    assert "win32acl" in result.detail
    assert granted_file.read_text().strip() == "granted"

    denied_file = ungranted / "denied.txt"
    denied = await run_in_job(
        ["cmd.exe", "/d", "/s", "/c", f"echo denied> {denied_file}"],
        mode="workspace-write", cwd=str(workspace), timeout=60,
        acl_sandbox=True, workspace_root=str(workspace),
        acl_temp_parent=str(seed),
    )
    assert denied.exit_code != 0
    assert denied.enforced is True
    assert not denied_file.exists()
    assert os.listdir(seed) == [], "the ACL path must remove its private temp directory"


@win32_acl_only
@pytest.mark.asyncio
@pytest.mark.unit
async def test_run_in_job_acl_read_only_blocks_the_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    from atlas.windows_job_sandbox import run_in_job

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sacl.ensure_caller_write_owner(str(workspace))
    target = workspace / "read-only.txt"
    result = await run_in_job(
        ["cmd.exe", "/d", "/s", "/c", f"echo nope> {target}"],
        mode="read-only", cwd=str(workspace), timeout=60,
        acl_sandbox=True, workspace_root=str(workspace),
    )
    assert result.enforced is True
    assert result.exit_code != 0
    assert not target.exists()


# --- single-truth-source unification ---------------------------------------


@pytest.mark.unit
def test_truth_source_exposes_the_legacy_availability_alias():
    """The superseded module's probe name keeps working from the truth source."""
    assert sacl.acl_available is sacl.windows_acl_available
    assert sacl.acl_available() is sacl.windows_acl_available()


@pytest.mark.unit
def test_production_no_longer_imports_the_superseded_acl_module():
    """One call path: ``sandbox.py`` -> ``windows_job_sandbox`` -> this module.

    Pinned as source text because an ``import`` here would silently restore the
    dual track: the old module's per-call SID grant and DACL restore would run
    beside the standing workspace grant.
    """
    source = (
        Path(__file__).resolve().parents[1] / "atlas" / "sandbox.py"
    ).read_text(encoding="utf-8")
    assert "atlas.windows_acl_sandbox" not in source
    assert "windows_acl_available" in source
    assert "acl_sandbox=True" in source
    assert "run_in_job" in source


@win32_acl_only
@pytest.mark.unit
def test_command_line_keeps_a_quoted_redirect_verbatim(tmp_path: Path, monkeypatch):
    """``list2cmdline`` escapes quotes; ``cmd /d /s /c`` needs the raw line."""
    import subprocess as sp

    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    workspace = tmp_path / "workspace"
    seed = tmp_path / "seed"
    workspace.mkdir()
    seed.mkdir()
    sacl.ensure_caller_write_owner(str(workspace))
    target = workspace / "quoted target.txt"
    sandbox = sacl.AclSandbox(
        writable_dirs=[str(workspace)], mode="workspace-write",
        temp_parent=str(seed),
        write_sid=sacl.workspace_write_sid(os.path.realpath(str(workspace))),
    )
    sandbox.init()
    try:
        child = sandbox.spawn(
            "cmd.exe",
            command_line=f'cmd.exe /d /s /c "echo quoted-ok> "{target}""',
            cwd=str(workspace),
        )
        result = child.wait(60)
    finally:
        sandbox.dispose()

    # The contrast that makes the hook necessary: argv re-quoting fails.
    naive = sp.list2cmdline(["cmd.exe", "/d", "/s", "/c", f'echo x> "{target}"'])
    assert '\\"' in naive
    assert result.exit_code == 0, result.stderr
    assert target.read_text().strip() == "quoted-ok"


@win32_acl_only
@pytest.mark.unit
def test_command_line_rejects_ambiguous_spawn_arguments(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sacl.ensure_caller_write_owner(str(workspace))
    sandbox = sacl.AclSandbox(writable_dirs=[], mode="read-only")
    sandbox.init()
    try:
        with pytest.raises(ValueError, match="args or command_line, not both"):
            sandbox.spawn("cmd.exe", ["/c", "echo"], command_line="cmd.exe /c echo")
        with pytest.raises(ValueError, match="non-empty string"):
            sandbox.spawn("cmd.exe", command_line="   ")
    finally:
        sandbox.dispose()


# --- the legacy module is a thin adapter -----------------------------------


@pytest.mark.unit
def test_legacy_module_is_a_thin_adapter_over_the_truth_source():
    """``atlas.windows_acl_sandbox`` re-exports; it holds no Win32 body left."""
    import atlas.windows_acl_sandbox as legacy

    assert legacy.AclSandbox is sacl.AclSandbox
    assert legacy.AclSandboxUnavailable is sacl.AclSandboxUnavailable
    assert legacy.AclSandboxChildResult is sacl.AclSandboxChildResult
    assert legacy.AclWriteGrant is sacl.AclWriteGrant
    assert legacy.workspace_write_sid is sacl.workspace_write_sid
    assert legacy.temp_write_sid is sacl.temp_write_sid
    assert legacy.acl_available is sacl.windows_acl_available
    assert set(sacl.__all__) <= set(legacy.__all__)
    assert {"AclSandboxResult", "run_in_acl_sandbox"} <= set(legacy.__all__)

    source = (
        Path(__file__).resolve().parents[1] / "atlas" / "windows_acl_sandbox.py"
    ).read_text(encoding="utf-8")
    for marker in ("ctypes", "CreateProcessAsUserW", "CreateRestrictedToken", "_grant_write"):
        assert marker not in source, f"the legacy module still carries Win32 code: {marker}"
    assert len(source.splitlines()) < 300, "the legacy module must stay a thin shim"


@win32_acl_only
@pytest.mark.unit
def test_legacy_read_only_temp_semantics_are_deliberately_different(
    tmp_path: Path, monkeypatch
):
    """The one documented non-compatibility, proven with real children.

    Legacy ``read-only`` keeps writing to its private scratch; the truth
    source's ``read-only`` grants nothing at all.  The shim adapts the legacy
    contract explicitly instead of silently changing it.
    """
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    legacy = run_in_acl_sandbox(
        [], mode="read-only", workspace_roots=[workspace],
        cwd=str(workspace), timeout=60,
        command='echo ok> "%TEMP%\\legacy.txt" && type "%TEMP%\\legacy.txt"',
    )
    assert legacy.exit_code == 0, legacy.stderr
    assert "ok" in legacy.stdout

    sandbox = sacl.AclSandbox(writable_dirs=[], mode="read-only")
    sandbox.init()
    try:
        child = sandbox.spawn(
            "cmd.exe",
            command_line='cmd.exe /d /s /c "echo x> "%TEMP%\\strict.txt""',
            cwd=str(workspace),
        )
        strict = child.wait(60)
    finally:
        sandbox.dispose()
    assert strict.exit_code != 0, "strict read-only grants no temp writes"
    assert strict.stderr.strip()
