"""HPACK-48: self-repository write guard and spill-file safety, on real trees.

Every assertion runs over a real temporary directory tree: a fake checkout with a
``.git`` metadata directory, protected source paths, a plain docs directory — and
for spills, an existing file with real permission bits, a real oversize file and
(where the platform allows it) a real symlink. The Windows branch of the
permission test asserts explicitly that the POSIX check was *skipped*, so the
absence of a check can never be mistaken for a passing check.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from pathlib import Path

import pytest

from atlas.security.audit.self_repo_guard import (
    DEFAULT_PROTECTED_PATHS,
    check_self_repo_write,
    find_repo_root,
    is_self_repo_path,
)
from atlas.security.audit.spill_safety import check_spill_path

pytestmark = pytest.mark.unit


@pytest.fixture
def fake_checkout(tmp_path):
    root = tmp_path / "atlas-repo"
    for relative in (
        ".git",
        "core/atlas",
        "core/tests",
        "scripts",
        "frontend/src",
        "docs",
        "data",
    ):
        (root / relative).mkdir(parents=True, exist_ok=True)
    (root / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    (root / "core" / "atlas" / "engine.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "core" / "pyproject.toml").write_text("[project]\nname = 'atlas'\n", encoding="utf-8")
    (root / "frontend" / "src" / "App.tsx").write_text("export {};\n", encoding="utf-8")
    return root


def _dir_link(target: Path, link: Path) -> None:
    """Create a real directory link: a junction on Windows, a symlink elsewhere.

    ``mklink /J`` needs no elevation (unlike ``os.symlink`` on Windows without
    Developer Mode) and produces a genuine reparse point, which is exactly the
    class ``spill_safety`` has to refuse.
    """
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if completed.returncode != 0:
            pytest.skip(f"junction creation unavailable: {completed.stderr.strip()}")
        return
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable on this platform/account: {type(exc).__name__}")


# --- self-repo guard ---------------------------------------------------------
def test_git_metadata_write_is_refused_even_with_override(fake_checkout):
    config = check_self_repo_write(fake_checkout / ".git" / "config", root=fake_checkout)
    assert config.allowed is False
    assert config.rule == "git-metadata"

    override = check_self_repo_write(
        fake_checkout / ".git" / "config", root=fake_checkout, allow_self_repo=True
    )
    assert override.allowed is False
    assert override.rule == "git-metadata"

    new_hook = check_self_repo_write(
        fake_checkout / ".git" / "hooks" / "pre-commit", root=fake_checkout, allow_self_repo=True
    )
    assert new_hook.allowed is False
    assert new_hook.rule == "git-metadata"


def test_nested_git_directory_is_refused(fake_checkout):
    nested = fake_checkout / "docs" / "vendor" / ".git" / "HEAD"
    decision = check_self_repo_write(nested, root=fake_checkout, allow_self_repo=True)
    assert decision.allowed is False
    assert decision.rule == "git-metadata"


@pytest.mark.parametrize(
    "relative",
    [
        "core/atlas/engine.py",
        "core/atlas/new_module.py",
        "core/pyproject.toml",
        "core/tests/test_something.py",
        "scripts/deploy.py",
        "frontend/src/App.tsx",
        "frontend/src/components/New.tsx",
    ],
)
def test_source_tree_writes_are_denied_by_default_then_overridden(fake_checkout, relative):
    target = fake_checkout / relative
    denied = check_self_repo_write(target, root=fake_checkout)
    assert denied.allowed is False
    assert denied.rule == "self-repo-source-tree"
    assert "source tree" in denied.reason

    allowed = check_self_repo_write(target, root=fake_checkout, allow_self_repo=True)
    assert allowed.allowed is True
    assert allowed.rule == "self-repo-override"

    delete = check_self_repo_write(
        target, root=fake_checkout, operation="delete", allow_self_repo=True
    )
    assert delete.allowed is True
    assert delete.operation == "delete"


def test_unprotected_and_outside_paths_stay_writable(fake_checkout, tmp_path):
    docs = check_self_repo_write(fake_checkout / "docs" / "note.md", root=fake_checkout)
    assert docs.allowed is True
    assert docs.rule == "unprotected-path"

    outside = check_self_repo_write(tmp_path / "elsewhere.txt", root=fake_checkout)
    assert outside.allowed is True
    assert outside.rule == "outside-repository"

    unchecked = check_self_repo_write(tmp_path / "another" / "file.txt")
    assert unchecked.allowed is True
    assert unchecked.rule in {"no-repository", "outside-repository"}


def test_checkout_root_is_refused(fake_checkout):
    decision = check_self_repo_write(fake_checkout, root=fake_checkout)
    assert decision.allowed is False
    assert decision.rule == "repository-root"


def test_dotdot_path_cannot_smuggle_a_protected_write(fake_checkout):
    disguised = fake_checkout / "docs" / ".." / "core" / "engine.py"
    decision = check_self_repo_write(disguised, root=fake_checkout)
    assert decision.allowed is False
    assert decision.rule == "self-repo-source-tree"


def test_custom_protected_paths_override_the_default(fake_checkout):
    docs = check_self_repo_write(
        fake_checkout / "docs" / "note.md", root=fake_checkout, protected=("docs",)
    )
    assert docs.allowed is False
    assert docs.rule == "self-repo-source-tree"

    core = check_self_repo_write(
        fake_checkout / "core" / "atlas" / "engine.py",
        root=fake_checkout,
        protected=("docs",),
    )
    assert core.allowed is True
    assert core.rule == "unprotected-path"
    assert "core" in DEFAULT_PROTECTED_PATHS


def test_link_into_the_checkout_is_seen_through(fake_checkout, tmp_path):
    link = tmp_path / "linked-core"
    _dir_link(fake_checkout / "core", link)
    decision = check_self_repo_write(link / "atlas" / "engine.py", root=fake_checkout)
    assert decision.allowed is False
    assert decision.rule == "self-repo-source-tree"
    assert "core" in str(decision.path)


def test_find_repo_root_and_membership(fake_checkout):
    assert find_repo_root(fake_checkout) == fake_checkout
    assert find_repo_root(fake_checkout / "core" / "atlas") == fake_checkout
    assert is_self_repo_path(fake_checkout / "core" / "atlas" / "engine.py") is True
    assert is_self_repo_path(fake_checkout / ".git" / "config") is True
    assert is_self_repo_path(fake_checkout / "docs" / "note.md") is False


# --- spill safety ------------------------------------------------------------
@pytest.fixture
def spill_root(tmp_path):
    root = tmp_path / "spill-root"
    root.mkdir()
    return root


def test_spill_target_inside_root_is_allowed(spill_root):
    decision = check_spill_path(spill_root / "spill-0001.bin", root=spill_root)
    assert decision.allowed is True
    assert decision.rule == "ok"
    # The permission assertion did not run on Windows — and says so.
    assert ("posix-permission-mode" in decision.skipped_checks) == (os.name == "nt")


def test_spill_escape_and_root_itself_are_refused(spill_root):
    escape = check_spill_path(spill_root / ".." / "outside.bin", root=spill_root)
    assert escape.allowed is False
    assert escape.rule == "escaped-root"

    itself = check_spill_path(spill_root, root=spill_root)
    assert itself.allowed is False
    assert itself.rule == "path-is-root"


@pytest.mark.parametrize(
    "name", ["CON", "con.txt", "NUL.bin", "lpt9.log", "spill\u0001.bin", "a" * 201]
)
def test_spill_unsafe_names_are_refused(spill_root, name):
    decision = check_spill_path(spill_root / name, root=spill_root)
    assert decision.allowed is False
    assert decision.rule == "bad-name"


def test_spill_trailing_dot_or_space_name(spill_root):
    """Win32 strips trailing dots/spaces, POSIX keeps them: assert each behaviour."""
    if os.name == "nt":
        # Win32 normalizes the path string itself (``trailing.`` -> ``trailing``),
        # so the decision is taken on the name the filesystem would really use.
        assert Path(os.path.abspath(spill_root / "trailing.")).name == "trailing"
        decision = check_spill_path(spill_root / "trailing.", root=spill_root)
        assert decision.allowed is True
        spaced = check_spill_path(spill_root / "trailing ", root=spill_root)
        assert Path(os.path.abspath(spill_root / "trailing ")).name == "trailing"
        assert spaced.allowed is True
    else:
        dotted = check_spill_path(spill_root / "trailing.", root=spill_root)
        assert dotted.allowed is False
        assert dotted.rule == "bad-name"
        spaced = check_spill_path(spill_root / "trailing ", root=spill_root)
        assert spaced.allowed is False
        assert spaced.rule == "bad-name"


def test_spill_size_limits(spill_root):
    existing = spill_root / "big.bin"
    existing.write_bytes(b"x" * 2048)
    over = check_spill_path(existing, root=spill_root, max_bytes=1024)
    assert over.allowed is False
    assert over.rule == "size-limit"
    assert over.size_bytes == 2048

    planned = check_spill_path(
        spill_root / "planned.bin", root=spill_root, max_bytes=1024, content_bytes=4096
    )
    assert planned.allowed is False
    assert planned.rule == "size-limit"


def test_spill_expect_type_checks(spill_root):
    directory = spill_root / "spill-dir"
    directory.mkdir()
    as_file = check_spill_path(directory, root=spill_root, expect="file")
    assert as_file.allowed is False
    assert as_file.rule == "not-a-file"

    as_dir = check_spill_path(directory, root=spill_root, expect="dir")
    assert as_dir.allowed is True

    plain = spill_root / "plain.bin"
    plain.write_bytes(b"data")
    expecting_dir = check_spill_path(plain, root=spill_root, expect="dir")
    assert expecting_dir.allowed is False
    assert expecting_dir.rule == "not-a-directory"


def test_spill_permissions_posix_only(spill_root):
    path = spill_root / "private.bin"
    path.write_bytes(b"secret")
    decision = check_spill_path(path, root=spill_root)
    if os.name == "nt":
        assert decision.allowed is True
        assert "posix-permission-mode" in decision.skipped_checks
        assert decision.mode is not None  # the mode was still sampled
    else:
        os.chmod(path, 0o644)
        denied = check_spill_path(path, root=spill_root)
        assert denied.allowed is False
        assert denied.rule == "insecure-mode"
        os.chmod(path, 0o600)
        accepted = check_spill_path(path, root=spill_root)
        assert accepted.allowed is True
        assert "posix-permission-mode" not in accepted.skipped_checks


def test_spill_link_leaf_is_refused(spill_root):
    real = spill_root / "real-dir"
    real.mkdir()
    link = spill_root / "linked-dir"
    _dir_link(real, link)
    decision = check_spill_path(link, root=spill_root, expect="dir")
    assert decision.allowed is False
    assert decision.rule == "symlink"


def test_spill_link_ancestor_is_refused(spill_root):
    real = spill_root / "real-sub"
    real.mkdir()
    link = spill_root / "linked-sub"
    _dir_link(real, link)
    decision = check_spill_path(link / "spill.bin", root=spill_root)
    assert decision.allowed is False
    assert decision.rule == "symlink"


def test_spill_link_escaping_the_root_is_refused(spill_root):
    outside = spill_root.parent / "outside-dir"
    outside.mkdir()
    link = spill_root / "escape-dir"
    _dir_link(outside, link)
    decision = check_spill_path(link / "spill.bin", root=spill_root)
    assert decision.allowed is False
    assert decision.rule in {"symlink", "escaped-root"}
    with contextlib.suppress(OSError):
        outside.rmdir()
