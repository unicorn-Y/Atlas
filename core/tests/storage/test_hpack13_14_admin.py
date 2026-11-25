"""HPACK-14: VACUUM blockers/optimize, journal-mode governance and the explicit retention verb."""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest

from atlas.engine.state import atlas_state_backup as admin
from atlas.engine.state import atlas_state_maintenance as maintenance
from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_wal import is_sqlite_wal_reset_vulnerable, resolve_journal_mode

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


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _raw_counts(db_path: Path) -> tuple[int, int]:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return (int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]),
                int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]))
    finally:
        conn.close()


def _reopen_counts(db_path: Path) -> tuple[int, int]:
    with SessionDB(db_path=db_path) as db:
        return (int(db._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]),
                int(db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]))


def _seed_bulky_state_db(db_path: Path, *, messages: int = 240) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=db_path) as db:
        db.create_session("sess-0", "api_server")
        for index in range(messages):
            db.append_message("sess-0", "user", f"row {index} " + ("padding " * 24))
    return db_path


def _shape(db_path: Path, statements: list[tuple[str, tuple]]) -> None:
    """Fixture shaping through one raw connection (written after the store is closed)."""
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        for sql, params in statements:
            conn.execute(sql, params)
    finally:
        conn.close()


# ── VACUUM blockers / optimize ───────────────────────────────────────────────────────────────

