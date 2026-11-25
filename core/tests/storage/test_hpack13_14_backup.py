"""HPACK-14: atomic backup/verify/restore, rotation and typed refusals on real SQLite files."""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import contextlib
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from atlas.engine.state import atlas_state_backup as admin
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "hermes").mkdir(parents=True, exist_ok=True)
    (home / "atlas").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes"))
    monkeypatch.setenv("ATLAS_DATA_DIR", str(home / "atlas"))
    monkeypatch.delenv("ATLAS_HOME", raising=False)
    yield home


def _seed_state_db(db_path: Path, *, sessions: int = 2, messages: int = 3) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=db_path) as db:
        for index in range(sessions):
            session_id = f"sess-{index}"
            db.create_session(session_id, "api_server")
            db.set_session_title(session_id, f"Session {index}")
            for turn in range(messages):
                db.append_message(session_id, "user", f"user {index}-{turn} 你好")
                db.append_message(session_id, "assistant", f"assistant {index}-{turn} 中文")
    return db_path


def _counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return {
            "sessions": conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            "messages": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        }
    finally:
        conn.close()


def _reopen_counts(db_path: Path) -> dict[str, int]:
    with SessionDB(db_path=db_path) as db:
        return {
            "sessions": db._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            "messages": db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        }


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _leftovers(directory: Path) -> list[str]:
    return sorted(
        path.name for path in directory.iterdir()
        if ".tmp" in path.name or "restore-staging" in path.name
    )


# ── Backup ──────────────────────────────────────────────────────────────────────────────────────

