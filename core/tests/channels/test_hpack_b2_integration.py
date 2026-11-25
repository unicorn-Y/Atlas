"""Batch-2 cross-package wiring: the channel manager really uses the new pieces.

These tests go through ``ChannelManager`` itself (the production entry), not the
individual helpers: egress scrub before the durable queue, burst coalescing in
the inbound sink, dead-target scoping in the delivery pump, and the startup
fence that turns a crashed send into ``unknown_outcome`` instead of a resend.
"""

from __future__ import annotations

import pytest

from atlas.channels import ChannelManager
from atlas.channels.contract import Attachment, ChannelAdapter, MessageEvent, SendResult
from atlas.channels.delivery import DeliveryQueue, STATUS_UNKNOWN_OUTCOME

pytestmark = pytest.mark.unit

SECRET = "Bearer abcdefghijklmnopqrstuvwxyz0123456789"


class _RecordingAdapter(ChannelAdapter):
    name = "recording"

    def __init__(self, config=None, dispatcher=None) -> None:
        super().__init__(config or {}, dispatcher)
        self.sent: list[tuple[str, str, str]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict | None = None,
    ) -> SendResult:
        self.sent.append((chat_id, content, reply_to))
        return SendResult(ok=True, message_id=str(len(self.sent)))


class _ThreadAwareAdapter(_RecordingAdapter):
    """Thread A is gone; the sibling thread and the chat itself stay healthy."""

    async def send(self, chat_id, content, *, reply_to="", attachments=None, metadata=None):
        if reply_to == "thread-A":
            return SendResult(ok=False, error="message thread not found", retryable=True)
        return await super().send(chat_id, content, reply_to=reply_to)


def _event(event_id: str, text: str, **overrides) -> MessageEvent:
    payload = {
        "channel": "recording",
        "account": "acct",
        "event_id": event_id,
        "chat_id": "chat-1",
        "sender_id": "human-1",
        "text": text,
    }
    payload.update(overrides)
    return MessageEvent(**payload)


def _manager(tmp_path, dispatcher=None) -> ChannelManager:
    manager = ChannelManager(db_path=tmp_path / "channels.sqlite", dispatcher=dispatcher)
    manager.register_channel(
        "recording", lambda config, sink: _RecordingAdapter(config, sink)
    )
    manager.configs["recording"] = {"enabled": True}
    return manager


async def test_send_scrubs_egress_before_the_durable_queue(tmp_path):
    manager = _manager(tmp_path)
    adapter = _RecordingAdapter()
    manager.adapters["recording"] = adapter
    try:
        await manager.send("recording", "chat-1", f"key={SECRET}", reply_to="thread-A")
        pending = manager.delivery.list_pending()
        assert len(pending) == 1
        record = pending[0]
        assert "abcdefghijklmnopqrstuvwxyz0123456789" not in record.content
        assert record.content.startswith("key=")
        # The contract's reply target is mirrored so guards can scope a thread.
        assert record.metadata["thread_id"] == "thread-A"

        assert await manager.drain_delivery() == 1
        assert adapter.sent[0][1] == record.content
        assert "abcdefghijklmnopqrstuvwxyz0123456789" not in adapter.sent[0][1]
    finally:
        manager.close()


async def test_burst_merges_same_sender_while_the_chat_is_busy(tmp_path):
    delivered: list[MessageEvent] = []

    async def dispatcher(event: MessageEvent, agent_id: str | None) -> None:
        delivered.append(event)

    manager = _manager(tmp_path, dispatcher)
    manager._burst_gate.controller.debounce = 600.0
    manager._burst_gate.controller.hard_cap = 600.0
    sink = manager._event_sink()
    await manager.start()
    try:
        await sink(_event("e1", "hello"))
        await sink(_event("e2", "world"))
        await sink(_event("e3", "again"))
        # The idle first message keeps the immediate path; the busy follow-ups
        # are held and coalesced by the burst window.
        assert manager.ingress.pending_count() == 1

        assert await manager._burst_gate.flush_all() == 1
        assert manager.ingress.pending_count() == 2
        await manager._drain()

        assert [event.text for event in delivered] == ["hello", "world\nagain"]
        assert delivered[1].raw["_atlas_burst"]["merged_event_ids"] == ["e2", "e3"]
        assert delivered[1].raw["_atlas_burst"]["superseded_event_ids"] == ["e3"]
    finally:
        await manager.stop()
        manager.close()


async def test_slash_command_bypasses_the_burst_window_and_barriers_held_input(tmp_path):
    delivered: list[MessageEvent] = []

    async def dispatcher(event: MessageEvent, agent_id: str | None) -> None:
        delivered.append(event)

    manager = _manager(tmp_path, dispatcher)
    manager._burst_gate.controller.debounce = 600.0
    manager._burst_gate.controller.hard_cap = 600.0
    sink = manager._event_sink()
    await manager.start()
    try:
        await sink(_event("e1", "hello"))
        await sink(_event("e2", "world"))  # held while the chat is busy
        await sink(_event("c1", "/stop"))
        # The command flushes the held input before it, then enters the queue:
        # all three rows are durable and ordered, and the command never waited.
        assert manager.ingress.pending_count() == 3
        await manager._drain()
        assert [event.text for event in delivered] == ["hello", "world", "/stop"]
    finally:
        await manager.stop()
        manager.close()


async def test_dead_target_scope_is_thread_only(tmp_path):
    manager = _manager(tmp_path)
    adapter = _ThreadAwareAdapter()
    manager.adapters["recording"] = adapter
    try:
        await manager.send("recording", "chat-1", "one", reply_to="thread-A")
        await manager.send("recording", "chat-1", "two", reply_to="thread-B")
        assert await manager.drain_delivery() == 2

        dead = manager.delivery.list_by_status("dead_target")
        assert len(dead) == 1
        assert dead[0].reply_to == "thread-A"
        # The sibling thread was delivered normally.
        assert adapter.sent == [("chat-1", "two", "thread-B")]
        # Nothing is left to blindly retry for the dead thread.
        assert manager.delivery.list_pending() == []
    finally:
        manager.close()


async def test_startup_fences_a_fast_restart_send_without_resending(tmp_path):
    path = tmp_path / "channels.sqlite"
    crashed = DeliveryQueue(path, fence_stale_sending=True)
    key = crashed.enqueue("recording", "chat-1", "hello", now=100.0)
    assert len(crashed.claim_due(now=100.0)) == 1
    crashed.close()  # the process died mid-send, before settlement

    # A restart inside the lease window: ChannelManager.start() is the fence.
    manager = ChannelManager(db_path=path)
    try:
        await manager.start()
        await manager.stop()
        row = manager.delivery.get(key)
        assert row is not None
        assert row.status == STATUS_UNKNOWN_OUTCOME
        assert row.send_started_at == 100.0
        assert await manager.drain_delivery() == 0
        assert manager.delivery.get(key).status == STATUS_UNKNOWN_OUTCOME
    finally:
        manager.close()