def test_vacuum_blockers_and_optimize_refuse_with_a_live_holder_then_succeed(tmp_path):
    source = _seed_bulky_state_db(tmp_path / "state.db")
    with SessionDB(db_path=source) as db:
        db._conn.execute("DELETE FROM messages WHERE id > 20")
        db._conn.commit()
        report = admin.vacuum_blockers(source)
        kinds = [blocker["kind"] for blocker in report["blockers"]]
        assert "in_process_connection" in kinds, report["blockers"]
        assert report["can_vacuum"] is False
        assert report["journal_mode"] is not None
        assert report["disk"]["headroom_ok"] is True
        assert report["recommendations"]

        refused = admin.optimize_state_db(source, vacuum=True)
        assert refused["ok"] is False and refused["refused"] is True
        assert refused["vacuumed"] is False
        assert "in_process_connection" in [blocker["kind"] for blocker in refused["blockers"]]
        counts_before = int(db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    quiet = admin.vacuum_blockers(source)
    assert quiet["can_vacuum"] is True, quiet["blockers"]
    assert quiet["blockers"] == []
    probe = admin.vacuum_blockers(source, probe_checkpoint=True)
    if probe["journal_mode"] == "wal":
        assert probe["long_running_read_snapshot"] is False
        assert probe["checkpoint_probe"] is not None
    else:
        assert probe["long_running_read_snapshot"] is None

    result = admin.optimize_state_db(source, vacuum=True)
    assert result["refused"] is False
    assert result["vacuumed"] is True
    assert result["integrity_ok"] is True, result["integrity_check"]
    assert result["integrity_check"] == ["ok"]
    assert json.loads(json.dumps(result))

    sessions, messages = _reopen_counts(source)
    assert sessions == 1 and messages == counts_before
    with SessionDB(db_path=source) as db:
        assert db._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.search_messages("padding", limit=3)


def test_optimize_refuses_on_disk_headroom_without_touching_the_file(tmp_path, monkeypatch):
    source = _seed_bulky_state_db(tmp_path / "state.db", messages=40)
    before = _sha(source)
    monkeypatch.setattr(admin, "_free_disk_bytes", lambda _path: 0)
    report = admin.vacuum_blockers(source)
    assert report["can_vacuum"] is False
    assert [blocker["kind"] for blocker in report["blockers"]] == ["disk_headroom"]
    result = admin.optimize_state_db(source, vacuum=True)
    assert result["ok"] is False and result["refused"] is True and result["vacuumed"] is False
    assert [blocker["kind"] for blocker in result["blockers"]] == ["disk_headroom"]
    assert _sha(source) == before


# ── Journal-mode governance ─────────────────────────────────────────────────────────────────

def test_journal_mode_governance_matches_the_on_disk_mode(tmp_path):
    source = _seed_bulky_state_db(tmp_path / "state.db", messages=2)
    governance = admin.journal_mode_governance(source)
    raw_header_mode = admin._header_journal_mode(source)
    assert governance["exists"] is True
    assert governance["desired_mode"] == resolve_journal_mode()
    assert governance["header_mode"] == raw_header_mode
    assert governance["on_disk_mode"] == raw_header_mode
    assert governance["matches_policy"] is (raw_header_mode == governance["desired_mode"])
    assert governance["live"] is False
    assert governance["wal_reset_vulnerable"] is bool(is_sqlite_wal_reset_vulnerable())
    assert governance["allowed_modes"] == ["wal", "delete"]
    assert json.loads(json.dumps(governance))


def test_set_journal_mode_refuses_live_and_unsupported_modes(tmp_path):
    source = _seed_bulky_state_db(tmp_path / "state.db", messages=2)
    with SessionDB(db_path=source):
        with pytest.raises(admin.StateAdminRefusedError) as live:
            admin.set_journal_mode(source, "delete")
        assert live.value.reason == "live_db"
    with pytest.raises(admin.StateAdminRefusedError) as unsupported:
        admin.set_journal_mode(source, "truncate")
    assert unsupported.value.reason == "unsupported_mode"


def test_set_journal_mode_converts_offline_and_restores_wal_invariants(tmp_path, monkeypatch):
    source = _seed_bulky_state_db(tmp_path / "state.db", messages=2)
    governance = admin.journal_mode_governance(source)
    if governance["on_disk_mode"] == "wal":
        admin.set_journal_mode(source, "delete")
    monkeypatch.setattr("atlas.engine.state.atlas_state_wal.is_sqlite_wal_reset_vulnerable",
                        lambda *args, **kwargs: False)

    converted = admin.set_journal_mode(source, "wal")
    assert converted["changed"] is True
    assert converted["after"] == "wal"
    assert converted["wal_companions_applied"] is True
    assert admin._header_journal_mode(source) == "wal"
    assert admin.journal_mode_governance(source)["on_disk_mode"] == "wal"

    downgraded = admin.set_journal_mode(source, "delete")
    assert downgraded["changed"] is True and downgraded["after"] == "delete"
    assert admin._header_journal_mode(source) == "delete"
    again = admin.set_journal_mode(source, "delete")
    assert again["changed"] is False and again["before"] == again["after"] == "delete"
    assert _reopen_counts(source)[0] == 1


def test_set_journal_mode_wal_refused_on_a_vulnerable_runtime(tmp_path, monkeypatch):
    source = _seed_bulky_state_db(tmp_path / "state.db", messages=2)
    admin.set_journal_mode(source, "delete")
    monkeypatch.setattr("atlas.engine.state.atlas_state_wal.is_sqlite_wal_reset_vulnerable",
                        lambda *args, **kwargs: True)
    with pytest.raises(admin.StateAdminRefusedError) as refusal:
        admin.set_journal_mode(source, "wal")
    assert refusal.value.reason == "wal_reset_bug"
    assert admin._header_journal_mode(source) == "delete"


# ── Retention ───────────────────────────────────────────────────────────────────────────────

_OLD = 200 * 86400


def _seed_retention_fixture(db_path: Path) -> Path:
    now = time.time()
    old = now - _OLD
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=db_path) as db:
        for session_id, source_name in (
            ("old", "cron"), ("recent", "api_server"), ("pinned", "api_server"),
            ("archived", "api_server"), ("anc", "api_server"), ("child", "api_server"),
        ):
            db.create_session(session_id, source_name)
            db.append_message(session_id, "user", f"hello {session_id}")
            db.append_message(session_id, "assistant", f"reply {session_id}")
        db.create_session("descendant", "api_server")
        db.append_message("descendant", "user", "unrelated")
        db.set_session_pinned("pinned", True)
        db.set_session_archived("archived", True)
    _shape(db_path, [
        ("UPDATE sessions SET ended_at = ?, end_reason = 'cron' WHERE id = 'old'", (old,)),
        ("UPDATE sessions SET last_activity_at = ? WHERE id = 'old'", (old,)),
        ("UPDATE messages SET timestamp = ? WHERE session_id = 'old'", (old,)),
        ("UPDATE sessions SET ended_at = ? WHERE id IN ('recent','pinned','archived','child')", (now,)),
        ("UPDATE sessions SET last_activity_at = ? WHERE id IN ('pinned','archived')", (old,)),
        ("UPDATE messages SET timestamp = ? WHERE session_id IN ('pinned','archived')", (old,)),
        ("UPDATE sessions SET ended_at = ?, end_reason = 'compression', last_activity_at = ? WHERE id = 'anc'",
         (old, old)),
        ("UPDATE messages SET timestamp = ? WHERE session_id = 'anc'", (old,)),
        ("UPDATE sessions SET parent_session_id = 'anc', started_at = ?, last_activity_at = ? WHERE id = 'child'",
         (now, now)),
    ])
    return db_path


