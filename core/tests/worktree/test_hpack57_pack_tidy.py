"""HPACK-57 pack tidy: real promisor packs, mmap proof, budget, keep-pins and merge.

Packs are built with ``git pack-objects`` in a real repository and marked promisor by writing the
marker git itself writes.  The module then proves redundancy against the pack indexes it parses
through ``mmap`` and either erases or merges them; assertions check the surviving object store with
``git cat-file`` so a lost object cannot pass unnoticed.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from atlas.worktree.pack_tidy import tidy_packs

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


def _run(
    args: list[str], cwd: Path, *, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        input=input_text,
        stdin=None if input_text is not None else subprocess.DEVNULL,
        check=False,
    )


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = _run(["git", "-C", str(cwd), *args], cwd)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _object_ids(repo: Path) -> list[str]:
    """Every object oid in the repository (``rev-list --objects`` lines also carry a path)."""
    output = _run(["git", "-C", str(repo), "rev-list", "--objects", "--all"], repo).stdout
    return [
        token
        for token in output.split()
        if len(token) == 40 and all(char in "0123456789abcdef" for char in token)
    ]


def _init_repo(tmp_path: Path, commits: int = 3) -> tuple[Path, list[str]]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    shas: list[str] = []
    for index in range(commits):
        (root / f"file{index}.txt").write_text(f"line {index}\n", encoding="utf-8")
        _git(root, "add", f"file{index}.txt")
        _git(root, "commit", "-q", "-m", f"commit {index}")
        shas.append(_git(root, "rev-parse", "HEAD").stdout.strip())
    return root, shas


def _pack(repo: Path, name: str, rev_args: list[str], *, age_hours: float = 2.0) -> Path:
    """Create a real pack from *rev_args*, mark it promisor and age it."""
    pack_dir = repo / ".git" / "objects" / "pack"
    listing = _run(["git", "-C", str(repo), "rev-list", "--objects", *rev_args], repo)
    assert listing.returncode == 0, listing.stderr
    result = _run(
        ["git", "-C", str(repo), "pack-objects", str(pack_dir / name)],
        repo,
        input_text=listing.stdout,
    )
    assert result.returncode == 0, result.stderr
    pack = pack_dir / f"{name}-{result.stdout.strip()}.pack"
    assert pack.is_file() and pack.with_suffix(".idx").is_file(), list(pack_dir.iterdir())
    pack.with_suffix(".promisor").write_bytes(b"")
    stamp = time.time() - age_hours * 3600
    for part in (pack, pack.with_suffix(".idx"), pack.with_suffix(".promisor")):
        os.utime(part, (stamp, stamp))
    return pack


def test_duplicate_pack_is_erased_and_unique_pack_is_kept(tmp_path):
    repo, shas = _init_repo(tmp_path)
    first = _pack(repo, "pack-dup-a", [shas[0]])
    second = _pack(repo, "pack-dup-b", [shas[0]])
    unique = _pack(repo, "pack-uniq", [shas[1], f"^{shas[0]}"])

    result = tidy_packs(repo, budget_seconds=30, target_packs=10, min_pack_age_seconds=0)

    assert result.partial_clone is True
    assert result.skipped_reason is None
    assert result.erased == 1
    assert result.freed_bytes > 0
    remaining = {pack.stem for pack in (repo / ".git" / "objects" / "pack").glob("pack-*.pack")}
    assert len(remaining) == 2
    assert len({first.stem, second.stem} & remaining) == 1
    assert unique.stem in remaining
    for oid in _object_ids(repo):
        assert _git(repo, "cat-file", "-e", oid, check=False).returncode == 0, oid


def test_keep_pinned_pack_is_never_deleted(tmp_path):
    repo, shas = _init_repo(tmp_path)
    pinned = _pack(repo, "pack-pinned", [shas[0]])
    duplicate = _pack(repo, "pack-copy", [shas[0]])
    pinned.with_suffix(".keep").write_text("atlas: pinned\n", encoding="utf-8")

    result = tidy_packs(repo, budget_seconds=30, target_packs=10, min_pack_age_seconds=0)

    assert result.erased == 1
    assert pinned.is_file()
    assert pinned.with_suffix(".keep").is_file()
    assert not duplicate.is_file()


def test_young_pack_is_left_alone(tmp_path):
    repo, shas = _init_repo(tmp_path)
    _pack(repo, "pack-a", [shas[0]], age_hours=0.0)
    _pack(repo, "pack-b", [shas[0]], age_hours=0.0)

    result = tidy_packs(repo, budget_seconds=30, target_packs=10, min_pack_age_seconds=3600)

    assert result.erased == 0
    assert result.packs_left == 2


def test_budget_of_zero_processes_no_unit(tmp_path):
    repo, shas = _init_repo(tmp_path)
    for index in range(3):
        _pack(repo, f"pack-{index}", [shas[index], f"^{shas[index - 1]}"] if index else [shas[0]])

    result = tidy_packs(repo, budget_seconds=0, target_packs=1, min_pack_age_seconds=0)

    assert result.out_of_time is True
    assert result.erased == 0
    assert result.merged == 0
    assert result.packs_left == 3


def test_packs_over_target_are_merged_without_losing_objects(tmp_path):
    repo, shas = _init_repo(tmp_path)
    _pack(repo, "pack-0", [shas[0]])
    _pack(repo, "pack-1", [shas[1], f"^{shas[0]}"])
    _pack(repo, "pack-2", [shas[2], f"^{shas[1]}"])
    objects = _object_ids(repo)

    result = tidy_packs(repo, budget_seconds=60, target_packs=1, min_pack_age_seconds=0)

    assert result.merged == 3
    assert result.packs_left == 1
    pack_dir = repo / ".git" / "objects" / "pack"
    survivors = list(pack_dir.glob("pack-*.pack"))
    assert len(survivors) == 1
    assert survivors[0].with_suffix(".promisor").is_file()
    for oid in objects:
        assert _git(repo, "cat-file", "-e", oid, check=False).returncode == 0, oid


def test_state_file_records_proven_unique_packs(tmp_path):
    repo, shas = _init_repo(tmp_path)
    _pack(repo, "pack-a", [shas[0]])
    unique = _pack(repo, "pack-b", [shas[1], f"^{shas[0]}"])

    tidy_packs(repo, budget_seconds=30, target_packs=10, min_pack_age_seconds=0)

    state_path = repo / ".git" / "atlas-pack-tidy.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["v"] == 2
    assert unique.stem in state["kept"]
    assert isinstance(state["merge_bytes"], int)
    assert set(state["seen"]) >= {unique.stem}


def test_a_complete_clone_is_skipped(tmp_path):
    repo, _shas = _init_repo(tmp_path)
    _git(repo, "repack", "-q", "-a", "-d")

    result = tidy_packs(repo, budget_seconds=10)

    assert result.partial_clone is False
    assert result.skipped_reason == "not a partial clone"
    assert result.erased == 0 and result.merged == 0
