"""HPACK-57 creation side: ``.worktreeinclude`` guards and the cross-repo worktree registry.

Every check runs against a real temporary tree and a real git repository: the include list is
confirmed to be gitignored with ``git check-ignore``, the escape guards are exercised on actual
filesystem links, and the registry's cross-process lock is probed by concurrent writer processes
instead of a mock.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from atlas.worktree.includes import INCLUDE_FILE_NAME, copy_worktree_includes, include_entries
from atlas.worktree.registry import WorktreeRegistry, default_registry_path

pytestmark = pytest.mark.unit

_CORE_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    """Deterministic git for both the test commands and the module's own child processes."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Atlas Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@atlas.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Atlas Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@atlas.invalid")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("atlas\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_include_entries_reads_utf8_sig_and_ignores_comments(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / INCLUDE_FILE_NAME).write_bytes(
        b"\xef\xbb\xbf.env\n# a comment\n\n  certs/local.pem  \r\n"
    )
    assert include_entries(source) == (".env", "certs/local.pem")


def test_copy_links_directories_and_copies_files_from_a_gitignored_list(tmp_path):
    source = _init_repo(tmp_path / "source")
    _write(source / ".gitignore", ".env\ncerts/\n")
    _write(source / ".env", "TOKEN=local\n")
    _write(source / "certs" / "local.pem", "certificate\n")
    _write(source / INCLUDE_FILE_NAME, ".env\ncerts\n")
    _git(source, "add", ".gitignore", INCLUDE_FILE_NAME)
    _git(source, "commit", "-q", "-m", "include list")
    for ignored in (".env", "certs"):
        assert _git(source, "check-ignore", "-q", ignored, check=False).returncode == 0, ignored

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    result = copy_worktree_includes(source, worktree)

    assert result.rejected == ()
    assert ".env" in result.copied
    assert (worktree / ".env").read_text(encoding="utf-8") == "TOKEN=local\n"
    # A directory is linked where the platform allows it and copied where it does not.
    assert (worktree / "certs").is_dir()
    assert (worktree / "certs" / "local.pem").read_text(encoding="utf-8") == "certificate\n"
    if result.symlinked:
        assert result.symlinked == ("certs",)
        assert (worktree / "certs").is_symlink()
    else:
        assert result.copied == (".env", "certs")


def test_traversal_absolute_and_unc_entries_are_rejected(tmp_path):
    source = _init_repo(tmp_path / "source")
    _write(tmp_path / "outside.env", "outside\n")
    entries = ["../outside.env", "a/../../outside.env", "C:/Windows/win.ini", "/etc/passwd",
               r"\\server\share\x"]
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    result = copy_worktree_includes(source, worktree, names=entries)

    assert len(result.rejected) == len(entries)
    reasons = {entry: reason for entry, reason in result.rejected}
    assert reasons["../outside.env"] == "parent-directory traversal"
    assert reasons["a/../../outside.env"] == "parent-directory traversal"
    assert reasons["C:/Windows/win.ini"] == "absolute path"
    assert reasons["/etc/passwd"] == "absolute path"
    assert reasons[r"\\server\share\x"] == "absolute path"
    assert result.copied == ()
    assert not (worktree / "outside.env").exists()
    assert sorted(path.name for path in worktree.iterdir()) == []


def test_existing_destination_is_skipped_and_never_overwritten(tmp_path):
    source = _init_repo(tmp_path / "source")
    _write(source / ".env", "source\n")
    worktree = tmp_path / "worktree"
    _write(worktree / ".env", "worktree\n")

    result = copy_worktree_includes(source, worktree, names=[".env"])

    assert result.skipped == (".env",)
    assert result.copied == ()
    assert (worktree / ".env").read_text(encoding="utf-8") == "worktree\n"


def test_missing_entry_is_recorded_without_raising(tmp_path):
    source = _init_repo(tmp_path / "source")
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    result = copy_worktree_includes(source, worktree, names=["absent.env"])

    assert result.missing == ("absent.env",)
    assert result.rejected == ()


def test_source_symlink_escaping_the_root_is_rejected(tmp_path):
    source = _init_repo(tmp_path / "source")
    outside = tmp_path / "outside"
    _write(outside / "secret.txt", "secret\n")
    link = source / "escape"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        # Windows without Developer Mode cannot create a symlink; a junction resolves the same
        # way, so the containment guard is still exercised on a real filesystem link.
        created = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if created.returncode != 0:
            pytest.skip(f"host cannot create a symlink or junction: {created.stdout.strip()}")
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    result = copy_worktree_includes(source, worktree, names=["escape"])

    assert result.rejected == (("escape", "resolves outside the source root"),)
    assert not (worktree / "escape").exists()
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret\n"


def test_registry_register_list_and_forget(tmp_path):
    registry = WorktreeRegistry(tmp_path / "profile" / "worktree_repos.json")
    first = _init_repo(tmp_path / "repo-one")
    second = _init_repo(tmp_path / "repo-two")

    assert registry.repos() == ()
    assert registry.register(first) is True
    assert registry.register(first) is False
    registry.register(second)
    assert registry.repos() == (os.path.realpath(first), os.path.realpath(second))

    assert registry.forget(first) is True
    assert registry.forget(first) is False
    assert registry.repos() == (os.path.realpath(second),)
    document = json.loads(Path(registry.path).read_text(encoding="utf-8"))
    assert document["version"] == 1


def test_registry_drops_a_repository_that_no_longer_exists(tmp_path):
    registry = WorktreeRegistry(tmp_path / "worktree_repos.json")
    repo = _init_repo(tmp_path / "repo")
    registry.register(repo)
    (repo / ".git").rename(repo / ".git-moved")

    assert registry.repos() == ()
    assert registry.register(repo) is True
    stored = json.loads(Path(registry.path).read_text(encoding="utf-8"))
    assert stored["repos"] == []


def test_registry_survives_concurrent_writer_processes(tmp_path):
    registry_path = tmp_path / "worktree_repos.json"
    repos = [_init_repo(tmp_path / f"repo-{index}") for index in range(4)]
    code = (
        "import sys\n"
        "from atlas.worktree.registry import WorktreeRegistry\n"
        "registry = WorktreeRegistry(sys.argv[1])\n"
        "for _ in range(15):\n"
        "    registry.register(sys.argv[2])\n"
    )
    env = {**os.environ, "PYTHONPATH": str(_CORE_ROOT)}
    children = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(registry_path), str(repo)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for repo in repos
    ]
    try:
        for child in children:
            _stdout, stderr = child.communicate(timeout=120)
            assert child.returncode == 0, stderr
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()

    assert set(WorktreeRegistry(registry_path).repos()) == {
        os.path.realpath(repo) for repo in repos
    }


def test_registry_malformed_document_reads_as_empty(tmp_path):
    path = tmp_path / "worktree_repos.json"
    path.write_text("{not json", encoding="utf-8")

    assert WorktreeRegistry(path).repos() == ()
    assert default_registry_path().name == "worktree_repos.json"
