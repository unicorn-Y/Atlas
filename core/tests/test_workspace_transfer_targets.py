import os
import subprocess
from pathlib import Path

import pytest

from atlas.workspace_transfer import (
    WorkspaceAuthority,
    assert_same_authority,
    resolve_target,
)


def _make_directory_alias(link: Path, target: Path) -> bool:
    """Create a directory symlink, or a Windows junction without admin rights."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, timeout=20,
    )
    return result.returncode == 0 and link.exists()


def test_local_target_resolves_under_canonical_workspace(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    authority = WorkspaceAuthority.local(root)

    target = resolve_target(
        authority, "src/../README.md", expected_authority_id=authority.authority_id,
    )

    assert target.path == str(root / "README.md")
    assert target.transport == "local"


def test_local_target_rejects_parent_escape(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    authority = WorkspaceAuthority.local(root)

    with pytest.raises(PermissionError, match="outside"):
        resolve_target(authority, "../outside/file", expected_authority_id=authority.authority_id)


def test_local_target_rejects_symlink_escape_when_supported(tmp_path: Path):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    authority = WorkspaceAuthority.local(root)
    if not _make_directory_alias(root / "escape", outside):
        pytest.skip("The current Windows account cannot create symlinks or junctions")
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(authority, "escape/file", expected_authority_id=authority.authority_id)


def test_stale_local_authority_and_ssh_uri_substitution_are_rejected(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    authority = WorkspaceAuthority.local(root)

    with pytest.raises(PermissionError, match="authority changed"):
        resolve_target(authority, "file.txt", expected_authority_id="old-authority")
    with pytest.raises(PermissionError, match="cannot replace"):
        resolve_target(
            authority, "ssh://other/root/file", expected_authority_id=authority.authority_id,
        )


def test_remote_targets_use_pinned_authority_and_reject_escape():
    authority = WorkspaceAuthority.ssh("/srv/work", authority_id="sha256:resolved-config")
    target = resolve_target(
        authority, "src/../main.py", expected_authority_id="sha256:resolved-config",
    )

    assert target.path == "/srv/work/main.py"
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(
            authority, "../../etc/passwd", expected_authority_id="sha256:resolved-config",
        )
    with pytest.raises(PermissionError, match="authority changed"):
        resolve_target(authority, "main.py", expected_authority_id="sha256:other-config")


def test_transfer_pair_requires_same_transport_and_authority(tmp_path: Path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    authority_a = WorkspaceAuthority.local(root_a)
    authority_b = WorkspaceAuthority.local(root_b)
    source = resolve_target(authority_a, "in.txt", expected_authority_id=authority_a.authority_id)
    same_authority_destination = resolve_target(
        authority_a, "out.txt", expected_authority_id=authority_a.authority_id,
    )
    assert_same_authority(source, same_authority_destination)

    other_destination = resolve_target(
        authority_b, "out.txt", expected_authority_id=authority_b.authority_id,
    )
    with pytest.raises(PermissionError, match="different authorities"):
        assert_same_authority(source, other_destination)
