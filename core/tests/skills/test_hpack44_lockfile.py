"""HPACK-44 checksum lockfile tests: record, drift, corruption, atomic concurrency."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from atlas.skills.lockfile import (
    LOCK_VERSION,
    LockEntry,
    LockfileCorruptError,
    SkillLockfile,
    tree_digest,
)

pytestmark = pytest.mark.unit


def _write(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")
    return path


def _skill(root: Path, name: str = "demo-skill") -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    _write(directory, "SKILL.md", "# demo\n")
    _write(directory, "notes.md", "notes\n")
    return directory


def test_record_and_verify_clean_tree(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    directory = _skill(root)
    lock = SkillLockfile(root)
    entry = lock.record(
        directory, name="demo-skill", version="1.0.0", source="hub", revision="r1",
    )
    assert entry.digest == tree_digest(directory)
    assert set(entry.files) == {"SKILL.md", "notes.md"}
    verification = lock.verify("demo-skill", directory)
    assert verification.ok is True
    assert verification.to_dict() == {
        "ok": True, "missing": [], "modified": [], "extra": [],
    }
    assert lock.entries()[0]["name"] == "demo-skill"
    assert lock.verify_all(root)["demo-skill"].ok is True


def test_modified_deleted_and_extra_files_are_reported(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    directory = _skill(root)
    lock = SkillLockfile(root)
    lock.record(directory, name="demo-skill", version="1", source="hub", revision="r")
    _write(directory, "notes.md", "changed\n")
    assert lock.verify("demo-skill", directory).modified == ("notes.md",)
    (directory / "notes.md").unlink()
    assert lock.verify("demo-skill", directory).missing == ("notes.md",)
    _write(directory, "new.md", "new\n")
    verification = lock.verify("demo-skill", directory)
    assert verification.missing == ("notes.md",)
    assert verification.extra == ("new.md",)
    assert verification.ok is False


def test_missing_directory_reports_missing_name(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    directory = _skill(root)
    lock = SkillLockfile(root)
    lock.record(directory, name="demo-skill", version="1", source="hub", revision="r")
    (directory / "SKILL.md").unlink()
    (directory / "notes.md").unlink()
    directory.rmdir()
    assert lock.verify("demo-skill", directory).missing == ("demo-skill",)
    assert lock.verify_all(root)["demo-skill"].missing == ("demo-skill",)


def test_corrupt_json_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    (root / "skills.lock.json").write_text("{not json", encoding="utf-8")
    lock = SkillLockfile(root)
    with pytest.raises(LockfileCorruptError):
        lock.load()
    with pytest.raises(LockfileCorruptError):
        lock.upsert(LockEntry(
            name="x", version="1", source="hub", revision="r",
            digest="0" * 64, files={}, installed_at="now",
        ))


def test_version_mismatch_and_illegal_entry_names_are_corrupt(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    lockfile_path = root / "skills.lock.json"
    lockfile_path.write_text(
        json.dumps({"version": LOCK_VERSION + 1, "skills": {}}), encoding="utf-8"
    )
    with pytest.raises(LockfileCorruptError):
        SkillLockfile(root).load()
    row = {
        "name": "safe-skill",
        "version": "1",
        "source": "hub",
        "revision": "r",
        "digest": "0" * 64,
        "files": {},
        "installed_at": "now",
    }
    lockfile_path.write_text(
        json.dumps({"version": LOCK_VERSION, "skills": {"../escape": row}}),
        encoding="utf-8",
    )
    with pytest.raises(LockfileCorruptError):
        SkillLockfile(root).load()
    lockfile_path.write_text(
        json.dumps({"version": LOCK_VERSION, "skills": {"bad\\name": row}}),
        encoding="utf-8",
    )
    with pytest.raises(LockfileCorruptError):
        SkillLockfile(root).load()


def test_concurrent_upserts_keep_json_parseable(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    lock = SkillLockfile(root)
    directories = []
    for index in range(6):
        directories.append(_skill(root, f"skill-{index}"))

    def record(index: int) -> None:
        lock.record(
            directories[index], name=f"skill-{index}", version="1", source="hub",
            revision=f"r{index}",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(record, range(6)))
    loaded = lock.load()
    assert len(loaded) == 6
    parsed = json.loads((root / "skills.lock.json").read_text(encoding="utf-8"))
    assert parsed["version"] == LOCK_VERSION
    assert sorted(parsed["skills"]) == [f"skill-{index}" for index in range(6)]
    assert [row["name"] for row in lock.entries()] == [
        f"skill-{index}" for index in range(6)
    ]


def test_tree_digest_is_deterministic_and_ignores_cache_dirs(tmp_path: Path) -> None:
    directory = tmp_path / "tree"
    _write(directory, "a.txt", "alpha\n")
    _write(directory, "b.txt", "beta\n")
    first = tree_digest(directory)
    second = tree_digest(directory)
    assert first == second
    _write(directory, "__pycache__/noise.pyc", "cache\n")
    assert tree_digest(directory) == first
    _write(directory, "b.txt", "changed\n")
    assert tree_digest(directory) != first


def test_symlinked_file_is_refused_on_record(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "skills"
    directory = _skill(root)
    link = directory / "linked.txt"
    link.write_text("linked\n", encoding="utf-8")
    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        return self == link or real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    lock = SkillLockfile(root)
    with pytest.raises(LockfileCorruptError):
        lock.record(directory, name="demo-skill", version="1", source="hub", revision="r")
