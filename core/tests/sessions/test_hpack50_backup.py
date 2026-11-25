"""HPACK-50 原子备份/校验/恢复：SQLite 一致性、篡改检测与路径遍历拒绝。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

from atlas.backup import (
    BackupError,
    BackupVerificationError,
    create_backup,
    restore_backup,
    verify_backup,
)

pytestmark = pytest.mark.unit


def _build_source(root: Path) -> Path:
    (root / "nested").mkdir(parents=True)
    (root / "notes.txt").write_text("hello backup", encoding="utf-8")
    (root / "nested" / "data.json").write_text('{"a": 1}', encoding="utf-8")
    connection = sqlite3.connect(root / "state.db")
    try:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        connection.execute("INSERT INTO t (v) VALUES ('row1')")
        connection.commit()
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO t (v) VALUES ('row2')")
        connection.commit()
    finally:
        connection.close()
    (root / "state.db-wal").write_bytes(b"stale wal")
    (root / "state.db-shm").write_bytes(b"stale shm")
    (root / "app.lock").write_text("lock", encoding="utf-8")
    (root / "server.sock").write_text("", encoding="utf-8")
    (root / "scratch.tmp").write_text("tmp", encoding="utf-8")
    return root


def test_create_verify_and_restore_real_backup(tmp_path):
    source = _build_source(tmp_path / "home")
    zip_path = tmp_path / "backup.zip"
    report = create_backup(source, zip_path)
    assert zip_path.exists()
    assert report.file_count == 3  # notes.txt, nested/data.json, state.db
    assert report.bytes_written == zip_path.stat().st_size > 0
    with zipfile.ZipFile(zip_path) as archive:
        names = archive.namelist()
    assert "state.db" in names
    assert not any(name.endswith(("-wal", "-shm", "-journal")) for name in names)
    assert "app.lock" not in names
    assert "server.sock" not in names
    assert "scratch.tmp" not in names

    verdict = verify_backup(zip_path)
    assert verdict["ok"] is True
    assert verdict.as_dict()["file_count"] == 3
    assert verdict.ok is True
    assert verdict.problems == []
    assert verdict.file_count == 3
    assert verdict.manifest is not None
    assert verdict.manifest["file_count"] == 3

    restored = restore_backup(zip_path, tmp_path / "restored")
    assert restored.file_count == 3
    assert restored.manifest is not None
    assert restored.manifest["format"] == "atlas.backup.zip.v1"
    assert (tmp_path / "restored" / "notes.txt").read_text(encoding="utf-8") == "hello backup"
    assert json.loads(
        (tmp_path / "restored" / "nested" / "data.json").read_text(encoding="utf-8")
    ) == {"a": 1}
    connection = sqlite3.connect(tmp_path / "restored" / "state.db")
    try:
        assert connection.execute("SELECT v FROM t ORDER BY id").fetchall() == [
            ("row1",),
            ("row2",),
        ]
    finally:
        connection.close()

    with pytest.raises(FileExistsError, match="非空"):
        restore_backup(zip_path, tmp_path / "restored")
    overwritten = restore_backup(zip_path, tmp_path / "restored", overwrite=True)
    assert overwritten.file_count == 3


def test_create_refuses_unsafe_destinations_and_conflicts(tmp_path):
    source = _build_source(tmp_path / "home")
    with pytest.raises(ValueError, match="不能位于源目录内"):
        create_backup(source, source / "inside.zip")
    existing = tmp_path / "existing.zip"
    existing.write_bytes(b"x")
    with pytest.raises(FileExistsError, match="已存在"):
        create_backup(source, existing)
    create_backup(source, existing, overwrite=True)
    assert verify_backup(existing).ok

    conflict = tmp_path / "conflict"
    conflict.mkdir()
    (conflict / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(BackupError, match="manifest.json"):
        create_backup(conflict, tmp_path / "conflict.zip")


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_tampered_archive_fails_verification_and_restore_leaves_target_absent(tmp_path):
    source = _build_source(tmp_path / "home")
    good = create_backup(source, tmp_path / "good.zip").path
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(good) as reader, zipfile.ZipFile(tampered, "w") as writer:
        for info in reader.infolist():
            data = reader.read(info)
            if info.filename == "notes.txt":
                data = b"tampered-data"
            writer.writestr(info, data)
    verdict = verify_backup(tampered)
    assert verdict.ok is False
    assert any("成员大小不符" in problem for problem in verdict.problems)
    assert any("成员哈希不符" in problem for problem in verdict.problems)

    target = tmp_path / "untouched"
    with pytest.raises(BackupVerificationError, match="备份校验失败"):
        restore_backup(tampered, target)
    assert not target.exists()
    assert not (tmp_path / "notes.txt").exists()

    manifest_tampered = tmp_path / "manifest-tampered.zip"
    with zipfile.ZipFile(good) as reader, zipfile.ZipFile(manifest_tampered, "w") as writer:
        for info in reader.infolist():
            data = reader.read(info)
            if info.filename == "manifest.json":
                manifest = json.loads(data)
                manifest["file_count"] = 99
                data = json.dumps(manifest).encode("utf-8")
            writer.writestr(info, data)
    manifest_verdict = verify_backup(manifest_tampered)
    assert manifest_verdict.ok is False
    assert any("file_count 不符" in problem for problem in manifest_verdict.problems)


def _write_zip(path: Path, members: dict[str, bytes], manifest: dict) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for name, payload in members.items():
            archive.writestr(name, payload)
    return path


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_traversal_absolute_and_duplicate_members_are_rejected(tmp_path):
    payload = b"evil"
    digest = hashlib.sha256(payload).hexdigest()
    traversal = _write_zip(
        tmp_path / "traversal.zip",
        {"../evil.txt": payload},
        {"files": [{"path": "../evil.txt", "size": len(payload), "sha256": digest, "mode": 0o600}]},
    )
    verdict = verify_backup(traversal)
    assert verdict.ok is False
    assert any("不安全成员名" in problem for problem in verdict.problems)
    with pytest.raises(BackupVerificationError):
        restore_backup(traversal, tmp_path / "t1")
    assert not (tmp_path / "t1").exists()
    assert not (tmp_path.parent / "evil.txt").exists()

    absolute = _write_zip(
        tmp_path / "absolute.zip",
        {"C:/evil.txt": payload},
        {"files": [{"path": "C:/evil.txt", "size": len(payload), "sha256": digest}]},
    )
    assert verify_backup(absolute).ok is False

    duplicate = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "files": [
                        {
                            "path": "a.txt",
                            "size": len(payload),
                            "sha256": digest,
                            "mode": 0o600,
                        }
                    ]
                }
            ),
        )
        archive.writestr("a.txt", payload)
        archive.writestr("a.txt", payload)
    duplicate_verdict = verify_backup(duplicate)
    assert duplicate_verdict.ok is False
    assert any("重复成员名" in problem for problem in duplicate_verdict.problems)

    missing = verify_backup(tmp_path / "missing.zip")
    assert missing.ok is False
    assert "备份文件不存在" in missing.problems[0]
