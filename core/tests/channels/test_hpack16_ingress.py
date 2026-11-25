"""HPACK-16 ingress increments: pending_count filters (tombstones stay invisible)."""

from __future__ import annotations

import pytest

from atlas.channels.contract import MessageEvent, MessageType
from atlas.channels.ingress import IngressQueue, event_payload

pytestmark = pytest.mark.unit


def make_event(
    event_id: str, *, channel: str = "telegram", chat_id: str = "100", text: str = "hi"
) -> MessageEvent:
    return MessageEvent(
        channel=channel,
        account="",
        event_id=event_id,
        chat_id=chat_id,
        sender_id="42",
        kind=MessageType.TEXT,
        text=text,
    )


def test_pending_count_filters_by_channel_and_chat_without_counting_tombstones(tmp_path):
    queue = IngressQueue(tmp_path / "inbound.db")
    queue.enqueue_inbound(make_event("t1", chat_id="100"))
    queue.enqueue_inbound(make_event("t2", chat_id="100"))
    queue.enqueue_inbound(make_event("s1", channel="slack", chat_id="200"))

    assert queue.pending_count() == 3
    assert queue.pending_count(channel="telegram") == 2
    assert queue.pending_count(chat_id="100") == 2
    assert queue.pending_count(channel="telegram", chat_id="200") == 0
    assert queue.pending_count(channel="slack", chat_id="200") == 1

    # Ack removes the queue row and leaves a tombstone; the tombstone must not
    # be counted as pending work.
    record = queue.claim_batch(limit=1, worker_id="w1")[0]
    assert record.event.event_id == "t1"
    assert event_payload(record)["chat_id"] == "100"
    assert queue.ack(record.id) is True
    assert queue.tombstone_count() == 1
    assert queue.pending_count() == 2
    assert queue.pending_count(channel="telegram", chat_id="100") == 1
    assert queue.has_tombstone("telegram", "", "t1") is True

    # Filters are read-only: the remaining rows are still claimable normally.
    assert len(queue.claim_batch(limit=8, worker_id="w2")) == 2
    queue.close()


def test_pending_count_signature_accepts_legacy_no_argument_and_channel_calls(tmp_path):
    queue = IngressQueue(tmp_path / "inbound.db")
    queue.enqueue_inbound(make_event("a"))
    assert queue.pending_count() == 1
    assert queue.pending_count(channel="telegram") == 1
    assert queue.stats() == {"pending": 1, "tombstones": 0}
    queue.close()
