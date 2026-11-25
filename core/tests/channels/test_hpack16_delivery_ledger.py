"""HPACK-16 delivery ledger: tri-state outcomes, crash fencing, manual resolution.

Real SQLite files (no fake queue): the point of the ledger is that the state
survives the process that created it.
"""

from __future__ import annotations

import sqlite3

import pytest

from atlas.channels.delivery import (
    CLAIM_LEASE_SECONDS,
    OUTCOME_DEAD_LETTER,
    OUTCOME_DEAD_TARGET,
    OUTCOME_FAILED_RETRYABLE,
    OUTCOME_UNKNOWN,
    RETRY_DELAYS_SECONDS,
    STATUS_DEAD,
    STATUS_DELIVERED,
    STATUS_PENDING,
    STATUS_SENDING,
    STATUS_UNKNOWN_OUTCOME,
    DeliveryQueue,
    idempotency_key,
)

pytestmark = pytest.mark.unit


def _claim_one(queue: DeliveryQueue, *, now: float, worker: str = "gateway-1"):
    batch = queue.claim_due(worker_id=worker, now=now)
    assert len(batch) == 1
    return batch[0]


def _legacy_schema(db: sqlite3.Connection) -> None:
    """The pre-HPACK-16 table shape, used to prove the migration is additive."""
    db.execute(
        """
        CREATE TABLE outbound_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL,
            account TEXT NOT NULL DEFAULT '',
            chat_id TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            reply_to TEXT NOT NULL DEFAULT '',
            attachments TEXT NOT NULL DEFAULT '[]',
            metadata TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_at REAL NOT NULL DEFAULT 0,
            claimed_at REAL,
            claimed_by TEXT DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )


def test_crash_after_claim_fences_unknown_and_never_resends(tmp_path):
    path = tmp_path / "delivery.db"
    queue = DeliveryQueue(path)
    key = queue.enqueue("telegram", "100", "hello", now=100.0)

    claimed = _claim_one(queue, now=100.0)
    assert claimed.status == STATUS_SENDING
    assert claimed.state == STATUS_SENDING  # in flight: no disposition yet
    assert claimed.attempts == 1
    assert claimed.send_started_at == 100.0
    queue.close()  # the process dies: no mark_delivered / fail is ever called

    # The next process starts inside the 120s lease. Fence mode never re-claims
    # a sending row, and the startup fence (fence_all=True) ignores the lease
    # age: a fast restart must not replay an unobserved send.
    restarted = DeliveryQueue(path, fence_stale_sending=True)
    assert restarted.claim_due(now=100.5) == []
    assert restarted.get(key).status == STATUS_SENDING

    fenced = restarted.recover_after_crash(now=100.5, fence_all=True)
    assert fenced == 1

    row = restarted.get(key)
    assert row.status == STATUS_UNKNOWN_OUTCOME
    assert row.state == OUTCOME_UNKNOWN
    assert row.outcome == OUTCOME_UNKNOWN
    assert row.attempts == 1  # the crashed attempt is not refunded nor retried
    assert "not resent" in row.last_error
    assert row.resolved_at == 0.0  # terminal but unresolved (needs a human)

    # An unknown row is never claimable again, not even much later / re-derived due.
    for later in (100.5, 100.0 + CLAIM_LEASE_SECONDS + 2.0, 10_000.0, 1_000_000.0):
        assert restarted.claim_due(now=later) == []
    assert restarted.list_pending() == []
    assert [
        record.idempotency_key for record in restarted.list_by_status("unknown_outcome")
    ] == [key]
    assert [
        record.idempotency_key for record in restarted.list_by_status(OUTCOME_UNKNOWN)
    ] == [key]
    restarted.close()

    # A brand-new process opening the same file still sees the terminal row and
    # still refuses to resend it.
    reopened = DeliveryQueue(path)
    assert reopened.get(key).status == STATUS_UNKNOWN_OUTCOME
    assert reopened.claim_due(now=2_000_000.0) == []

    # Operator decision: retry is explicit, audited, and only then claimable.
    assert reopened.resolve_unknown(
        key, "retry", note="operator accepts duplicate risk", now=50_000.0
    )
    row = reopened.get(key)
    assert row.status == STATUS_PENDING
    assert row.outcome == OUTCOME_FAILED_RETRYABLE
    assert row.next_retry_at == 50_000.0
    assert row.last_error.startswith("manual resolve (retry)")
    assert row.metadata["resolution"]["previous_error"]
    claimed = _claim_one(reopened, now=50_000.0, worker="gateway-2")
    assert claimed.attempts == 2  # the unknown attempt did not consume two retries

    assert reopened.mark_delivered(claimed.id, "tg-42") is True
    assert reopened.mark_delivered(claimed.id, "tg-42") is True  # idempotent
    delivered = reopened.get(key)
    assert delivered.status == STATUS_DELIVERED
    assert delivered.outcome == "delivered"
    assert delivered.metadata["message_id"] == "tg-42"
    reopened.close()


def test_unknown_resolution_delivered_and_dead_are_one_shot(tmp_path):
    path = tmp_path / "delivery.db"
    queue = DeliveryQueue(path)
    key_ok = queue.enqueue("slack", "C1", "may have landed")
    key_dead = queue.enqueue("slack", "C2", "give up")
    batch = queue.claim_due(now=200.0)
    assert len(batch) == 2
    queue.close()  # owner dies without settling

    queue = DeliveryQueue(path, fence_stale_sending=True)
    assert queue.recover_after_crash(
        now=200.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 2
    assert queue.get(key_ok).status == STATUS_UNKNOWN_OUTCOME

    assert queue.resolve_unknown(key_ok, "delivered", note="user confirmed") is True
    row = queue.get(key_ok)
    assert row.status == STATUS_DELIVERED
    assert row.metadata["resolution"]["outcome"] == "delivered"
    assert row.resolved_at > 0

    assert queue.resolve_unknown(key_dead, "dead", note="target gone") is True
    row = queue.get(key_dead)
    assert row.status == STATUS_DEAD
    assert row.outcome == OUTCOME_DEAD_LETTER
    assert row.resolved_at > 0

    # A second resolution never rewrites the settled row.
    assert queue.resolve_unknown(key_ok, "retry") is False
    assert queue.get(key_ok).status == STATUS_DELIVERED
    assert queue.resolve_unknown("missing-key", "delivered") is False
    with pytest.raises(ValueError):
        queue.resolve_unknown(key_ok, "banana")
    queue.close()


def test_mark_delivered_confirms_an_unknown_row_and_is_idempotent(tmp_path):
    path = tmp_path / "delivery.db"
    queue = DeliveryQueue(path)
    key = queue.enqueue("telegram", "100", "hi")
    claimed = _claim_one(queue, now=10.0)
    queue.close()  # crash without settling

    queue = DeliveryQueue(path, fence_stale_sending=True)
    assert queue.recover_after_crash(
        now=10.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 1
    assert queue.get(key).status == STATUS_UNKNOWN_OUTCOME

    assert queue.mark_delivered(claimed.id, "tg-1", note="screenshot proved delivery") is True
    row = queue.get(key)
    assert row.status == STATUS_DELIVERED
    assert row.metadata["message_id"] == "tg-1"
    assert row.metadata["resolution_note"] == "screenshot proved delivery"
    assert queue.mark_delivered(claimed.id, "tg-1") is True
    assert queue.get(key).status == STATUS_DELIVERED
    queue.close()


def test_normal_failure_is_retryable_with_the_existing_backoff_ladder(tmp_path):
    queue = DeliveryQueue(tmp_path / "delivery.db")
    key = queue.enqueue("telegram", "100", "hi", now=1000.0)
    now = 1000.0
    for expected_delay in RETRY_DELAYS_SECONDS[:2]:
        claimed = _claim_one(queue, now=now)
        assert claimed.status == STATUS_SENDING
        assert queue.fail(claimed.id, "transient", retryable=True, now=now) == "retry"
        row = queue.get(key)
        assert row.status == STATUS_PENDING            # legacy status vocabulary
        assert row.outcome == OUTCOME_FAILED_RETRYABLE  # precise disposition
        assert row.state == OUTCOME_FAILED_RETRYABLE
        assert row.next_retry_at == now + expected_delay
        assert row.resolved_at == 0.0
        assert queue.claim_due(now=now + expected_delay - 1.0) == []
        now += expected_delay + 1.0
    row = queue.get(key)
    assert row.attempts == 2
    queue.close()


def test_dead_target_and_dead_letter_outcomes_are_not_retryable(tmp_path):
    queue = DeliveryQueue(tmp_path / "delivery.db")
    key_target = queue.enqueue("telegram", "100", "blocked")
    key_letter = queue.enqueue("telegram", "200", "bad payload")
    batch = queue.claim_due(now=50.0)
    assert len(batch) == 2
    by_key = {record.chat_id: record for record in batch}
    assert queue.fail(by_key["100"].id, "forbidden", retryable=False, dead_target=True) == "dead"
    assert queue.fail(by_key["200"].id, "invalid", retryable=False) == "dead"
    assert queue.get(key_target).outcome == OUTCOME_DEAD_TARGET
    assert queue.get(key_letter).outcome == OUTCOME_DEAD_LETTER
    assert {
        record.idempotency_key for record in queue.list_by_status("dead_target")
    } == {key_target}
    assert queue.list_pending() == []
    assert queue.claim_due(now=1_000_000.0) == []
    queue.close()


def test_fail_never_resurrects_an_unknown_row(tmp_path):
    path = tmp_path / "delivery.db"
    queue = DeliveryQueue(path)
    key = queue.enqueue("telegram", "100", "hi")
    claimed = _claim_one(queue, now=100.0)
    queue.close()  # crash without settling

    queue = DeliveryQueue(path, fence_stale_sending=True)
    assert queue.recover_after_crash(
        now=100.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 1
    assert queue.fail(claimed.id, "late failure report") == "gone"
    assert queue.get(key).status == STATUS_UNKNOWN_OUTCOME
    assert queue.mark_dead(claimed.id, "late") is False
    assert queue.get(key).status == STATUS_UNKNOWN_OUTCOME
    queue.close()


def test_fence_stale_sending_constructor_guards_without_explicit_recovery(tmp_path):
    path = tmp_path / "delivery.db"
    crashed = DeliveryQueue(path, fence_stale_sending=True)
    key = crashed.enqueue("telegram", "100", "hi", now=100.0)
    assert len(crashed.claim_due(now=100.0)) == 1
    crashed.close()  # the owner dies without settling the row

    # A fresh object (the restarted gateway) polls: the expired lease is fenced
    # instead of being blindly reclaimed.
    restarted = DeliveryQueue(path, fence_stale_sending=True)
    assert restarted.claim_due(now=100.0 + CLAIM_LEASE_SECONDS + 1.0) == []
    row = restarted.get(key)
    assert row.status == STATUS_UNKNOWN_OUTCOME
    assert row.attempts == 1
    restarted.close()


def test_fast_restart_before_lease_expiry_never_resends(tmp_path):
    path = tmp_path / "fast-restart.db"
    process_a = DeliveryQueue(path, fence_stale_sending=True)
    key = process_a.enqueue(
        "telegram", "100", "may already have landed", now=100.0
    )
    claimed = process_a.claim_due(worker_id="gateway-a", now=100.0)
    assert len(claimed) == 1 and claimed[0].status == STATUS_SENDING
    process_a.close()  # dies inside the 120s lease, without settling

    process_b = DeliveryQueue(path, fence_stale_sending=True)
    # One second later the lease is still alive: fence mode claims nothing.
    assert process_b.claim_due(worker_id="gateway-b", now=101.0) == []
    assert process_b.get(key).status == STATUS_SENDING
    # The per-poll sweep does not fence an unexpired lease ...
    assert process_b.recover_after_crash(now=101.0) == 0
    assert process_b.get(key).status == STATUS_SENDING
    # ... but the startup call fences every orphaned sending row regardless of
    # lease age (fresh process => empty active set => all of them are dead owners).
    assert process_b.recover_after_crash(now=101.0, fence_all=True) == 1
    row = process_b.get(key)
    assert row.status == STATUS_UNKNOWN_OUTCOME
    assert row.outcome == OUTCOME_UNKNOWN
    assert row.attempts == 1
    assert "not resent" in row.last_error
    # Never claimable afterwards: immediately, at restart, or after the lease.
    assert process_b.claim_due(now=102.0) == []
    assert process_b.claim_due(now=100.0 + CLAIM_LEASE_SECONDS + 1.0) == []
    process_b.close()


def test_fence_mode_never_reclaims_active_sending_rows(tmp_path):
    path = tmp_path / "active.db"
    queue = DeliveryQueue(path, fence_stale_sending=True)
    key = queue.enqueue("telegram", "100", "hi", now=100.0)
    claimed = _claim_one(queue, now=100.0)

    # The same pump never gets the active row back — not while the lease is
    # held and not after it expires; nor may recovery fence a live send.
    assert queue.claim_due(now=101.0) == []
    assert queue.claim_due(now=100.0 + CLAIM_LEASE_SECONDS + 1.0) == []
    assert queue.recover_after_crash(now=100.0 + CLAIM_LEASE_SECONDS + 1.0) == 0
    assert queue.recover_after_crash(
        now=100.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 0
    assert queue.get(key).status == STATUS_SENDING

    # The live send settles normally.
    assert queue.mark_delivered(claimed.id, "m-active") is True
    assert queue.get(key).status == STATUS_DELIVERED
    queue.close()


def test_legacy_database_migrates_additively_and_keeps_rows_claimable(tmp_path):
    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path)
    with db:
        _legacy_schema(db)
        db.execute(
            "INSERT INTO outbound_messages"
            "(idempotency_key, channel, chat_id, content, created_at, updated_at)"
            " VALUES ('legacy-key', 'telegram', '100', 'old message', 1.0, 1.0)"
        )
    db.close()

    queue = DeliveryQueue(path)
    row = queue.get("legacy-key")
    assert row is not None
    assert row.status == STATUS_PENDING
    assert row.outcome == ""
    assert row.send_started_at == 0.0

    # The new columns exist on the old file (ALTER TABLE, no rebuild).
    columns = {
        str(info[1]) for info in queue._db.execute("PRAGMA table_info(outbound_messages)")
    }
    assert {"outcome", "send_started_at", "resolved_at"} <= columns

    claimed = _claim_one(queue, now=10.0)
    assert claimed.status == STATUS_SENDING
    queue.close()  # crash without settling

    queue = DeliveryQueue(path, fence_stale_sending=True)
    assert queue.recover_after_crash(
        now=10.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 1
    assert queue.get("legacy-key").status == STATUS_UNKNOWN_OUTCOME
    queue.close()


def test_unknown_outcome_is_excluded_from_list_pending_and_counts(tmp_path):
    path = tmp_path / "delivery.db"
    queue = DeliveryQueue(path)
    key = queue.enqueue("telegram", "100", "hi")
    _claim_one(queue, now=100.0)
    queue.close()  # crash without settling

    queue = DeliveryQueue(path, fence_stale_sending=True)
    assert queue.recover_after_crash(
        now=100.0 + CLAIM_LEASE_SECONDS + 1.0, fence_all=True
    ) == 1
    assert queue.counts() == {STATUS_UNKNOWN_OUTCOME: 1}
    assert queue.outcome_counts() == {OUTCOME_UNKNOWN: 1}
    assert queue.list_pending() == []
    assert queue.get(key).is_terminal is True
    queue.close()


def test_idempotency_key_namespace_unchanged():
    key = idempotency_key("telegram", "100", "hello", account="a", reply_to="r")
    assert len(key) == 64
    assert key == idempotency_key("telegram", "100", "hello", account="a", reply_to="r")