def test_backup_manifest_verify_and_existing_destination_refusal(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "backups" / "state.db.bak"
    destination.parent.mkdir()

    manifest = admin.backup_state_db(source, destination)

    assert manifest["operation"] == "backup"
    assert manifest["destination"] == str(destination.resolve())
    assert manifest["sha256"] == _sha(destination)
    assert manifest["size_bytes"] == destination.stat().st_size
    assert manifest["integrity_check"] == ["ok"]
    assert manifest["verified"] is True
    assert manifest["journal_mode"] == "delete"  # one self-contained artifact
    assert manifest["sidecars_published"] == []
    assert manifest["table_counts"]["sessions"] == 2
    assert manifest["table_counts"]["messages"] == 12
    assert manifest["source_identity"]["size_bytes"] > 0
    assert _leftovers(destination.parent) == []
    assert json.loads(json.dumps(manifest))

    verdict = admin.verify_state_backup(destination)
    assert verdict["valid"] is True
    assert verdict["errors"] == []
    assert verdict["sha256"] == manifest["sha256"]
    assert verdict["counts"]["messages"] == 12
    assert verdict["required_tables_present"] is True
    assert verdict["mutated"] is False
    assert not [name for name in os.listdir(destination.parent) if name.endswith(("-wal", "-shm"))]

    with pytest.raises(admin.StateBackupSafetyError):
        admin.backup_state_db(source, destination)


def test_backup_rotation_retains_and_prunes(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "state.db.bak"

    first = admin.backup_state_db(source, destination)
    first_bytes = destination.read_bytes()
    rotated = admin.backup_state_db(source, destination, rotate_keep=1)
    assert rotated["rotated_previous"] is not None
    retained = Path(rotated["rotated_previous"])
    assert retained.is_file()
    assert retained.read_bytes() == first_bytes
    assert first["sha256"] == hashlib.sha256(first_bytes).hexdigest()

    # A second rotation keeps exactly one rotation beside the live destination.
    again = admin.backup_state_db(source, destination, rotate_keep=1)
    rotations = sorted(path.name for path in tmp_path.glob("state.db.bak.*.bak"))
    assert len(rotations) == 1
    assert again["rotated_previous"] is not None


def test_backup_from_a_live_source_is_consistent(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "live.bak"
    with SessionDB(db_path=source) as db:
        db.append_message("sess-0", "user", "written while the store is open")
        manifest = admin.backup_state_db(source, destination)
        live_counts = {"messages": db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]}
    assert manifest["table_counts"]["messages"] == live_counts["messages"]
    assert admin.verify_state_backup(destination)["valid"] is True
    assert manifest["source_identity"]["sidecars"] is not None


def test_verify_never_mutates_and_rejects_corrupt_artifacts(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    good = tmp_path / "good.bak"
    admin.backup_state_db(source, good)
    before = (good.stat().st_size, _sha(good))
    admin.verify_state_backup(good)
    admin.verify_state_backup(good)
    assert (good.stat().st_size, _sha(good)) == before

    zeroed = tmp_path / "zeroed.bak"
    zeroed.write_bytes(b"\x00" * 4096)
    verdict = admin.verify_state_backup(zeroed)
    assert verdict["valid"] is False
    assert verdict["errors"]

    truncated = tmp_path / "truncated.bak"
    truncated.write_bytes(good.read_bytes()[:60])
    assert admin.verify_state_backup(truncated)["valid"] is False


# ── Restore ───────────────────────────────────────────────────────────────────────────────────

def test_restore_roundtrip_keeps_pre_restore_snapshot_and_publishes_atomically(tmp_path):
    source = _seed_state_db(tmp_path / "state.db", sessions=2, messages=4)
    destination = tmp_path / "backups" / "state.db.bak"
    destination.parent.mkdir()
    manifest = admin.backup_state_db(source, destination)
    backup_counts = _counts(destination)

    # Mutate the live store (extra session, deleted session) and leave stale sidecars behind.
    with SessionDB(db_path=source) as db:
        db.create_session("sess-extra", "cron")
        db.append_message("sess-extra", "user", "after the backup")
    mutated_counts = _counts(source)
    assert mutated_counts["sessions"] == backup_counts["sessions"] + 1
    # A DELETE-mode target keeps the planted sidecars alive (opening a WAL target recreates them).
    conn = sqlite3.connect(str(source), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(OSError):
            source.with_name(source.name + suffix).unlink()
    stale_wal = source.with_name(source.name + "-wal")
    stale_shm = source.with_name(source.name + "-shm")
    stale_wal.write_bytes(b"")
    stale_shm.write_bytes(b"")

    report = admin.restore_state_db(destination, source)

    assert report["restored"] is True and report["verified"] is True
    assert report["backup_sha256"] == manifest["sha256"]
    assert report["target_sha256"] == manifest["sha256"]
    assert report["pre_restore_snapshot"] is not None
    snapshot = Path(report["pre_restore_snapshot"]["path"])
    assert snapshot.is_file()
    assert _counts(snapshot)["sessions"] == mutated_counts["sessions"]
    assert set(report["retired_sidecars"]) == {f"retired:{stale_wal.name}", f"retired:{stale_shm.name}"}
    assert not stale_wal.exists() and not stale_shm.exists()
    assert snapshot.with_name(snapshot.name + "-wal").is_file()
    assert _leftovers(tmp_path) == []

    assert _reopen_counts(source) == backup_counts
    with SessionDB(db_path=source) as db:
        assert db.get_session("sess-extra") is None
        assert len(db.search_messages("中文", limit=5)) > 0


def test_restore_into_a_new_target_keeps_no_snapshot(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "backups" / "state.db.bak"
    destination.parent.mkdir()
    admin.backup_state_db(source, destination)
    fresh_target = tmp_path / "restored" / "state.db"
    fresh_target.parent.mkdir()
    report = admin.restore_state_db(destination, fresh_target)
    assert report["restored"] is True
    assert report["pre_restore_snapshot"] is None
    assert _reopen_counts(fresh_target) == _counts(destination)


def test_restore_refusals_are_typed_and_leave_the_target_untouched(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "state.db.bak"
    admin.backup_state_db(source, destination)

    with pytest.raises(admin.StateRestoreRefusedError) as same:
        admin.restore_state_db(destination, destination)
    assert same.value.reason == "same_path"

    zeroed = tmp_path / "zeroed.bak"
    zeroed.write_bytes(b"\x00" * 4096)
    target_hash = _sha(source)
    with pytest.raises(admin.StateRestoreRefusedError) as invalid:
        admin.restore_state_db(zeroed, source)
    assert invalid.value.reason == "invalid_backup"
    assert _sha(source) == target_hash

    with SessionDB(db_path=source):
        live_hash = _sha(source)
        with pytest.raises(admin.StateRestoreRefusedError) as live:
            admin.restore_state_db(destination, source)
        assert _sha(source) == live_hash
    assert live.value.reason == "live_db"
    assert _leftovers(tmp_path) == []


@pytest.mark.skipif(sys.platform != "win32", reason="an unlinked-but-open file can only be replaced on Windows")
def test_restore_refuses_an_untracked_handle_on_windows(tmp_path):
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "state.db.bak"
    admin.backup_state_db(source, destination)
    target_hash = _sha(source)
    raw = sqlite3.connect(str(source))
    try:
        with pytest.raises(admin.StateRestoreRefusedError) as refusal:
            admin.restore_state_db(destination, source)
        assert refusal.value.reason == "live_db"
        assert _sha(source) == target_hash
    finally:
        raw.close()


def test_restore_failure_to_publish_restores_sidecars(tmp_path, monkeypatch):
    """A publish that the filesystem denies must leave the old target and its sidecars intact."""
    source = _seed_state_db(tmp_path / "state.db")
    destination = tmp_path / "state.db.bak"
    admin.backup_state_db(source, destination)
    conn = sqlite3.connect(str(source), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(OSError):
            source.with_name(source.name + suffix).unlink()
    stale_wal = source.with_name(source.name + "-wal")
    stale_wal.write_bytes(b"")
    target_hash = _sha(source)

    def _deny(_src, _dst):
        raise PermissionError("simulated share violation")

    monkeypatch.setattr(admin.os, "replace", _deny)
    with pytest.raises(admin.StateRestoreRefusedError) as refusal:
        admin.restore_state_db(destination, source)
    assert refusal.value.reason == "live_db"
    assert stale_wal.is_file() and stale_wal.read_bytes() == b""
    assert _sha(source) == target_hash
    monkeypatch.undo()
    assert _reopen_counts(source)["sessions"] == 2
