"""HPACK-57 pool harvest: five-state verdicts, lock semantics, tiers, archive and dry run.

Every case builds a real git repository with real linked worktrees and lets the module run its
actual read-only probes; locks are real ``git worktree lock`` reasons, and "live" pids are real
child processes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from atlas.worktree.pool_manager import (
    AUTO_TREE_PREFIXES,
    LockState,
    Verdict,
    archive_worktree,
    classify_worktree,
    default_pool_dir,
    prune_tier_hours,
    sweep_pool,
    worktree_lock_is_live,
)

pytestmark = pytest.mark.unit

_FIXED_DATE = "2026-01-01T00:00:00 +0000"
_LATER_DATE = "2026-02-01T00:00:00 +0000"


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


def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    date: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if date is not None:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env=env,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _commit(root: Path, name: str, text: str, message: str, date: str | None = None) -> str:
    (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", message, date=date)
    return _git(root, "rev-parse", "HEAD").stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _commit(root, "base.txt", "base\n", "base")
    return root


def _pool(repo: Path) -> Path:
    pool = default_pool_dir(repo)
    pool.mkdir(parents=True, exist_ok=True)
    return pool


def _worktree(repo: Path, branch: str, name: str | None = None) -> Path:
    path = _pool(repo) / (name or branch)
    _git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
    return path


def _age(path: Path, hours: float) -> float:
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))
    return stamp


def _spawn_sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_clean_merged_tree_is_pushed(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-clean")

    verdict = classify_worktree(repo, tree)

    assert verdict.verdict is Verdict.PUSHED
    assert verdict.reapable is True
    assert verdict.lock_state is LockState.UNLOCKED
    assert verdict.head == _git(repo, "rev-parse", "main").stdout.strip()
    assert verdict.base_ref == "main"


def test_unique_commit_is_unpushed_and_never_reapable(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-work")
    _commit(tree, "work.txt", "work\n", "unique work", date=_LATER_DATE)

    verdict = classify_worktree(repo, tree)

    assert verdict.verdict is Verdict.UNPUSHED
    assert verdict.reapable is False
    assert "ahead:1>20" not in verdict.evidence


def test_dirty_tree_is_dirty(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-dirty")
    (tree / "scratch.txt").write_text("unsaved\n", encoding="utf-8")

    verdict = classify_worktree(repo, tree)

    assert verdict.verdict is Verdict.DIRTY
    assert verdict.reapable is False


def test_squash_merge_is_squashed(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-squash")
    _commit(tree, "a.txt", "a\n", "a", date=_LATER_DATE)
    _commit(tree, "b.txt", "b\n", "b", date=_LATER_DATE)
    _git(repo, "merge", "--squash", "atlas-squash")
    _git(repo, "commit", "-q", "-m", "squash atlas-squash", date=_LATER_DATE)

    verdict = classify_worktree(repo, tree)

    assert verdict.verdict is Verdict.SQUASHED
    assert verdict.reapable is True
    assert "patch-id:aggregate" in verdict.evidence

    # A sweep persists the patch-equivalence verdict keyed by base..head.
    _age(tree, 36)
    sweep_pool(repo, dry_run=True, archive=False, now=time.time())
    cache = json.loads((repo / ".git" / "atlas-worktree-merge-cache.json").read_text(
        encoding="utf-8"
    ))
    assert "squashed" in cache["verdicts"].values()


def test_rebase_merge_is_rebased(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-rebase")
    first = _commit(tree, "a.txt", "a\n", "a", date=_LATER_DATE)
    second = _commit(tree, "b.txt", "b\n", "b", date=_LATER_DATE)
    _git(repo, "cherry-pick", first, second, date="2026-03-01T00:00:00 +0000")

    verdict = classify_worktree(repo, tree)

    assert verdict.verdict is Verdict.REBASED
    assert verdict.reapable is True
    assert "patch-id:per-commit" in verdict.evidence


def test_lock_held_by_a_live_pid_is_live(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-live")
    sleeper = _spawn_sleeper()
    try:
        _git(repo, "worktree", "lock", "--reason", f"atlas pid={sleeper.pid}", str(tree))
        assert worktree_lock_is_live(repo, tree) is LockState.LIVE

        verdict = classify_worktree(repo, tree)

        assert verdict.verdict is Verdict.LIVE
        assert verdict.reapable is False
    finally:
        sleeper.kill()
        sleeper.wait(timeout=30)


def test_unparseable_lock_reason_is_live(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-garbage")
    _git(repo, "worktree", "lock", "--reason", "atlas total nonsense", str(tree))

    assert worktree_lock_is_live(repo, tree) is LockState.LIVE
    assert classify_worktree(repo, tree).verdict is Verdict.LIVE


def test_lock_with_a_dead_pid_is_dead_and_still_reapable(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-dead")
    sleeper = _spawn_sleeper()
    dead_pid = sleeper.pid
    sleeper.kill()
    sleeper.wait(timeout=30)
    _git(repo, "worktree", "lock", "--reason", f"atlas pid={dead_pid}", str(tree))

    assert worktree_lock_is_live(repo, tree) is LockState.DEAD
    verdict = classify_worktree(repo, tree)
    assert verdict.verdict is Verdict.PUSHED
    assert verdict.lock_state is LockState.DEAD
    assert verdict.reapable is True

    _age(tree, 30)
    result = sweep_pool(repo, dry_run=False, archive=False, now=time.time())

    assert result.removed == (str(tree),)
    assert result.errors == ()
    assert not tree.exists()


def test_prune_tier_is_triple_for_human_named_trees(tmp_path):
    assert prune_tier_hours("atlas-abc", 24.0) == 24.0
    assert prune_tier_hours("subagent-abc", 10.0) == 10.0
    assert prune_tier_hours("my-feature", 24.0) == 72.0
    assert AUTO_TREE_PREFIXES == ("atlas-", "subagent-")

    repo = _repo(tmp_path)
    auto = _worktree(repo, "atlas-old")
    human = _worktree(repo, "human-old", name="human-old")
    _age(auto, 30)
    _age(human, 30)

    result = sweep_pool(repo, dry_run=True, now=time.time(), archive=False)

    assert result.examined == 1
    assert [verdict.name for verdict in result.candidates] == ["atlas-old"]
    assert [verdict.path for verdict in result.preserved] == []
    assert human.is_dir() and auto.is_dir()


def test_sweep_archives_evidence_before_removing(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-reap")
    _age(tree, 30)

    result = sweep_pool(repo, dry_run=False, archive=True, now=time.time())

    assert result.errors == ()
    assert result.removed == (str(tree),)
    assert len(result.archived) == 1
    evidence = json.loads(Path(result.archived[0]).read_text(encoding="utf-8"))
    assert evidence["verdict"] == "pushed"
    assert evidence["head"] == _git(repo, "rev-parse", "main").stdout.strip()
    assert evidence["reason"] == "pool-sweep"
    assert not tree.exists()


def test_sweep_dry_run_never_removes(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-dry")
    _age(tree, 30)

    result = sweep_pool(repo, dry_run=True, archive=False, now=time.time())

    assert result.dry_run is True
    assert result.planned == (str(tree),)
    assert result.removed == ()
    assert tree.is_dir()


def test_archive_bundles_a_tree_with_unique_commits(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-unique")
    head = _commit(tree, "unique.txt", "unique\n", "unique", date=_LATER_DATE)

    record_path = archive_worktree(repo, tree, archive_dir=tmp_path / "archive")
    record = json.loads(record_path.read_text(encoding="utf-8"))

    assert record["head"] == head
    assert record["bundle"] is not None
    bundle = Path(record["bundle"])
    assert bundle.is_file()
    listed = subprocess.run(
        ["git", "bundle", "list-heads", str(bundle)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert listed.returncode == 0
    assert head in listed.stdout


def test_sweep_refuses_a_pool_that_contains_the_main_checkout(tmp_path):
    repo = _repo(tmp_path)

    result = sweep_pool(repo, pool_dir=tmp_path, dry_run=False, archive=False)

    assert result.skipped_reason == "pool contains the main checkout"
    assert result.removed == ()
    assert repo.is_dir()


def _state_db(path: Path, cwd: str | None, *, ended: bool) -> Path:
    import sqlite3

    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, ended_at REAL, cwd TEXT, "
            "git_repo_root TEXT)"
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            ("session-1", 1.0 if ended else None, cwd, None),
        )
    return path


def test_lock_naming_a_store_with_a_resumable_session_is_live(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-retained")
    store = _state_db(tmp_path / "state.db", str(tree / "subdir"), ended=False)
    sleeper = _spawn_sleeper()
    dead_pid = sleeper.pid
    sleeper.kill()
    sleeper.wait(timeout=30)
    _git(repo, "worktree", "lock", "--reason", f"atlas pid={dead_pid} db={store}", str(tree))

    assert worktree_lock_is_live(repo, tree) is LockState.LIVE
    verdict = classify_worktree(repo, tree)
    assert verdict.verdict is Verdict.LIVE
    assert verdict.reapable is False


def test_lock_naming_a_store_with_only_ended_sessions_is_dead(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-ended")
    store = _state_db(tmp_path / "state.db", str(tree), ended=True)
    sleeper = _spawn_sleeper()
    dead_pid = sleeper.pid
    sleeper.kill()
    sleeper.wait(timeout=30)
    _git(repo, "worktree", "lock", "--reason", f"atlas pid={dead_pid} db={store}", str(tree))

    assert worktree_lock_is_live(repo, tree) is LockState.DEAD
    assert classify_worktree(repo, tree).reapable is True


def test_sweep_keeps_dirty_and_unpushed_trees(tmp_path):
    repo = _repo(tmp_path)
    dirty = _worktree(repo, "atlas-dirty-keep")
    (dirty / "unsaved.txt").write_text("work\n", encoding="utf-8")
    unpushed = _worktree(repo, "atlas-unpushed-keep")
    _commit(unpushed, "work.txt", "work\n", "unique work", date=_LATER_DATE)
    _age(dirty, 30)
    _age(unpushed, 30)

    result = sweep_pool(repo, dry_run=False, archive=True, now=time.time())

    assert result.planned == ()
    assert result.removed == ()
    assert dirty.is_dir() and unpushed.is_dir()
    verdicts = {verdict.name: verdict.verdict for verdict in result.preserved}
    assert verdicts == {"atlas-dirty-keep": Verdict.DIRTY, "atlas-unpushed-keep": Verdict.UNPUSHED}


def test_a_foreign_lock_is_treated_as_live(tmp_path):
    repo = _repo(tmp_path)
    tree = _worktree(repo, "atlas-foreign")
    _git(repo, "worktree", "lock", "--reason", "keep this checkout", str(tree))

    assert worktree_lock_is_live(repo, tree) is LockState.LIVE
    verdict = classify_worktree(repo, tree)
    assert verdict.verdict is Verdict.LIVE
    assert verdict.reapable is False
