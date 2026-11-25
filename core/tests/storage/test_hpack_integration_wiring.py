"""Controller integration: the Batch-5 modules are wired into the real state store.

These cases run against the concrete ``SessionDB`` (not a composed test subclass), so they
prove the integration commit itself: the ledger DDL runs on every writable open and on
``reconcile_state_schema``, the admission/worker verbs are reachable through the store, the
storage backend advertises them, and the planted-link guard runs before any quarantine
rename. Every database is a real temporary SQLite file.
"""

from __future__ import annotations

import atlas  # noqa: F401 - import before sqlite3: the store runtime pins the vendored SQLite/WAL build

import os
import sqlite3
from pathlib import Path

import pytest

from atlas.engine.state import atlas_state_registry as registry
from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_dbfile import PlantedStateDbLinkError
from atlas.engine.state.atlas_state_schema import reconcile_state_schema
from atlas.storage import AtlasSessionBackend, StoreScope, UnknownOutcomeBarrier

pytestmark = pytest.mark.unit

_LEDGER_TABLES = {"session_admissions", "worker_executions", "worker_receipts"}


def _tables(db_path: Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


@pytest.fixture()
def db(tmp_path):
    store = SessionDB(tmp_path / "state.db")
    try:
        yield store
    finally:
        store.close()


def test_writable_open_creates_the_ledger_in_the_one_state_db(db):
    with db._read_ctx() as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert _LEDGER_TABLES <= tables


def test_admission_and_worker_verbs_are_reachable_on_the_real_store(db):
    db.create_session("sess-1", "cli")
    row, created = db.admit(
        principal_id="principal",
        session_id="sess-1",
        request_id="request-1",
        payload={"text": "hello"},
        owner_epoch=1,
    )
    assert created is True and row["status"] == "queued"
    claimed = db.claim_admission(row["admission_id"], 1, 0)
    assert claimed["status"] == "started" and claimed["generation"] == 1
    settled = db.settle_admission(
        row["admission_id"], "completed", owner_epoch=1, generation=1)
    assert settled["status"] == "terminal" and settled["outcome"] == "completed"

    execution = db.register_worker_execution(
        execution_id="exec-1",
        session_id="sess-1",
        kind="compute",
        owner_epoch=1,
        generation=1,
        adoption_secret="secret",
    )
    assert execution["status"] == "registered"
    running = db.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=1)
    assert running["status"] == "running"
    db.record_worker_receipt(
        "exec-1", 1, "digest-1", {"ok": True}, session_id="sess-1", owner_epoch=1, generation=1)
    terminal = db.settle_worker_execution("exec-1", "completed", owner_epoch=1, generation=1)
    assert terminal["status"] == "terminal"
    assert [receipt["sequence"] for receipt in db.worker_receipts("exec-1")] == [1]


def test_restart_turns_an_unsettled_claim_into_an_unknown_barrier(tmp_path):
    path = tmp_path / "state.db"
    original = SessionDB(path)
    try:
        original.create_session("sess-1", "cli")
        row, _created = original.admit(
            principal_id="principal",
            session_id="sess-1",
            request_id="request-1",
            payload={"text": "hello"},
            owner_epoch=1,
        )
        original.claim_admission(row["admission_id"], 1, 0)
    finally:
        original.close()

    reopened = SessionDB(path)
    try:
        assert reopened.admission_status(row["admission_id"])["status"] == "started"
        assert reopened.mark_unknown_admissions(owner_epoch=2) == 1
        with pytest.raises(UnknownOutcomeBarrier):
            reopened.claim_admission(row["admission_id"], 2, 1)
        resolved = reopened.resolve_unknown_admission(
            row["admission_id"], "interrupted", epoch=2, generation=1)
        assert resolved["status"] == "terminal"
    finally:
        reopened.close()


def test_storage_backend_advertises_and_serves_the_wired_ledger(tmp_path):
    backend = AtlasSessionBackend()
    store = backend.open(StoreScope(home_dir=tmp_path, name="integration"))
    try:
        available = store.available_repositories()
        assert "admissions" in available and "worker_executions" in available
        store.sessions.create_session("sess-1", "cli")
        row, created = store.admissions.admit(
            principal_id="principal",
            session_id="sess-1",
            request_id="request-1",
            payload={"text": "hello"},
            owner_epoch=1,
        )
        assert created is True
        assert store.admissions.admission_status(row["admission_id"])["status"] == "queued"
        assert _LEDGER_TABLES <= _tables(Path(store.db_path))
    finally:
        backend.close()


def test_reconcile_state_schema_restores_the_ledger_tables(tmp_path):
    path = tmp_path / "state.db"
    store = SessionDB(path)
    try:
        store.create_session("sess-1", "cli")
    finally:
        store.close()
    with sqlite3.connect(str(path)) as conn:
        for table in ("worker_receipts", "worker_executions", "session_admissions"):
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    assert not (_LEDGER_TABLES & _tables(path))
    with sqlite3.connect(str(path)) as conn:
        reconcile_state_schema(conn)
    assert _LEDGER_TABLES <= _tables(path)


def test_a_hardlinked_state_db_is_refused_before_the_quarantine_rename(tmp_path):
    zeroed = tmp_path / "zeroed.db"
    zeroed.write_bytes(b"\x00" * 4096)
    linked = tmp_path / "planted-link.db"
    os.link(zeroed, linked)  # a second NAME for the same inode: no extra privilege needed
    try:
        with pytest.raises(PlantedStateDbLinkError):
            SessionDB(linked)
        assert zeroed.read_bytes() == b"\x00" * 4096
        assert not list(tmp_path.glob("*quarantine*"))
        assert not list(tmp_path.glob("*.quarantine*"))
    finally:
        linked.unlink(missing_ok=True)


def test_registry_refuses_a_hardlinked_store_before_canonicalisation(tmp_path):
    store = SessionDB(tmp_path / "state.db")
    try:
        store.create_session("sess-1", "cli")
    finally:
        store.close()
    linked = tmp_path / "registry-link.db"
    os.link(tmp_path / "state.db", linked)
    try:
        with pytest.raises(PlantedStateDbLinkError):
            registry.acquire(linked)
    finally:
        linked.unlink(missing_ok=True)
    reopened = registry.acquire(tmp_path / "state.db")
    try:
        assert reopened.get_session("sess-1") is not None
    finally:
        registry.release(reopened)


def test_a_symlinked_store_is_refused(tmp_path):
    real = tmp_path / "real.db"
    store = SessionDB(real)
    try:
        store.create_session("sess-1", "cli")
    finally:
        store.close()
    linked = tmp_path / "symlink.db"
    try:
        os.symlink(real, linked)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"creating a symlink is not permitted on this host: {exc}")
    with pytest.raises(PlantedStateDbLinkError):
        SessionDB(linked)
    assert real.stat().st_size > 0