"""HPACK-13: offline damaged-session rescue, inspect-only safety and lost-and-found.

Every case runs against real seeded ``state.db`` files; damage is applied to a COPY of the seed and
the source's main file plus sidecars are hashed before/after each call.
"""

from __future__ import annotations  # noqa: I001 - atlas must precede sqlite3

# Importing atlas first installs its verified vendored SQLite DLL; a bare ``import sqlite3`` before it
# would pin the interpreter's older engine for the whole pytest process.
import atlas  # noqa: F401  (side effect: SQLite runtime selection)

import contextlib
import hashlib
import json
import os
import sqlite3
import shutil
import time
from pathlib import Path

import pytest

from atlas.engine.state import session_recovery as recovery
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit

SESSIONS = 3
MESSAGES_PER_SESSION = 24
TOTAL_MESSAGES = SESSIONS * MESSAGES_PER_SESSION * 2


# ── Fixtures / helpers ──────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "hermes").mkdir(parents=True, exist_ok=True)
    (home / "atlas").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes"))
    monkeypatch.setenv("ATLAS_DATA_DIR", str(home / "atlas"))
    monkeypatch.delenv("ATLAS_HOME", raising=False)
    yield home


def _seed_state_db(db_path: Path, *, sessions: int = SESSIONS,
                   messages: int = MESSAGES_PER_SESSION) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=db_path) as db:
        for index in range(sessions):
            session_id = f"sess-{index}"
            db.create_session(session_id, "api_server")
            db.set_session_title(session_id, f"Session {index}")
            for turn in range(messages):
                db.append_message(session_id, "user", f"user {index}-{turn} 你好世界")
                db.append_message(session_id, "assistant", f"assistant {index}-{turn} 中文内容")
    _checkpoint_and_clean(db_path)
    return db_path


def _checkpoint_and_clean(db_path: Path) -> None:
    """Fold a just-closed store's WAL into the main file and drop empty sidecar leftovers."""
    with contextlib.suppress(sqlite3.Error, OSError):
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    _remove_sidecars(db_path)


def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        member = db_path.with_name(db_path.name + suffix)
        with contextlib.suppress(OSError):
            if member.exists():
                member.unlink()


def _bundle_hashes(db_path: Path) -> dict[str, str]:
    """sha256 of the main file and every present sidecar (raw reads, no SQLite connection)."""
    hashes: dict[str, str] = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        member = db_path.with_name(db_path.name + suffix) if suffix else db_path
        if member.is_file():
            hashes[suffix or "main"] = hashlib.sha256(member.read_bytes()).hexdigest()
    return hashes


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _scalar(db_path: Path, sql: str, params: tuple = ()):
    rows = _query(db_path, sql, params)
    return rows[0][0] if rows else None


def _messages_select(db_path: Path) -> str:
    columns = [row[1] for row in _query(db_path, "PRAGMA table_info(messages)")]
    return "SELECT " + ", ".join(f'"{column}"' for column in columns) + " FROM messages"


def _scan_messages(db_path: Path, select_sql: str) -> tuple[int, str | None]:
    """Read every message row; return ``(rows fetched before any failure, error text)``."""
    fetched, error = 0, None
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        cursor = conn.execute(select_sql)
        while True:
            batch = cursor.fetchmany(50)
            if not batch:
                break
            fetched += len(batch)
    except sqlite3.DatabaseError as exc:
        error = str(exc)
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.close()
        _remove_sidecars(db_path)
    return fetched, error


