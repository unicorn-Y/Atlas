"""HPACK-26: streaming lease roster, conflict semantics and immediate cancel.

The background task is a real ``asyncio.Task`` awaiting an ``asyncio.Event``;
"immediate" means the task reaches its ``finally`` within a short bounded
``asyncio.wait_for`` deadline — no sleep polling anywhere.
"""

from __future__ import annotations

import asyncio

import pytest

from atlas.voice.errors import VoiceError
from atlas.voice.protocol import Cancellation
from atlas.voice.stt_lease import (
    DEFAULT_LEASE_TTL_SECONDS,
    SttLeaseErrorCode,
    SttLeaseManager,
)

pytestmark = pytest.mark.unit


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _manager(*, ttl: float = 60.0, clock: FakeClock | None = None) -> SttLeaseManager:
    ids = iter(f"lease-{index}" for index in range(1, 100))
    return SttLeaseManager(
        ttl_seconds=ttl,
        clock=clock or FakeClock(),
        lease_id_factory=lambda: next(ids),
    )


def test_acquire_conflict_touch_release_and_generation() -> None:
    clock = FakeClock()
    manager = _manager(clock=clock)
    lease = manager.acquire("session-1", provider_id="fake-stream")
    assert (lease.lease_id, lease.session_id, lease.generation) == ("lease-1", "session-1", 1)
    assert lease.created_at == clock.value == lease.last_activity
    assert lease.provider_id == "fake-stream"
    assert lease.cancelled is False

    with pytest.raises(VoiceError) as conflict:
        manager.acquire("session-1")
    assert conflict.value.code is SttLeaseErrorCode.LEASE_CONFLICT
    assert conflict.value.status_code == 409
    assert "session-1" in conflict.value.message
    assert conflict.value.hint

    other = manager.acquire("session-2")
    assert other.lease_id == "lease-2" and other.generation == 1

    clock.advance(7.5)
    assert manager.touch("session-1", now=clock.value) is True
    assert lease.last_activity == clock.value
    assert manager.touch("missing-session") is False

    status = manager.status()
    assert status["total"] == 2
    assert status["active"] == 2
    assert status["ttl_seconds"] == 60.0
    by_session = {item["session_id"]: item for item in status["leases"]}
    assert by_session["session-1"]["idle_seconds"] == 0.0
    assert by_session["session-2"]["idle_seconds"] == 7.5
    assert by_session["session-2"]["has_task"] is False

    assert manager.release("session-1") is True
    assert manager.release("session-1") is False
    assert manager.get("session-1") is None
    assert manager.get("lease-2") is other

    # A released session may stream again; generation advances per acquire.
    again = manager.acquire("session-1")
    assert again.generation == 2
    assert manager.active_count == 2


def test_empty_session_id_is_rejected() -> None:
    manager = _manager()
    with pytest.raises(ValueError):
        manager.acquire("   ")


async def test_expire_idle_cancels_background_stream_within_deadline() -> None:
    clock = FakeClock()
    manager = _manager(ttl=30.0, clock=clock)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def background_stream() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(background_stream())
    await asyncio.wait_for(started.wait(), 1.0)  # the task is provably running
    cancellation = Cancellation()
    lease = manager.acquire("session-idle", cancellation=cancellation, task=task)
    assert manager.status()["active"] == 1
    assert manager.status()["leases"][0]["has_task"] is True

    clock.advance(10.0)
    assert manager.expire_idle() == []  # still inside the TTL window

    clock.advance(25.0)
    expired = manager.expire_idle()
    assert [item.lease_id for item in expired] == [lease.lease_id]
    assert lease.cancelled is True
    assert lease.reason
    assert cancellation.is_cancelled
    await asyncio.wait_for(stopped.wait(), 1.0)
    assert manager.status() == {"active": 0, "total": 0, "ttl_seconds": 30.0, "leases": []}


async def test_cancel_by_session_id_sets_token_and_stops_task() -> None:
    manager = _manager()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def background_stream() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(background_stream())
    await asyncio.wait_for(started.wait(), 1.0)
    cancellation = Cancellation()
    lease = manager.acquire("session-cancel", cancellation=cancellation, task=task)

    assert manager.cancel("session-cancel", "客户端停止。") is True
    assert lease.cancelled is True
    assert lease.reason == "客户端停止。"
    assert cancellation.is_cancelled and cancellation.reason == "客户端停止。"
    await asyncio.wait_for(stopped.wait(), 1.0)

    # Idempotent, and unknown ids are a plain False, never an exception.
    assert manager.cancel("session-cancel") is True
    assert manager.cancel("missing") is False
    assert manager.release(lease.lease_id) is True
    assert manager.release(lease.lease_id) is False
    assert manager.status()["total"] == 0


async def test_release_without_prior_cancel_still_stops_the_task() -> None:
    manager = _manager()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def background_stream() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(background_stream())
    await asyncio.wait_for(started.wait(), 1.0)
    lease = manager.acquire("session-release", cancellation=Cancellation(), task=task)

    assert manager.release(lease.lease_id) is True
    assert lease.cancelled is True
    await asyncio.wait_for(stopped.wait(), 1.0)
    assert manager.get(lease.lease_id) is None


def test_default_ttl_and_cancelled_lease_is_replaced_not_conflicting() -> None:
    manager = SttLeaseManager()  # production defaults
    assert manager.ttl_seconds == DEFAULT_LEASE_TTL_SECONDS
    first = manager.acquire("session-x", cancellation=Cancellation())
    manager.cancel(first.lease_id, "重连前取消")
    replacement = manager.acquire("session-x")
    assert replacement.lease_id != first.lease_id
    assert replacement.generation == first.generation + 1
    assert manager.get(first.lease_id) is None
    assert manager.status()["total"] == 1


def test_negative_ttl_is_rejected() -> None:
    with pytest.raises(ValueError):
        SttLeaseManager(ttl_seconds=-1)
