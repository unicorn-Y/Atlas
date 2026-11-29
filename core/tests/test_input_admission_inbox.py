"""Input admission: guide vs queue, auto-drain gate, held disposition, promotion, edit locks."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import inbox_router as inbox_router_module
from atlas.api.app_services import AppServices
from atlas.api.inbox_router import router as inbox_router
from atlas.engine.kernel.inbox import (
    DurableInbox,
    InboxEditLockedError,
    InboxValidationError,
    evaluate_auto_drain,
)
from atlas.engine.kernel.agent_loop.inbox_batch import claim_inbox_boundary

pytestmark = pytest.mark.unit


def _run(scenario):
    return asyncio.run(scenario())


def test_admit_maps_guide_to_next_step_and_queue_to_next_turn(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-admit")
        guide, guide_created = await inbox.admit(
            "steer now", mode="guide", request_id="guide-req",
        )
        queued, queued_created = await inbox.admit(
            "wait for turn", mode="queue", request_id="queue-req",
        )
        assert guide_created is True and queued_created is True
        assert guide.lane == "next-step"
        assert queued.lane == "next-turn"

        duplicate, created = await inbox.admit(
            "steer now", mode="guide", request_id="guide-req",
        )
        assert duplicate.event_id == guide.event_id
        assert created is False
        with pytest.raises(ValueError, match="different payload"):
            await inbox.admit("changed", mode="queue", request_id="guide-req")
        with pytest.raises(InboxValidationError):
            await inbox.admit("x", mode="later")  # type: ignore[arg-type]

        restored = DurableInbox(tmp_path / "engine", "session-admit")
        assert (await restored.peek("next-step")).event_id == guide.event_id
        assert (await restored.peek("next-turn")).event_id == queued.event_id

    _run(scenario)


def test_auto_drain_gate_is_pure_and_reports_every_denial():
    assert evaluate_auto_drain(
        auto_drain=True, item_count=2, busy=False, edit_locked=False,
        target_state=None,
    ).allowed
    assert evaluate_auto_drain(
        auto_drain=True, item_count=2, busy=False, edit_locked=False,
        target_state="complete",
    ).allowed
    assert evaluate_auto_drain(
        auto_drain=False, item_count=2, busy=False, edit_locked=False,
        target_state=None,
    ).reason == "paused"
    assert evaluate_auto_drain(
        auto_drain=True, item_count=0, busy=False, edit_locked=False,
        target_state=None,
    ).reason == "empty"
    assert evaluate_auto_drain(
        auto_drain=True, item_count=2, busy=True, edit_locked=False,
        target_state=None,
    ).reason == "busy"
    assert evaluate_auto_drain(
        auto_drain=True, item_count=2, busy=False, edit_locked=True,
        target_state=None,
    ).reason == "edit_locked"
    assert evaluate_auto_drain(
        auto_drain=True, item_count=2, busy=False, edit_locked=False,
        target_state="running",
    ).reason == "target_busy"


def test_queue_state_is_durable_and_resume_clears_pause_reason(tmp_path):
    async def scenario():
        home = tmp_path / "engine"
        inbox = DurableInbox(home, "session-state")
        state = await inbox.set_queue_state(auto_drain=False, pause_reason="stopped")
        assert state.auto_drain is False
        assert state.pause_reason == "stopped"
        assert state.seq > 0

        restored = DurableInbox(home, "session-state")
        restored_state = await restored.queue_state()
        assert restored_state.auto_drain is False
        assert restored_state.pause_reason == "stopped"
        assert restored_state.seq == state.seq

        resumed = await restored.resume_queue()
        assert resumed.auto_drain is True
        assert resumed.pause_reason is None
        again = DurableInbox(home, "session-state")
        assert (await again.queue_state()).auto_drain is True
        with pytest.raises(InboxValidationError):
            await again.hold_queue("because")  # type: ignore[arg-type]

    _run(scenario)


def test_held_queue_disposition_keep_vs_clear(tmp_path):
    async def scenario():
        home = tmp_path / "engine"
        inbox = DurableInbox(home, "session-held")
        first = await inbox.inject("first", lane="next-turn")
        second = await inbox.inject("second", lane="next-turn")
        guide = await inbox.inject("guide", lane="next-step")
        assert await inbox.mark_started(first, lane="next-turn", run_id="run-1") is True

        kept = await inbox.disposition_held(action="keep", pause_reason="stopped")
        assert kept["cleared"] == []
        assert kept["state"]["pauseReason"] == "stopped"
        assert set(kept["remaining"]) == {first, second, guide}

        await inbox.resume_queue()
        cleared = await inbox.disposition_held(action="clear", pause_reason="stopped")
        assert set(cleared["cleared"]) == {second, guide}
        assert cleared["remaining"] == [first]
        assert (await inbox.queue_state()).auto_drain is False

        restored = DurableInbox(home, "session-held")
        assert [item.event_id for item in await restored.list_items()] == [first]
        assert (await restored.queue_state()).pause_reason == "stopped"

    _run(scenario)


def test_promotion_orders_guides_before_one_queued_turn_and_respects_gate(tmp_path):
    async def scenario():
        home = tmp_path / "engine"
        inbox = DurableInbox(home, "session-promote")
        guide_a = await inbox.inject("guide a", lane="next-step")
        guide_b = await inbox.inject("guide b", lane="next-step")
        turn_a = await inbox.inject("turn a", lane="next-turn")
        turn_b = await inbox.inject("turn b", lane="next-turn")

        plan = await inbox.promotion_plan(target="next-turn")
        assert plan.ready
        assert [item.event_id for item in plan.items] == [guide_a, guide_b, turn_a]

        await inbox.hold_queue("manual")
        paused = await inbox.promotion_plan(target="next-turn")
        assert paused.ready is False and paused.reason == "paused"
        await inbox.resume_queue()
        busy = await inbox.promotion_plan(target="next-turn", busy=True)
        assert busy.reason == "busy"
        target = await inbox.promotion_plan(target="next-turn", target_state="running")
        assert target.reason == "target_busy"

        claimed = await inbox.promote(target="next-turn", run_id="run-7")
        assert claimed.ready
        assert [item.event_id for item in claimed.items] == [guide_a, guide_b, turn_a]
        assert all(item.started_run_id == "run-7" for item in claimed.items)

        remainder = await inbox.promotion_plan(target="next-turn")
        assert [item.event_id for item in remainder.items] == [turn_b]
        restored = DurableInbox(home, "session-promote")
        started = [item for item in await restored.list_items() if item.started_run_id == "run-7"]
        assert {item.event_id for item in started} == {guide_a, guide_b, turn_a}

    _run(scenario)


def test_edit_lock_blocks_promotion_and_only_owner_releases(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-edit-lock")
        item = await inbox.inject("edit me", lane="next-turn")
        lease = await inbox.begin_edit(item, owner="editor-a", ttl_seconds=60)
        assert lease["owner"] == "editor-a"

        blocked = await inbox.promotion_plan(target="next-turn")
        assert blocked.ready is False and blocked.reason == "edit_locked"
        with pytest.raises(InboxEditLockedError):
            await inbox.begin_edit(item, owner="editor-b", ttl_seconds=60)
        with pytest.raises(InboxEditLockedError):
            await inbox.end_edit(item, owner="editor-b")

        assert await inbox.end_edit(item, owner="editor-a") is True
        assert (await inbox.promotion_plan(target="next-turn")).ready

    _run(scenario)


def test_inbox_router_admission_state_promotion_and_edit_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox_router_module, "_engine_home", lambda: tmp_path / "engine")
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(inbox_router)
    client = TestClient(app)

    admitted = client.post(
        "/api/conversations/conv-router/inbox/admit",
        json={"content": "queued text", "mode": "queue", "requestId": "req-1"},
    )
    assert admitted.status_code == 200, admitted.text
    item = admitted.json()["item"]
    assert item["lane"] == "next-turn"
    assert admitted.json()["created"] is True

    state = client.put(
        "/api/conversations/conv-router/inbox/state",
        json={"autoDrain": False, "pauseReason": "stopped"},
    )
    assert state.status_code == 200
    assert state.json()["state"]["autoDrain"] is False
    assert state.json()["gate"]["reason"] == "paused"

    blocked = client.post(
        "/api/conversations/conv-router/inbox/promote",
        json={"runId": "run-router"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["reason"] == "paused"

    resumed = client.put(
        "/api/conversations/conv-router/inbox/state",
        json={"autoDrain": True},
    )
    assert resumed.json()["state"]["pauseReason"] is None

    lock = client.post(
        f"/api/conversations/conv-router/inbox/{item['event_id']}/edit-lock",
        json={"owner": "editor-1", "ttlSeconds": 60},
    )
    assert lock.status_code == 200
    locked = client.post(
        "/api/conversations/conv-router/inbox/promote",
        json={"runId": "run-router"},
    )
    assert locked.status_code == 409
    assert locked.json()["detail"]["reason"] == "edit_locked"

    released = client.delete(
        f"/api/conversations/conv-router/inbox/{item['event_id']}/edit-lock",
        params={"owner": "editor-1"},
    )
    assert released.status_code == 200 and released.json()["released"] is True

    promoted = client.post(
        "/api/conversations/conv-router/inbox/promote",
        json={"runId": "run-router"},
    )
    assert promoted.status_code == 200, promoted.text
    assert [entry["event_id"] for entry in promoted.json()["items"]] == [item["event_id"]]


def test_boundary_claim_honors_pause_and_edit_leases(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-boundary")
        queued = await inbox.inject("queued backlog", lane="next-turn")
        guide = await inbox.inject("steer now", lane="next-step")

        await inbox.set_queue_state(auto_drain=False, pause_reason="stopped")
        claimed = await claim_inbox_boundary(
            inbox, run_id="run-1", target="next-turn",
        )
        # A paused queue holds the next-turn backlog; the guide still steers.
        assert [item.event_id for item in claimed] == [guide]

        await inbox.resume_queue()
        await inbox.begin_edit(queued, owner="editor-a", ttl_seconds=60)
        blocked = await claim_inbox_boundary(inbox, run_id="run-2", target="next-turn")
        assert [item.event_id for item in blocked] == []
        assert await inbox.end_edit(queued, owner="editor-a") is True

        allowed = await claim_inbox_boundary(inbox, run_id="run-3", target="next-turn")
        assert [item.event_id for item in allowed] == [queued]
        # The durable start claim now belongs to run-3 and cannot be replayed.
        assert (await claim_inbox_boundary(
            inbox, run_id="run-4", target="next-turn",
        )) == ()

    _run(scenario)


def test_two_concurrent_drainers_claim_one_item_once(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-race")
        item = await inbox.inject("one prompt", lane="next-turn")

        first, second = await asyncio.gather(
            claim_inbox_boundary(inbox, run_id="drainer-a", target="next-turn"),
            claim_inbox_boundary(inbox, run_id="drainer-b", target="next-turn"),
        )
        winners = [batch for batch in (first, second) if batch]
        assert len(winners) == 1
        assert [entry.event_id for entry in winners[0]] == [item]
        # The loser observed no claim, so it cannot append the same message.
        assert [entry.event_id for batch in (first, second) for entry in batch] == [item]

    _run(scenario)


def test_stop_disposition_keeps_or_clears_only_unstarted_items(tmp_path):
    async def scenario():
        inbox = DurableInbox(tmp_path / "engine", "session-disposition")
        first = await inbox.inject("first", lane="next-turn")
        second = await inbox.inject("second", lane="next-turn")
        await inbox.mark_started(second, lane="next-turn", run_id="worker")

        kept = await inbox.disposition_held(action="keep", pause_reason="stopped")
        assert kept["cleared"] == []
        assert set(kept["remaining"]) == {first, second}
        assert kept["state"]["autoDrain"] is False

        cleared = await inbox.disposition_held(action="clear", pause_reason="stopped")
        assert cleared["cleared"] == [first]
        assert cleared["remaining"] == [second]

    _run(scenario)