def _session_ids(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return {str(row[0]) for row in conn.execute("SELECT id FROM sessions").fetchall()}
    finally:
        conn.close()


def test_retention_dry_run_then_whole_lineage_delete_then_idempotent(tmp_path):
    source = _seed_retention_fixture(tmp_path / "state.db")
    with SessionDB(db_path=source) as db:
        dry = db.retention_maintenance(older_than_days=90, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["candidate_count"] == 1
        assert [candidate["id"] for candidate in dry["candidates"]] == ["old"]
        assert dry["pinned_protected"] == 1
        assert dry["deleted"] == 0 and dry["deleted_ids"] == []
        assert json.loads(json.dumps(dry))
        assert _session_ids(source) == {"old", "recent", "pinned", "archived", "anc", "child", "descendant"}

        real = db.retention_maintenance(older_than_days=90)
        assert real["deleted"] == 1
        assert real["deleted_ids"] == ["old"]
        assert real["remaining_candidates"] == 0
        assert _session_ids(source) == {"recent", "pinned", "archived", "anc", "child", "descendant"}
        # The compression ancestor stays while its recent continuation is unmatched.
        assert "anc" in _session_ids(source)
        # Pinned and archived rows were protected by policy, not by the age window.
        assert db._conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'old'").fetchone()[0] == 0

        second = db.retention_maintenance(older_than_days=90)
        assert second["candidate_count"] == 0 and second["deleted"] == 0


def test_retention_archived_scope_and_pinned_protection(tmp_path):
    source = _seed_retention_fixture(tmp_path / "state.db")
    with SessionDB(db_path=source) as db:
        unarchived_only = db.retention_maintenance(older_than_days=90, archived=False)
        assert unarchived_only["archived_scope"] == "unarchived"
        assert unarchived_only["deleted_ids"] == ["old"]
        assert "archived" in _session_ids(source)

        archived_only = db.retention_maintenance(older_than_days=90, archived=True)
        assert archived_only["archived_scope"] == "archived_only"
        assert archived_only["deleted_ids"] == ["archived"]
        assert "archived" not in _session_ids(source)

        pinned = db.retention_maintenance(older_than_days=90, archived=None)
        assert pinned["archived_scope"] == "both"
        assert pinned["candidate_count"] == 0
        assert pinned["pinned_protected"] >= 1
        assert "pinned" in _session_ids(source)


def test_retention_vacuum_is_skipped_when_disk_headroom_is_short(tmp_path, monkeypatch):
    source = _seed_retention_fixture(tmp_path / "state.db")
    monkeypatch.setattr(maintenance, "_free_disk_bytes", lambda _path: 0)
    with SessionDB(db_path=source) as db:
        report = db.retention_maintenance(older_than_days=90, vacuum=True)
    assert report["deleted"] == 1
    assert report["vacuumed"] is False
    assert report["vacuum_skipped"] == "disk_headroom"


def test_retention_vacuum_is_skipped_below_the_freelist_threshold(tmp_path):
    source = _seed_retention_fixture(tmp_path / "state.db")
    with SessionDB(db_path=source) as db:
        report = db.retention_maintenance(older_than_days=90, vacuum=True)
    assert report["deleted"] == 1
    assert report["vacuumed"] is False
    assert report["vacuum_skipped"] == "freelist_below_threshold"
    assert report["freelist_ratio"] is not None


def test_retention_vacuum_runs_on_a_quiet_store(tmp_path, monkeypatch):
    source = _seed_retention_fixture(tmp_path / "state.db")
    # The tiny fixture frees only a few pages, so pin the reclaimable fraction above the gate.
    monkeypatch.setattr(SessionDB, "_freelist_ratio", lambda self: 0.5)
    with SessionDB(db_path=source) as db:
        report = db.retention_maintenance(older_than_days=90, vacuum=True)
    assert report["deleted"] == 1
    assert report["vacuum_skipped"] is None
    assert report["vacuumed"] is True
    assert report["fts_optimized"] is not None
    with SessionDB(db_path=source) as db:
        assert db._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
