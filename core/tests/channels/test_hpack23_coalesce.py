"""HPACK-23 / E-20 — per-entity webhook coalescing (latest wins, bounded wait)."""

from __future__ import annotations

import pytest

from atlas.webhooks.coalesce import (
    CoalescedItem,
    WebhookCoalescer,
    coalesce_item,
)

pytestmark = pytest.mark.unit


def _github(delivery: str, repo: str, number: int, *, event: str = "pull_request") -> CoalescedItem:
    return coalesce_item(
        provider="github",
        event=event,
        delivery_id=delivery,
        payload={"repository": {"full_name": repo}, "number": number, "state": delivery},
        received_at=0.0,
        prompt=f"event {delivery}",
    )


def test_quiet_window_keeps_only_the_latest_event() -> None:
    coalescer = WebhookCoalescer(quiet_window_seconds=2.0, max_wait_seconds=20.0)
    first = _github("d-1", "acme/repo", 1)
    second = _github("d-2", "acme/repo", 1)
    third = _github("d-3", "acme/repo", 1)
    assert coalescer.submit(first, 0.0).pending
    assert coalescer.submit(second, 0.5).pending
    assert coalescer.submit(third, 1.0).pending
    assert coalescer.drain_due(2.9) == []
    batches = coalescer.drain_due(3.0)
    assert len(batches) == 1
    batch = batches[0]
    assert batch.count == 3
    assert batch.delivery_id == "d-3"
    assert batch.payload["state"] == "d-3"
    assert set(batch.superseded_delivery_ids) == {"d-1", "d-2"}
    assert set(batch.superseded_events) == {"pull_request"}
    assert "d-3" in batch.receipt_note() and "d-1" in batch.receipt_note()
    assert batch.to_receipt()["count"] == 3
    assert coalescer.pending_count() == 0


def test_max_wait_forces_the_latest_event_even_under_a_steady_stream() -> None:
    coalescer = WebhookCoalescer(quiet_window_seconds=2.0, max_wait_seconds=5.0)
    for index in range(5):
        outcome = coalescer.submit(_github(f"d-{index}", "acme/repo", 9), float(index))
        assert outcome.pending, f"event {index} should be buffered before max_wait"
    assert coalescer.drain_due(4.9) == []
    batches = coalescer.drain_due(5.0)
    assert len(batches) == 1
    assert batches[0].count == 5
    assert batches[0].delivery_id == "d-4"
    assert batches[0].first_at == 0.0


def test_submit_at_max_wait_deadline_emits_immediately() -> None:
    coalescer = WebhookCoalescer(quiet_window_seconds=2.0, max_wait_seconds=5.0)
    coalescer.submit(_github("d-1", "acme/repo", 1), 0.0)
    outcome = coalescer.submit(_github("d-2", "acme/repo", 1), 5.0)
    assert outcome.disposition == "emit_now"
    assert outcome.reason == "max_wait_reached"
    assert outcome.batch is not None and outcome.batch.count == 2
    assert outcome.batch.delivery_id == "d-2"
    assert coalescer.pending_count() == 0


def test_distinct_entities_are_independent_groups() -> None:
    coalescer = WebhookCoalescer(quiet_window_seconds=1.0, max_wait_seconds=10.0)
    coalescer.submit(_github("a-1", "acme/one", 1), 0.0)
    coalescer.submit(_github("a-2", "acme/one", 1), 0.2)
    coalescer.submit(_github("b-1", "acme/two", 2), 0.2)
    batches = coalescer.drain_due(1.5)
    assert len(batches) == 2
    by_key = {batch.key: batch for batch in batches}
    assert by_key["github|pull_request|acme/one"].count == 2
    assert by_key["github|pull_request|acme/two"].count == 1


def test_unresolved_key_dispatches_immediately() -> None:
    coalescer = WebhookCoalescer()
    item = coalesce_item(provider="github", event="ping", delivery_id="p-1",
                         payload={"zen": "hello"}, received_at=0.0)
    outcome = coalescer.submit(item, 10.0)
    assert outcome.disposition == "emit_now"
    assert outcome.reason == "key_unresolved"
    assert coalescer.pending_count() == 0


def test_custom_key_path_and_bounded_capacity() -> None:
    coalescer = WebhookCoalescer(
        quiet_window_seconds=1.0, max_wait_seconds=10.0,
        key_paths={"custom": "data.id"}, max_groups=2)
    for index in range(3):
        coalescer.submit(
            coalesce_item(provider="custom", event="upsert", delivery_id=f"c-{index}",
                          payload={"data": {"id": index}}, received_at=0.0),
            0.0,
        )
    assert coalescer.pending_count() == 2
    forced = coalescer.drain_due(0.0)
    assert len(forced) == 1 and forced[0].key == "custom|upsert|0"
    assert coalescer.flush()[0].key == "custom|upsert|1"


def test_next_due_tracks_the_earliest_group() -> None:
    coalescer = WebhookCoalescer(quiet_window_seconds=2.0, max_wait_seconds=20.0)
    assert coalescer.next_due_at(0.0) is None
    coalescer.submit(_github("d-1", "acme/repo", 1), 10.0)
    assert coalescer.next_due_at(10.0) == 12.0
    assert coalescer.next_delay(11.0) == pytest.approx(1.0)