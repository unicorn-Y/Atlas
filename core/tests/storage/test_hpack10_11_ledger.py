"""HPACK-11 ledger tests: real SQLite files, restart durability, receipts and fences.

The ledger mixins are composed into a test-local ``LedgerDB`` because the controller's
integration commit adds them to ``SessionDB`` itself. Every assertion is made against a real
temporary ``state.db`` opened by ``SessionDB``: nothing is mocked and no second database or
in-memory store is involved.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_admissions import (
    ADMISSION_REQUEUED,
    SessionAdmissionsMixin,
    ensure_persistence_ledger_schema,
)
from atlas.engine.state.atlas_state_worker_executions import SessionWorkerExecutionsMixin
from atlas.storage import (
    AdmissionConflict,
    AtlasSessionBackend,
    FenceStale,
    InvalidParams,
    LedgerNotFound,
    ProofRejected,
    StaleFenceKind,
    StoreScope,
    UnknownOutcomeBarrier,
)

pytestmark = pytest.mark.unit


class LedgerDB(SessionAdmissionsMixin, SessionWorkerExecutionsMixin, SessionDB):
    """The store with the HPACK-11 mixins wired, as the controller will wire them."""


def _open_ledger(db_path: Path) -> LedgerDB:
    db = LedgerDB(db_path)
    db._execute_write(ensure_persistence_ledger_schema)
    return db


@pytest.fixture()
def ledger(tmp_path):
    db = _open_ledger(tmp_path / "state.db")
    db.create_session("sess-1", "cli")
    try:
        yield db
    finally:
        db.close()


def _admit(db: LedgerDB, request_id: str, *, principal_id: str = "p1", payload=None, intent: str = "queue"):
    return db.admit(
        principal_id=principal_id,
        session_id="sess-1",
        request_id=request_id,
        payload={"text": request_id} if payload is None else payload,
        owner_epoch=1,
        intent=intent,
    )


# ── Schema ────────────────────────────────────────────────────────────────


def test_ledger_schema_hook_is_idempotent_and_lives_in_the_one_state_db(tmp_path):
    db = _open_ledger(tmp_path / "state.db")
    try:
        db._execute_write(ensure_persistence_ledger_schema)  # second call: no error, no change
        with db._read_ctx() as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            indexes = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
            }
            admission_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'session_admissions'"
            ).fetchone()[0]
            worker_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'worker_executions'"
            ).fetchone()[0]
        assert {"sessions", "messages", "session_admissions", "worker_executions", "worker_receipts"} <= tables
        assert {"session_admissions_pending", "idx_session_admissions_principal_request",
                "idx_worker_executions_session_status"} <= indexes
        assert "REFERENCES sessions(id) ON DELETE RESTRICT" in admission_sql
        assert "REFERENCES sessions(id) ON DELETE RESTRICT" in worker_sql
    finally:
        db.close()


# ── Admissions ────────────────────────────────────────────────────────────


def test_admit_is_idempotent_by_request_and_digest(ledger):
    first, created = _admit(ledger, "req-1")
    assert created is True
    assert first["status"] == "queued"
    assert first["intent"] == "queue"
    assert first["generation"] is None
    assert first["payload"] == {"text": "req-1"}
    assert first["lineage"] == ("sess-1",)

    replay, created_again = _admit(ledger, "req-1")
    assert created_again is False
    assert replay["admission_id"] == first["admission_id"]
    assert replay["seq"] == first["seq"]
    assert len(ledger.list_admissions("sess-1")) == 1

    with pytest.raises(AdmissionConflict) as caught:
        _admit(ledger, "req-1", payload={"text": "another payload"})
    assert caught.value.entity_id == first["admission_id"]

    # The same request id under another principal is a distinct identity.
    other_principal, created_other = _admit(ledger, "req-1", principal_id="p2")
    assert created_other is True
    assert other_principal["admission_id"] != first["admission_id"]

    with pytest.raises(LedgerNotFound):
        ledger.admit(
            principal_id="p1", session_id="missing", request_id="req-x",
            payload={}, owner_epoch=1,
        )
    with pytest.raises(InvalidParams):
        _admit(ledger, "req-2", intent="execute")
    with pytest.raises(InvalidParams):
        _admit(ledger, "req-3", payload="not-a-mapping")


def test_claim_is_fifo_and_settlement_is_idempotent(ledger):
    head, _ = _admit(ledger, "req-head")
    second, _ = _admit(ledger, "req-second")
    assert ledger.runtime_generation("sess-1") == 0

    with pytest.raises(AdmissionConflict):
        ledger.claim_admission(second["admission_id"], 1, 0)  # behind the FIFO head
    with pytest.raises(FenceStale) as stale_generation:
        ledger.claim_admission(head["admission_id"], 1, 7)  # stale observed generation
    assert stale_generation.value.kind is StaleFenceKind.STALE_GENERATION
    assert ledger.runtime_generation("sess-1") == 0

    claimed = ledger.claim_admission(head["admission_id"], 1, 0)
    assert claimed["status"] == "started"
    assert claimed["owner_epoch"] == 1
    assert claimed["generation"] == 1
    assert ledger.runtime_generation("sess-1") == 1

    with pytest.raises(AdmissionConflict):
        ledger.claim_admission(second["admission_id"], 1, 1)  # an earlier claim is still started
    with pytest.raises(AdmissionConflict):
        ledger.claim_admission(head["admission_id"], 1, 1)  # already started

    settled = ledger.settle_admission(
        head["admission_id"], "completed", owner_epoch=1, generation=1
    )
    assert settled["status"] == "terminal" and settled["outcome"] == "completed"
    replay = ledger.settle_admission(head["admission_id"], "completed", owner_epoch=1, generation=1)
    assert replay["status"] == "terminal" and replay["outcome"] == "completed"
    with pytest.raises(AdmissionConflict):
        ledger.settle_admission(head["admission_id"], "failed", owner_epoch=1, generation=1)

    claimed_second = ledger.claim_admission(second["admission_id"], 2, 1)
    assert claimed_second["status"] == "started" and claimed_second["generation"] == 2
    with pytest.raises(FenceStale) as stale_epoch:
        ledger.settle_admission(second["admission_id"], "completed", owner_epoch=99, generation=2)
    assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as stale_generation:
        ledger.settle_admission(second["admission_id"], "completed", generation=1)
    assert stale_generation.value.kind is StaleFenceKind.STALE_GENERATION
    assert ledger.settle_admission(second["admission_id"], "interrupted")["outcome"] == "interrupted"


def test_cancel_only_cancels_a_queued_admission(ledger):
    queued, _ = _admit(ledger, "req-cancel")
    cancelled = ledger.cancel_admission(queued["admission_id"])
    assert cancelled["status"] == "terminal" and cancelled["outcome"] == "cancelled"
    assert ledger.cancel_admission(queued["admission_id"])["outcome"] == "cancelled"

    started, _ = _admit(ledger, "req-started")
    ledger.claim_admission(started["admission_id"], 1, 0)
    with pytest.raises(FenceStale):
        ledger.cancel_admission(started["admission_id"])


def test_restart_marks_started_admissions_unknown_and_blocks_blind_replay(tmp_path):
    db_path = tmp_path / "state.db"
    db = _open_ledger(db_path)
    db.create_session("sess-1", "cli")
    started, _ = _admit(db, "req-lost")
    queued, _ = _admit(db, "req-next")
    db.claim_admission(started["admission_id"], 1, 0)
    assert db.admission_status(started["admission_id"])["status"] == "started"
    db.close()

    reopened = _open_ledger(db_path)  # the same file, a new process-equivalent handle
    try:
        assert reopened.admission_status(started["admission_id"])["status"] == "started"
        assert reopened.mark_unknown_admissions(owner_epoch=2) == 1
        assert reopened.mark_unknown_admissions(owner_epoch=2) == 0  # recovery is idempotent
        unknown = reopened.admission_status(started["admission_id"])
        assert unknown["status"] == "unknown" and unknown["outcome"] is None

        # The barrier blocks the FIFO and every later claim until an explicit resolution.
        with pytest.raises(UnknownOutcomeBarrier):
            reopened.claim_admission(started["admission_id"], 2, 1)
        with pytest.raises(UnknownOutcomeBarrier):
            reopened.claim_admission(queued["admission_id"], 2, 1)
        with pytest.raises(UnknownOutcomeBarrier):
            reopened.settle_admission(started["admission_id"], "completed")

        resolved = reopened.resolve_unknown_admission(
            started["admission_id"], "interrupted", epoch=2, generation=1
        )
        assert resolved["status"] == "terminal" and resolved["outcome"] == "interrupted"
        replay = reopened.resolve_unknown_admission(
            started["admission_id"], "interrupted", epoch=2, generation=1
        )
        assert replay["outcome"] == "interrupted"

        claimed = reopened.claim_admission(queued["admission_id"], 2, 1)
        assert claimed["generation"] == 2
    finally:
        reopened.close()


def test_explicit_requeue_restores_the_fifo_position(tmp_path):
    db_path = tmp_path / "state.db"
    db = _open_ledger(db_path)
    db.create_session("sess-1", "cli")
    first, _ = _admit(db, "req-first")
    second, _ = _admit(db, "req-second")
    db.claim_admission(first["admission_id"], 1, 0)
    db.close()

    reopened = _open_ledger(db_path)
    try:
        reopened.mark_unknown_admissions()
        requeued = reopened.resolve_unknown_admission(
            first["admission_id"], ADMISSION_REQUEUED, epoch=2, generation=1
        )
        assert requeued["status"] == "queued"
        assert requeued["generation"] == 1, "the high-water generation is kept; it never regresses"
        assert requeued["owner_epoch"] == 2
        assert requeued["seq"] < second["seq"]
        assert reopened.runtime_generation("sess-1") == 1
        with pytest.raises(AdmissionConflict):
            reopened.claim_admission(second["admission_id"], 2, 1)  # first is the FIFO head again
        claimed = reopened.claim_admission(first["admission_id"], 2, 1)
        assert claimed["status"] == "started" and claimed["generation"] == 2
    finally:
        reopened.close()


# ── Worker executions and receipts ────────────────────────────────────────


def _register(db: LedgerDB, execution_id: str = "exec-1", *, session_id: str = "sess-1") -> dict:
    return db.register_worker_execution(
        execution_id=execution_id,
        session_id=session_id,
        kind="compute",
        owner_epoch=1,
        generation=0,
        adoption_secret="adoption-secret-1",
    )


def test_register_and_start_are_idempotent_and_fenced(ledger):
    row = _register(ledger)
    assert row["status"] == "registered" and row["last_sequence"] == 0 and row["generation"] == 0
    again = _register(ledger)
    assert again["execution_id"] == row["execution_id"] and again["status"] == "registered"
    with pytest.raises(AdmissionConflict):
        ledger.register_worker_execution(
            execution_id="exec-1", session_id="sess-1", kind="compute",
            owner_epoch=1, generation=0, adoption_secret="another-secret",
        )
    with pytest.raises(LedgerNotFound):
        _register(ledger, "exec-missing-session", session_id="missing")

    started = ledger.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=0)
    assert started["status"] == "running"
    assert ledger.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=0)["status"] == "running"
    with pytest.raises(FenceStale) as stale_epoch:
        ledger.start_worker_execution(execution_id="exec-1", owner_epoch=9, generation=0)
    assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as stale_generation:
        ledger.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=3)
    assert stale_generation.value.kind is StaleFenceKind.STALE_GENERATION


def test_receipt_commits_the_domain_write_atomically_and_replays_exactly(ledger):
    _register(ledger)
    ledger.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=0)
    write_calls: list[int] = []

    def domain_write(conn):
        write_calls.append(1)
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?, ?, ?, ?)",
            ("sess-1", "assistant", "receipted message", time.time()),
        )

    result = ledger.record_worker_receipt("exec-1", 1, "digest-1", {"count": 1}, domain_write)
    assert result == {"count": 1}
    assert write_calls == [1]
    assert [message["content"] for message in ledger.get_messages("sess-1")] == ["receipted message"]
    assert ledger.worker_execution_status("exec-1")["last_sequence"] == 1

    replay = ledger.record_worker_receipt("exec-1", 1, "digest-1", {"count": 1}, domain_write)
    assert replay == {"count": 1}
    assert write_calls == [1], "an exact duplicate replays the stored result without re-running the write"
    assert len(ledger.get_messages("sess-1")) == 1

    with pytest.raises(AdmissionConflict):
        ledger.record_worker_receipt("exec-1", 1, "other-digest", {"count": 1})
    with pytest.raises(InvalidParams):
        ledger.record_worker_receipt("exec-1", 3, "digest-3", {})  # gap: next is 2
    with pytest.raises(InvalidParams):
        ledger.record_worker_receipt("exec-1", 0, "digest-0", {})

    assert ledger.record_worker_receipt("exec-1", 2, "digest-2", {"count": 2}) == {"count": 2}
    receipts = ledger.worker_receipts("exec-1")
    assert [receipt["sequence"] for receipt in receipts] == [1, 2]
    assert [receipt["result"] for receipt in receipts] == [{"count": 1}, {"count": 2}]

    settled = ledger.settle_worker_execution("exec-1", "completed", owner_epoch=1, generation=0)
    assert settled["status"] == "terminal" and settled["outcome"] == "completed"
    assert ledger.settle_worker_execution("exec-1", "completed")["outcome"] == "completed"
    with pytest.raises(AdmissionConflict):
        ledger.settle_worker_execution("exec-1", "failed")


def test_a_failed_domain_write_rolls_the_receipt_back(ledger):
    _register(ledger)
    ledger.start_worker_execution(execution_id="exec-1", owner_epoch=1, generation=0)

    def exploding_write(conn):
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?, ?, ?, ?)",
            ("sess-1", "user", "will roll back", time.time()),
        )
        raise RuntimeError("domain write failed after touching the store")

    with pytest.raises(RuntimeError):
        ledger.record_worker_receipt("exec-1", 1, "digest-1", {"count": 1}, exploding_write)
    assert ledger.worker_receipts("exec-1") == []
    assert ledger.worker_execution_status("exec-1")["last_sequence"] == 0
    assert ledger.get_messages("sess-1") == [], "the domain write rolled back with the receipt"

    # The same sequence can be committed afterwards, proving the rolled-back attempt left no trace.
    assert ledger.record_worker_receipt("exec-1", 1, "digest-1", {"count": 1}) == {"count": 1}


def test_crashed_execution_recovers_unknown_and_blocks_blind_replay(tmp_path):
    db_path = tmp_path / "state.db"
    db = _open_ledger(db_path)
    db.create_session("sess-1", "cli")
    _register(db, "exec-crash")
    db.start_worker_execution(execution_id="exec-crash", owner_epoch=1, generation=0)
    db.record_worker_receipt("exec-crash", 1, "digest-1", {"count": 1})
    db.close()  # crash-equivalent: started work with no settlement

    reopened = _open_ledger(db_path)
    try:
        assert reopened.worker_execution_status("exec-crash")["status"] == "running"
        recovered = reopened.recover_unknown_worker_executions(owner_epoch=2)
        assert recovered == 1
        assert reopened.recover_unknown_worker_executions(owner_epoch=2) == 0  # idempotent
        assert reopened.worker_execution_status("exec-crash")["status"] == "unknown"

        with pytest.raises(UnknownOutcomeBarrier):
            reopened.record_worker_receipt("exec-crash", 2, "digest-2", {"count": 2})
        with pytest.raises(UnknownOutcomeBarrier):
            reopened.start_worker_execution(execution_id="exec-crash", owner_epoch=1, generation=0)

        resolved = reopened.resolve_unknown_worker_execution(
            "exec-crash", "interrupted", epoch=2, generation=0
        )
        assert resolved["status"] == "terminal" and resolved["outcome"] == "interrupted"
        assert reopened.resolve_unknown_worker_execution(
            "exec-crash", "interrupted", epoch=2, generation=0
        )["outcome"] == "interrupted"
        with pytest.raises(FenceStale):
            reopened.resolve_unknown_worker_execution("exec-crash", "interrupted", epoch=2, generation=9)
        with pytest.raises(FenceStale):
            reopened.record_worker_receipt("exec-crash", 2, "digest-2", {"count": 2})
    finally:
        reopened.close()


def test_adoption_requires_the_secret_and_a_newer_epoch(ledger):
    _register(ledger, "exec-adopt")
    with pytest.raises(ProofRejected):
        ledger.adopt_worker_execution(
            execution_id="exec-adopt", session_id="sess-1", generation=0,
            adoption_secret="wrong-secret", owner_epoch=2,
        )
    with pytest.raises(FenceStale):
        ledger.adopt_worker_execution(
            execution_id="exec-adopt", session_id="sess-1", generation=4,
            adoption_secret="adoption-secret-1", owner_epoch=2,
        )
    adopted = ledger.adopt_worker_execution(
        execution_id="exec-adopt", session_id="sess-1", generation=0,
        adoption_secret="adoption-secret-1", owner_epoch=2,
    )
    assert adopted["status"] == "running" and adopted["owner_epoch"] == 2
    assert adopted["last_sequence"] == 0, "adoption never rewinds or replays the receipt stream"
    with pytest.raises(FenceStale) as stale_epoch:
        ledger.adopt_worker_execution(
            execution_id="exec-adopt", session_id="sess-1", generation=0,
            adoption_secret="adoption-secret-1", owner_epoch=1,
        )
    assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH


def test_receipt_fences_reject_a_stale_owner_before_any_write(ledger):
    _register(ledger, "exec-fenced")
    ledger.start_worker_execution(execution_id="exec-fenced", owner_epoch=1, generation=0)
    writes: list[int] = []

    def domain_write(conn):
        writes.append(1)
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?, ?, ?, ?)",
            ("sess-1", "user", "must not land", time.time()),
        )

    with pytest.raises(FenceStale) as stale_epoch:
        ledger.record_worker_receipt(
            "exec-fenced", 1, "digest-1", {"count": 1}, domain_write,
            session_id="sess-1", owner_epoch=99, generation=0,
        )
    assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH

    with pytest.raises(FenceStale) as stale_generation:
        ledger.record_worker_receipt(
            "exec-fenced", 1, "digest-1", {"count": 1}, domain_write,
            session_id="sess-1", owner_epoch=1, generation=7,
        )
    assert stale_generation.value.kind is StaleFenceKind.STALE_GENERATION

    with pytest.raises(AdmissionConflict):
        ledger.record_worker_receipt(
            "exec-fenced", 1, "digest-1", {"count": 1}, domain_write,
            session_id="some-other-session", owner_epoch=1, generation=0,
        )

    assert writes == [], "a fence refusal must run no domain write"
    assert ledger.worker_receipts("exec-fenced") == [], "a fence refusal must persist no receipt"
    assert ledger.get_messages("sess-1") == []
    assert ledger.worker_execution_status("exec-fenced")["last_sequence"] == 0


def test_receipt_replay_with_matching_fences_returns_the_stored_result(ledger):
    _register(ledger, "exec-replay")
    ledger.start_worker_execution(execution_id="exec-replay", owner_epoch=1, generation=0)
    writes: list[int] = []

    def domain_write(conn):
        writes.append(1)
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?, ?, ?, ?)",
            ("sess-1", "assistant", "committed once", time.time()),
        )

    first = ledger.record_worker_receipt(
        "exec-replay", 1, "digest-1", {"count": 1}, domain_write,
        session_id="sess-1", owner_epoch=1, generation=0,
    )
    replay = ledger.record_worker_receipt(
        "exec-replay", 1, "digest-1", {"count": 1}, domain_write,
        session_id="sess-1", owner_epoch=1, generation=0,
    )
    assert replay == first == {"count": 1}
    assert writes == [1], "the exact replay must not run the domain write again"
    assert len(ledger.worker_receipts("exec-replay")) == 1
    assert len(ledger.get_messages("sess-1")) == 1

    # Fences are enforced before the replay read: a stale owner cannot even replay.
    with pytest.raises(FenceStale) as stale_epoch:
        ledger.record_worker_receipt(
            "exec-replay", 1, "digest-1", {"count": 1}, domain_write,
            session_id="sess-1", owner_epoch=99, generation=0,
        )
    assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH
    assert writes == [1]


def test_unknown_execution_settlement_requires_both_fences(tmp_path):
    db_path = tmp_path / "state.db"
    db = _open_ledger(db_path)
    db.create_session("sess-1", "cli")
    _register(db, "exec-unknown")
    db.start_worker_execution(execution_id="exec-unknown", owner_epoch=1, generation=0)
    db.close()

    reopened = _open_ledger(db_path)
    try:
        assert reopened.recover_unknown_worker_executions(owner_epoch=2) == 1
        assert reopened.worker_execution_status("exec-unknown")["status"] == "unknown"

        with pytest.raises(FenceStale) as epoch_missing:
            reopened.settle_worker_execution("exec-unknown", "interrupted")
        assert epoch_missing.value.kind is StaleFenceKind.STALE_EPOCH
        with pytest.raises(FenceStale) as generation_missing:
            reopened.settle_worker_execution("exec-unknown", "interrupted", owner_epoch=1)
        assert generation_missing.value.kind is StaleFenceKind.STALE_GENERATION
        assert reopened.worker_execution_status("exec-unknown")["status"] == "unknown", (
            "a fence refusal must not clear the unknown barrier"
        )

        with pytest.raises(FenceStale) as stale_epoch:
            reopened.settle_worker_execution(
                "exec-unknown", "interrupted", owner_epoch=9, generation=0
            )
        assert stale_epoch.value.kind is StaleFenceKind.STALE_EPOCH
        assert reopened.worker_execution_status("exec-unknown")["status"] == "unknown"

        settled = reopened.settle_worker_execution(
            "exec-unknown", "interrupted", owner_epoch=1, generation=0
        )
        assert settled["status"] == "terminal" and settled["outcome"] == "interrupted"
        # Terminal idempotent replay keeps working without fences, as before.
        assert reopened.settle_worker_execution("exec-unknown", "interrupted")["outcome"] == "interrupted"
    finally:
        reopened.close()


def test_two_sequential_handles_observe_one_ledger_row(tmp_path):
    db_path = tmp_path / "state.db"
    first = _open_ledger(db_path)
    first.create_session("sess-1", "cli")
    admitted, created = _admit(first, "req-shared")
    assert created is True

    second = _open_ledger(db_path)
    try:
        observed = second.admission_status(admitted["admission_id"])
        assert observed is not None
        assert observed["status"] == "queued"
        assert [row["admission_id"] for row in second.list_admissions("sess-1")] == [admitted["admission_id"]]
        claimed = second.claim_admission(admitted["admission_id"], 5, 0)
        assert claimed["status"] == "started"
        assert first.admission_status(admitted["admission_id"])["status"] == "started"
    finally:
        second.close()
        first.close()


def test_backend_repositories_reach_the_wired_ledger(tmp_path):
    """The contract handle serves the HPACK-11 ledger once the mixins are wired into the store class."""
    scope = StoreScope(home_dir=tmp_path, name="default", db_path=tmp_path / "state.db")
    backend = AtlasSessionBackend(session_db_factory=LedgerDB)
    store = backend.open(scope)
    try:
        store.session_db._execute_write(ensure_persistence_ledger_schema)
        store.sessions.create_session("sess-1", "cli")
        admitted, created = store.admissions.admit(
            principal_id="p1",
            session_id="sess-1",
            request_id="req-contract",
            payload={"text": "through the contract"},
            owner_epoch=1,
        )
        assert created is True
        claimed = store.admissions.claim_admission(admitted["admission_id"], 1, 0)
        assert claimed["status"] == "started" and claimed["generation"] == 1
        settled = store.admissions.settle_admission(
            admitted["admission_id"], "completed", owner_epoch=1, generation=1
        )
        assert settled["status"] == "terminal" and settled["outcome"] == "completed"

        registered = store.worker_executions.register_worker_execution(
            execution_id="exec-contract",
            session_id="sess-1",
            kind="compute",
            owner_epoch=1,
            generation=0,
            adoption_secret="secret",
        )
        assert registered["status"] == "registered"
        executions = store.worker_executions.list_worker_executions("sess-1")
        assert [row["execution_id"] for row in executions] == ["exec-contract"]
        store.worker_executions.start_worker_execution(
            execution_id="exec-contract", owner_epoch=1, generation=0
        )
        receipt = store.worker_executions.record_worker_receipt(
            "exec-contract", 1, "digest-1", {"ok": True},
            session_id="sess-1", owner_epoch=1, generation=0,
        )
        assert receipt == {"ok": True}
        assert store.worker_executions.record_worker_receipt(
            "exec-contract", 1, "digest-1", {"ok": True},
            session_id="sess-1", owner_epoch=1, generation=0,
        ) == {"ok": True}
        with pytest.raises(FenceStale):
            store.worker_executions.record_worker_receipt(
                "exec-contract", 1, "digest-1", {"ok": True},
                session_id="sess-1", owner_epoch=9, generation=0,
            )
        admissions_marked, executions_marked = store.recover_ledger(owner_epoch=2)
        assert (admissions_marked, executions_marked) == (0, 1)
        assert (
            store.worker_executions.worker_execution_status("exec-contract")["status"] == "unknown"
        )
        assert "admissions" in store.health.report().repositories
        assert "worker_executions" in store.health.report().repositories
    finally:
        backend.close()