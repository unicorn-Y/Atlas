"""HPACK-53: user-directory creation with a usable DACL (real directory + real icacls)."""

import os
import subprocess
import sys

import pytest

from atlas.tools.dir_acl import current_user_identity, grant_user_ace, make_user_dir


@pytest.mark.unit
def test_make_user_dir_creates_the_directory_and_is_idempotent(tmp_path) -> None:
    target = tmp_path / "state" / "locks"
    created = make_user_dir(target)
    assert created == target and target.is_dir()
    again = make_user_dir(target)
    assert again == target and target.is_dir()


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_make_user_dir_applies_exact_0700_mode_posix(tmp_path) -> None:
    target = tmp_path / "private"
    make_user_dir(target, mode=0o700)
    assert (target.stat().st_mode & 0o777) == 0o700
    nested = tmp_path / "a" / "b"
    make_user_dir(nested, mode=0o750)
    assert (nested.stat().st_mode & 0o777) == 0o750


@pytest.mark.unit
@pytest.mark.skipif(not sys.platform == "win32", reason="Windows DACL repair")
def test_make_user_dir_windows_acl_names_current_user(tmp_path) -> None:
    target = tmp_path / "secure"
    assert make_user_dir(target)
    identity = current_user_identity()
    assert identity  # DOMAIN\user from whoami
    listing = subprocess.run(
        ["icacls", str(target)], capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, check=False,
    )
    assert listing.returncode == 0, listing.stderr
    user = identity.rsplit("\\", 1)[-1]
    assert user.casefold() in listing.stdout.casefold()
    assert "(OI)(CI)" in listing.stdout  # inheriting: children stay usable
    # A repeat call repairs/re-grants the same directory without growing failures.
    assert grant_user_ace(target, identity=identity) is True
    assert make_user_dir(target).is_dir()


@pytest.mark.unit
@pytest.mark.skipif(not sys.platform == "win32", reason="Windows DACL repair")
def test_existing_directory_is_regranted_for_the_user(tmp_path) -> None:
    target = tmp_path / "preexisting"
    target.mkdir()  # created without the helper (e.g. by an earlier elevated run)
    make_user_dir(target, exist_ok=True)
    listing = subprocess.run(
        ["icacls", str(target)], capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, check=False,
    )
    user = current_user_identity().rsplit("\\", 1)[-1]
    assert user.casefold() in listing.stdout.casefold()


@pytest.mark.unit
def test_make_user_dir_honours_exist_ok_contract(tmp_path) -> None:
    target = tmp_path / "existing"
    target.mkdir()
    with pytest.raises(FileExistsError):
        make_user_dir(target, exist_ok=False)