def _copy_bundle(source: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    for suffix in ("-wal", "-shm", "-journal"):
        member = source.with_name(source.name + suffix)
        if member.is_file():
            shutil.copy2(member, target.with_name(target.name + suffix))
    return target


def _zero_header(source: Path, target: Path) -> Path:
    _copy_bundle(source, target)
    with open(target, "r+b") as handle:
        handle.write(b"\x00" * 100)
    return target


def _missing_table(source: Path, target: Path) -> Path:
    """Damage class (c): one canonical table and one derived index are gone."""
    _copy_bundle(source, target)
    conn = sqlite3.connect(str(target), timeout=5.0)
    try:
        conn.execute("DROP INDEX IF EXISTS idx_sessions_source")
        conn.execute("DROP TABLE IF EXISTS session_model_usage")
        conn.commit()
    finally:
        conn.close()
    _checkpoint_and_clean(target)
    return target


def _corrupt_messages_leaf_page(source: Path, target: Path) -> dict:
    """Damage class (a): zero one non-root b-tree page of ``messages`` so a partial scan dies."""
    _copy_bundle(source, target)
    page_size = int(_scalar(source, "PRAGMA page_size"))
    page_count = int(_scalar(source, "PRAGMA page_count"))
    rootpage = int(_scalar(source, "SELECT rootpage FROM sqlite_master WHERE name = 'messages'"))
    total = int(_scalar(source, "SELECT COUNT(*) FROM messages"))
    expected_sessions = int(_scalar(source, "SELECT COUNT(*) FROM sessions"))
    select_sql = _messages_select(source)
    for page in range(2, page_count + 1):
        if page == rootpage:
            continue
        with open(target, "r+b") as handle:
            handle.seek((page - 1) * page_size)
            handle.write(b"\x00" * page_size)
        fetched, error = _scan_messages(target, select_sql)
        if error and 0 < fetched < total and int(_scalar(target, "SELECT COUNT(*) FROM sessions")) == expected_sessions:
            _remove_sidecars(target)
            return {"page": page, "total": total, "readable": fetched, "error": error}
        _copy_bundle(source, target)
    raise AssertionError("could not find a messages leaf page whose damage leaves a partial scan")


def _orphan_and_authority(source: Path, target: Path) -> Path:
    """Damage class (d): orphan messages plus durable authority tables that must never be replayed."""
    _copy_bundle(source, target)
    now = time.time()
    conn = sqlite3.connect(str(target), timeout=5.0)
    try:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("ghost-session", "user", "orphan but mappable 你好", now))
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("ghost-session", "mystery-role", "unmappable role payload", now))
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            ("sess-0", "", "blank role payload", now))
        # The wired seed already creates the real ledger; this fixture replaces them with simplified
        # authority shells so the recovery inventory has rows it must exclude without replaying.
        for table in ("worker_receipts", "worker_executions", "session_admissions"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("CREATE TABLE session_admissions (target_session_id TEXT, status TEXT)")
        conn.executemany("INSERT INTO session_admissions VALUES (?, ?)",
                         [("sess-0", "accepted"), ("sess-1", "started")])
        conn.execute("CREATE TABLE worker_executions (execution_id TEXT, session_id TEXT, state TEXT)")
        conn.execute("INSERT INTO worker_executions VALUES ('exec-1', 'sess-0', 'running')")
        conn.execute("CREATE TABLE worker_receipts (receipt_id TEXT, session_id TEXT)")
        conn.execute("INSERT INTO worker_receipts VALUES ('rcpt-1', 'sess-0')")
        conn.commit()
    finally:
        conn.close()
    _checkpoint_and_clean(target)
    return target


def _reopen_counts(db_path: Path) -> tuple[int, int]:
    with SessionDB(db_path=db_path) as db:
        sessions = db._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        messages = db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    return int(sessions), int(messages)


def _source_table_names(db_path: Path) -> set[str]:
    return {row[0] for row in _query(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


# ── Inspect-only ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("damage", ["healthy", "corrupt_leaf", "zeroed_header", "missing_table", "orphans"])
def test_inspect_only_never_writes_and_reports_readability(tmp_path, damage):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = tmp_path / "damaged" / "state.db"
    if damage == "healthy":
        _copy_bundle(seed, source)
    elif damage == "corrupt_leaf":
        info = _corrupt_messages_leaf_page(seed, source)
        assert info["readable"] > 0
    elif damage == "zeroed_header":
        _zero_header(seed, source)
    elif damage == "missing_table":
        _missing_table(seed, source)
    else:
        _orphan_and_authority(seed, source)

    before = _bundle_hashes(source)
    directory_before = sorted(path.name for path in source.parent.iterdir())
    report = recovery.inspect_damaged_state_db(source)
    after = _bundle_hashes(source)

    assert report["operation"] == "inspect"
    assert report["wrote"] is False
    assert report["source_unchanged"] is True
    assert before == after, "inspect-only changed the source bundle"
    assert set(report["source_hashes"]) == set(before)
    for member, digest in before.items():
        assert report["source_hashes_after"][member]["sha256"] == digest
        assert report["source_hashes"][member]["sha256"] == digest
    assert sorted(path.name for path in source.parent.iterdir()) == directory_before, "inspect left a file behind"
    assert source.is_file()
    assert "quiet" in report["source_holders"] and "concrete" in report["source_holders"]
    assert json.loads(json.dumps(report))  # JSON-serializable

    if damage in ("healthy", "corrupt_leaf", "missing_table"):
        assert report["sqlite_can_open"] is True
        assert report["header"]["valid"] is True
        assert report["tables"]["sessions"]["rows"] == SESSIONS
        assert report["tables"]["sessions"]["readable"] is True
    if damage == "corrupt_leaf":
        assert report["tables"]["messages"]["readable"] is True  # a bounded probe still reads rows
        breakage = (
            report["integrity_check"] not in (None, ["ok"])
            or report["quick_check"] not in (None, ["ok"])
            or any("integrity_check" in error or "quick_check" in error for error in report["errors"])
        )
        assert breakage, report["errors"]
        assert report["recoverable"] is True
    if damage == "zeroed_header":
        assert report["header"]["valid"] is False
        assert report["header"]["zeroed"] is True
        assert report["sqlite_can_open"] is False
        assert report["recoverable"] is False
        assert report["errors"]
        # SQLite still refuses the file: inspection neither repaired nor quarantined it.
        with pytest.raises(sqlite3.DatabaseError):
            conn = sqlite3.connect(str(source))
            try:
                conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            finally:
                conn.close()
    if damage == "missing_table":
        assert report["tables"]["session_model_usage"]["present"] is False
        assert {"session_model_usage"} & set(report["salvageable_tables"]) == set()
        assert report["recoverable"] is True
    if damage == "orphans":
        assert report["excluded_tables"]["session_admissions"]["rows"] == 2
        assert report["excluded_tables"]["worker_executions"]["rows"] == 1
        assert report["excluded_tables"]["compression_locks"]["present"] is True


def test_inspect_reports_every_table_category(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _orphan_and_authority(seed, tmp_path / "damaged" / "state.db")
    report = recovery.inspect_damaged_state_db(source)
    tables = report["tables"]
    assert tables["sessions"]["category"] == "canonical"
    assert tables["messages"]["category"] == "canonical"
    assert tables["gateway_routing"]["category"] == "auxiliary"
    assert tables["state_meta"]["category"] == "state_meta"
    assert tables["session_admissions"]["category"] == "runtime_excluded"
    assert tables["messages_fts"]["category"] == "derived_excluded"
    assert set(report["salvageable_tables"]) >= {"sessions", "messages", "state_meta"}
    assert set(report["excluded_tables"]) >= {"session_admissions", "worker_receipts", "messages_fts"}


# ── Recovery ────────────────────────────────────────────────────────────────────────────────────

def test_recover_corrupt_leaf_salvages_readable_rows(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = tmp_path / "damaged" / "state.db"
    damaged = _corrupt_messages_leaf_page(seed, source)
    hashes_before = _bundle_hashes(source)
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()

    report = recovery.recover_damaged_state_db(source, output)

    assert report["wrote"] is True and report["installed"] is False
    assert report["verified"] is True, report["verification"]["errors"]
    assert report["source_unchanged"] is True
    assert _bundle_hashes(source) == hashes_before
    assert report["copy"]["sessions"]["status"] == "complete"
    assert report["copy"]["sessions"]["copied_rows"] == SESSIONS
    messages_copy = report["copy"]["messages"]
    assert messages_copy["copied_rows"] > 0
    assert messages_copy["copied_rows"] < damaged["total"]
    assert messages_copy["status"] in ("partial", "failed")
    assert messages_copy.get("mode") == "rowid_range_salvage"
    assert report["partial"] is True
    assert report["verification"]["integrity_check"] == ["ok"]
    assert report["output_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()

    sessions, messages = _reopen_counts(output)
    assert sessions == SESSIONS
    assert messages == messages_copy["copied_rows"]
    with SessionDB(db_path=output) as db:
        assert db.search_messages("assistant", limit=5)
        assert db.search_messages("中文内容", limit=5)


def test_recover_orphans_into_placeholders_and_lost_and_found(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _orphan_and_authority(seed, tmp_path / "damaged" / "state.db")
    source_messages = int(_scalar(source, "SELECT COUNT(*) FROM messages"))
    authority_tables = {"session_admissions", "worker_executions", "worker_receipts"}
    assert authority_tables <= _source_table_names(source)
    hashes_before = _bundle_hashes(source)
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()

    report = recovery.recover_damaged_state_db(source, output)

    assert report["verified"] is True, report["verification"]["errors"]
    assert report["source_unchanged"] is True
    assert _bundle_hashes(source) == hashes_before
    lost = report["lost_and_found"]
    assert lost["enabled"] is True and lost["rows"] == 2
    reconstructed = report["copy"]["messages"]["reconstructed_sessions"]
    assert reconstructed == ["ghost-session"]
    assert report["copy"]["messages"]["copied_rows"] == source_messages - 2

    output_tables = _source_table_names(output)
    # The destination is a canonical wired store: the ledger shells exist so a later SessionDB open
    # is consistent, but they must stay EMPTY — accepted work is never replayed by recovery.
    assert authority_tables <= output_tables
    with sqlite3.connect(str(output), timeout=5.0) as authority_conn:
        assert {
            table: authority_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in authority_tables
        } == {table: 0 for table in authority_tables}
    assert report["excluded_tables"]["session_admissions"]["rows"] == 2
    assert report["runtime_state"]["excluded_tables"]["session_admissions"]["copied"] is False
    assert report["verification"]["excluded_runtime_tables"]["session_admissions"]["rows"] == 0

    conn = sqlite3.connect(str(output), timeout=5.0)
    try:
        rows = conn.execute(
            f"SELECT source_table, source_session_id, payload_json, reason FROM {recovery.LOST_AND_FOUND_TABLE}"
            " ORDER BY id").fetchall()
        assert len(rows) == 2
        assert {row[0] for row in rows} == {"messages"}
        reasons = " ".join(str(row[3]) for row in rows)
        assert reasons.count("not a mappable role") == 2
        payload = json.loads(rows[0][2])
        assert "content" in payload and "role" in payload  # column-preserving payload
        count = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'ghost-session'").fetchone()[0]
        assert count == 1
    finally:
        conn.close()

    sessions, messages = _reopen_counts(output)
    assert sessions == SESSIONS + 1  # the placeholder session for the mappable orphan
    assert messages == source_messages - 2


def test_recover_missing_table_and_index_regenerates_destination(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _missing_table(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()

    report = recovery.recover_damaged_state_db(source, output)

    assert report["verified"] is True, report["verification"]["errors"]
    assert report["copy"]["session_model_usage"]["status"] == "missing"
    assert "idx_messages_session_active" in report["derived"]["regenerated_indexes"]
    with SessionDB(db_path=output) as db:
        indexes = {row[0] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    assert "idx_sessions_source" in indexes
    sessions, messages = _reopen_counts(output)
    assert (sessions, messages) == (SESSIONS, TOTAL_MESSAGES)


def test_recovery_refusals_are_typed(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _copy_bundle(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()

    with pytest.raises(recovery.SessionRecoverySafetyError):
        recovery.recover_damaged_state_db(source, source)

    canonical = output.parent / "state.db"
    with pytest.raises(recovery.SessionRecoverySafetyError):
        recovery.recover_damaged_state_db(source, canonical)

    output.write_bytes(b"existing bytes")
    with pytest.raises(recovery.SessionRecoverySafetyError):
        recovery.recover_damaged_state_db(source, output)
    assert output.read_bytes() == b"existing bytes"

    link = output.parent / "linked.db"
    try:
        os.symlink(output, link)
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(recovery.SessionRecoverySafetyError):
            recovery.recover_damaged_state_db(source, link)

    live_output = output.parent / "live.db"
    with SessionDB(db_path=source):
        with pytest.raises(recovery.SessionRecoverySafetyError):
            recovery.recover_damaged_state_db(source, live_output)
    assert not live_output.exists()

    produced = output.parent / "produced.db"
    recovery.recover_damaged_state_db(source, produced)
    with pytest.raises(recovery.SessionRecoverySafetyError):
        recovery.recover_damaged_state_db(source, produced)


def test_recovery_disk_headroom_refusal_is_deterministic(tmp_path, monkeypatch):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _copy_bundle(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()
    monkeypatch.setattr(recovery, "_free_disk_bytes", lambda _path: 0)
    with pytest.raises(recovery.SessionRecoverySafetyError):
        recovery.recover_damaged_state_db(source, output)
    assert not output.exists()
    assert list(output.parent.iterdir()) == []


def test_recovery_of_unreadable_source_is_a_typed_source_error(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _zero_header(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()
    with pytest.raises(recovery.SessionRecoverySourceError):
        recovery.recover_damaged_state_db(source, output)
    assert not output.exists()
    assert source.read_bytes()[:100] == b"\x00" * 100  # still the untouched damaged file


def test_recovered_database_survives_reopen_with_cjk_and_normal_search(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _copy_bundle(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()
    report = recovery.recover_damaged_state_db(source, output)
    assert report["fts_rebuild"]["enabled"] is True
    assert report["fts_rebuild"]["index_probe"] == "ok"
    first = _reopen_counts(output)
    second = _reopen_counts(output)
    assert first == second == (SESSIONS, TOTAL_MESSAGES)
    with SessionDB(db_path=output) as db:
        assert len(db.search_messages("assistant", limit=10)) > 0
        assert len(db.search_messages("中文内容", limit=10)) > 0
        assert db.get_meta("fts_storage_version") is not None
    assert report["output_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()


def test_recovery_does_not_write_lost_and_found_when_disabled(tmp_path):
    seed = _seed_state_db(tmp_path / "seed" / "state.db")
    source = _orphan_and_authority(seed, tmp_path / "damaged" / "state.db")
    output = tmp_path / "out" / "recovered.db"
    output.parent.mkdir()
    report = recovery.recover_damaged_state_db(source, output, include_lost_and_found=False)
    assert report["lost_and_found"]["enabled"] is False
    assert report["lost_and_found"]["rows"] == 0
    assert recovery.LOST_AND_FOUND_TABLE not in _source_table_names(output)
