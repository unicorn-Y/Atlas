"""HPACK-57 git hygiene: stale locks, aborted transfers, broken shallow boundaries, graph slot.

The locked-file cases use real files with real mtimes; the "live writer" case keeps an actual
``git cat-file --batch`` process alive; shallow cases use a real ``--depth 1`` clone over
``file://``; the commit-graph case writes a real split graph and proves the single-slot guard on
the second call.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from atlas.worktree.git_hygiene import (
    STALE_LOCK_MIN_AGE_SECONDS,
    clear_stale_git_locks,
    clear_stale_tmp_packs,
    git_process_running,
    heal_shallow_history,
    prune_stale_shallow_grafts,
    refresh_commit_graph,
    repair_broken_shallow_boundaries,
)

pytestmark = pytest.mark.unit

_FIXED_DATE = "2026-01-01T00:00:00 +0000"


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Atlas Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@atlas.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Atlas Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@atlas.invalid")
    monkeypatch.setenv("GIT_AUTHOR_DATE", _FIXED_DATE)
    monkeypatch.setenv("GIT_COMMITTER_DATE", _FIXED_DATE)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _init_repo(root: Path, commits: int = 2) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    for index in range(commits):
        (root / f"file{index}.txt").write_text(f"line {index}\n", encoding="utf-8")
        _git(root, "add", f"file{index}.txt")
        _git(root, "commit", "-q", "-m", f"commit {index}")
    return root


def _age_file(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _no_git_processes() -> list[str]:
    return ["python.exe" if os.name == "nt" else "python", "pytest"]


def test_young_lock_is_kept_and_old_lock_is_removed(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    lock = repo / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    _age_file(lock, 60)

    removed = clear_stale_git_locks(repo, min_age_seconds=1, process_lister=_no_git_processes)

    assert removed == ()
    assert lock.exists()

    _age_file(lock, STALE_LOCK_MIN_AGE_SECONDS + 60)
    removed = clear_stale_git_locks(repo, min_age_seconds=1, process_lister=_no_git_processes)

    assert removed == (str(lock),)
    assert not lock.exists()


def test_object_store_locks_are_covered(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    locks = [
        repo / ".git" / "shallow.lock",
        repo / ".git" / "HEAD.lock",
        repo / ".git" / "MERGE_HEAD.lock",
        repo / ".git" / "objects" / "info" / "commit-graph.lock",
        repo / ".git" / "objects" / "pack" / "multi-pack-index.lock",
    ]
    for lock in locks:
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("", encoding="utf-8")
        _age_file(lock, STALE_LOCK_MIN_AGE_SECONDS + 60)

    removed = clear_stale_git_locks(repo, process_lister=_no_git_processes)

    assert set(removed) == {str(lock) for lock in locks}
    assert not any(lock.exists() for lock in locks)


def test_live_git_process_skips_the_whole_sweep(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    lock = repo / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    _age_file(lock, STALE_LOCK_MIN_AGE_SECONDS + 60)
    holder = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=str(repo),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert git_process_running() is True
        assert clear_stale_git_locks(repo) == ()
        assert lock.exists()
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.kill()
        holder.wait(timeout=30)


def test_tmp_pack_and_commit_graph_debris_is_removed(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    pack_dir = repo / ".git" / "objects" / "pack"
    graph_dir = repo / ".git" / "objects" / "info" / "commit-graphs"
    graph_dir.mkdir(parents=True, exist_ok=True)
    debris = [pack_dir / "tmp_pack_ab12", pack_dir / "tmp_idx_cd34", graph_dir / "tmp_graph_ef56"]
    for item in debris:
        item.write_bytes(b"debris")
        _age_file(item, STALE_LOCK_MIN_AGE_SECONDS + 60)

    removed = clear_stale_tmp_packs(repo, process_lister=_no_git_processes)

    assert set(removed) == {str(item) for item in debris}
    assert not any(item.exists() for item in debris)


def test_broken_shallow_boundary_is_repaired(tmp_path):
    origin = _init_repo(tmp_path / "origin", commits=3)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), str(clone))
    shallow = clone / ".git" / "shallow"
    tip = _git(clone, "rev-parse", "HEAD").stdout.strip()
    assert shallow.is_file() and tip in shallow.read_text(encoding="utf-8").split()

    shallow.write_text("", encoding="utf-8")
    assert _git(clone, "rev-list", "--count", "--all", check=False).returncode != 0

    repaired = repair_broken_shallow_boundaries(clone, process_lister=_no_git_processes)

    assert repaired == 1
    assert tip in shallow.read_text(encoding="utf-8").split()
    assert _git(clone, "rev-list", "--count", "--all", check=False).returncode == 0


def test_stale_shallow_grafts_are_pruned(tmp_path):
    origin = _init_repo(tmp_path / "origin", commits=3)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), str(clone))
    shallow = clone / ".git" / "shallow"
    tip = _git(clone, "rev-parse", "HEAD").stdout.strip()
    fake = "1" * 40
    shallow.write_text(f"{tip}\n{fake}\n", encoding="utf-8")

    pruned = prune_stale_shallow_grafts(clone, process_lister=_no_git_processes)

    assert pruned == 1
    remaining = shallow.read_text(encoding="utf-8").split()
    assert tip in remaining
    assert fake not in remaining
    assert _git(clone, "rev-list", "--count", "--all", check=False).returncode == 0


def test_commit_graph_writes_once_per_slot(tmp_path):
    repo = _init_repo(tmp_path / "repo", commits=3)

    first = refresh_commit_graph(repo)

    assert first.ran is True
    assert first.reason in ("written", "written_no_graph")
    assert first.graph_on_disk is True

    second = refresh_commit_graph(repo)

    assert second.ran is False
    assert second.reason == "slot_wait"
    assert second.graph_on_disk is True


def test_heal_shallow_history_unshallows_a_clone(tmp_path):
    origin = _init_repo(tmp_path / "origin", commits=3)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), str(clone))
    assert _git(clone, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"

    healed = heal_shallow_history(clone)

    assert healed is True
    assert not (clone / ".git" / "shallow").exists()
    assert _git(clone, "rev-parse", "--is-shallow-repository").stdout.strip() == "false"
