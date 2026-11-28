"""Durable inbox mutation semantics (list/edit/remove/reorder) and their HTTP surface."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import inbox_router as inbox_router_module
from atlas.api.app_services import AppServices
from atlas.api.inbox_router import router as inbox_router
from atlas.engine.kernel.inbox import (
    MAX_INBOX_CONTENT_CHARS,
    DurableInbox,
    InboxItemNotFoundError,
    InboxItemStartedError,
    InboxLaneMismatchError,
    InboxValidationError,
)
from atlas.engine.session_sync import read_session_events


def _seed(engine_home, conversation_id: str, *contents: str, lane: str = "next-step") -> list[str]:
    """Enqueue fixtures from an independent instance, as another process would."""

    async def scenario():
        inbox = DurableInbox(engine_home, conversation_id)
        return [await inbox.inject(text, lane=lane) for text in contents]

    return asyncio.run(scenario())


def _mark_started(engine_home, conversation_id: str, event_id: str, lane: str) -> None:
    async def scenario():
        inbox = DurableInbox(engine_home, conversation_id)
        await inbox.mark_started(event_id, lane=lane, run_id="fixture-run")

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Kernel semantics
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_list_items_has_stable_lane_order_and_read_only_filter(tmp_path):
    inbox = DurableInbox(tmp_path / "engine", "session-list")
    turn_a = await inbox.inject("turn a", lane="next-turn")
    step_a = await inbox.inject("step a", lane="next-step")
    turn_b = await inbox.inject("turn b", lane="next-turn")

    assert [item.event_id for item in await inbox.list_items()] == [turn_a, turn_b, step_a]
    assert [item.event_id for item in await inbox.list_items("next-turn")] == [turn_a, turn_b]
    assert [item.event_id for item in await inbox.list_items("next-step")] == [step_a]
    # Listing twice is a pure read: order and membership do not drift.
    assert [item.event_id for item in await inbox.list_items()] == [turn_a, turn_b, step_a]
    with pytest.raises(InboxValidationError):
        await inbox.list_items("later")  # type: ignore[arg-type]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_edit_trims_persists_once_and_restores(tmp_path):
    home = tmp_path / "engine"
    session = "session-edit"
    inbox = DurableInbox(home, session)
    event_id = await inbox.inject("  original  ", lane="next-step", request_id="edit-req")

    edited = await inbox.edit(event_id, "  updated text  ", lane="next-step")
    assert edited is not None
    assert edited.event_id == event_id
    assert edited.content == "updated text"
    assert (await inbox.peek("next-step")).content == "updated text"

    # Same content is a no-op and appends no second event.
    assert (await inbox.edit(event_id, "updated text")).content == "updated text"
    events = await asyncio.to_thread(read_session_events, home, session, after_seq=0, limit=100)
    edits = [event for event in events if event["event_type"] == "inbox.edited"]
    assert len(edits) == 1
    assert edits[0]["payload"]["event_id"] == event_id
    assert edits[0]["payload"]["content"] == "updated text"
    assert edits[0]["payload"]["previous_content"] == "original"
    assert edits[0]["payload"]["lane"] == "next-step"

    restored = DurableInbox(home, session)
    items = await restored.list_items("next-step")
    assert [(item.event_id, item.content) for item in items] == [(event_id, "updated text")]

    assert await inbox.edit("deadbeef", "anything") is None
    with pytest.raises(InboxValidationError):
        await inbox.edit(event_id, "   ")
    with pytest.raises(InboxValidationError):
        await inbox.edit(event_id, "x" * (MAX_INBOX_CONTENT_CHARS + 1))
    with pytest.raises(InboxValidationError):
        await inbox.edit("not a valid id", "x")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_edit_rebinds_request_receipt_to_the_current_payload(tmp_path):
    home = tmp_path / "engine"
    session = "session-edit-receipt"
    inbox = DurableInbox(home, session)
    event_id = await inbox.inject("before", lane="next-turn", request_id="req-edit")

    await inbox.edit(event_id, "after")
    duplicate, created = await inbox.inject_with_receipt(
        "after", lane="next-turn", request_id="req-edit",
    )
    assert duplicate == event_id
    assert created is False
    with pytest.raises(ValueError, match="different payload"):
        await inbox.inject("before", lane="next-turn", request_id="req-edit")

    # The durable dedup scan folds in the edit, so another process agrees.
    restored = DurableInbox(home, session)
    await restored.restore()
    assert await restored.inject(
        "after", lane="next-turn", request_id="req-edit",
    ) == event_id
    with pytest.raises(ValueError, match="different payload"):
        await restored.inject("before", lane="next-turn", request_id="req-edit")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_edit_rejects_started_items_and_cross_lane_requests(tmp_path):
    inbox = DurableInbox(tmp_path / "engine", "session-edit-guards")
    started = await inbox.inject("started", lane="next-step")
    assert await inbox.mark_started(started, lane="next-step", run_id="run-1") is True
    with pytest.raises(InboxItemStartedError):
        await inbox.edit(started, "changed", lane="next-step")

    other = await inbox.inject("other lane", lane="next-turn")
    with pytest.raises(InboxLaneMismatchError):
        await inbox.edit(other, "changed", lane="next-step")
    with pytest.raises(InboxLaneMismatchError):
        await inbox.remove(other, lane="next-step")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_remove_is_durable_and_never_resurrects_on_restore(tmp_path):
    home = tmp_path / "engine"
    session = "session-remove"
    inbox = DurableInbox(home, session)
    keep = await inbox.inject("keep", lane="next-step")
    gone = await inbox.inject("gone", lane="next-step", request_id="remove-req")

    assert await inbox.remove(gone, lane="next-step") is True
    assert [item.event_id for item in await inbox.list_items("next-step")] == [keep]
    assert await inbox.remove(gone, lane="next-step") is False

    events = await asyncio.to_thread(read_session_events, home, session, after_seq=0, limit=100)
    cancelled = [event for event in events if event["event_type"] == "inbox.cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["payload"]["event_id"] == gone
    assert cancelled[0]["payload"]["reason"] == "removed"

    restored = DurableInbox(home, session)
    await restored.restore()
    assert [item.event_id for item in await restored.list_items()] == [keep]
    # A receipt whose item was removed stays terminated instead of replaying.
    assert await restored.inject(
        "gone", lane="next-step", request_id="remove-req",
    ) == gone
    assert (await restored.peek("next-step")).event_id == keep

    started = await inbox.inject("started", lane="next-turn")
    assert await inbox.mark_started(started, lane="next-turn", run_id="run-2") is True
    with pytest.raises(InboxItemStartedError):
        await inbox.remove(started, lane="next-turn")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reorder_moves_inside_one_lane_and_restores_the_last_order(tmp_path):
    home = tmp_path / "engine"
    session = "session-reorder"
    inbox = DurableInbox(home, session)
    a = await inbox.inject("a", lane="next-step")
    b = await inbox.inject("b", lane="next-step")
    c = await inbox.inject("c", lane="next-step")
    other = await inbox.inject("x", lane="next-turn")

    assert [item.event_id for item in await inbox.reorder(c, before=a)] == [c, a, b]
    assert [item.event_id for item in await inbox.reorder(a, after=b)] == [c, b, a]
    assert [item.event_id for item in await inbox.list_items("next-turn")] == [other]

    events = await asyncio.to_thread(read_session_events, home, session, after_seq=0, limit=100)
    reorders = [event for event in events if event["event_type"] == "inbox.reordered"]
    assert len(reorders) == 2
    assert reorders[-1]["payload"]["ordered_ids"] == [c, b, a]
    assert reorders[-1]["payload"]["lane"] == "next-step"

    restored = DurableInbox(home, session)
    await restored.restore()
    assert [item.event_id for item in await restored.list_items("next-step")] == [c, b, a]
    # Re-applying over an unchanged log is idempotent.
    await restored.restore()
    assert [item.event_id for item in await restored.list_items("next-step")] == [c, b, a]

    replay = DurableInbox(home, session)
    await replay.restore()
    assert [item.event_id for item in await replay.list_items("next-step")] == [c, b, a]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reorder_rejects_invalid_anchors_lanes_and_started_items(tmp_path):
    inbox = DurableInbox(tmp_path / "engine", "session-reorder-guards")
    a = await inbox.inject("a", lane="next-step")
    b = await inbox.inject("b", lane="next-step")
    cross = await inbox.inject("cross", lane="next-turn")

    with pytest.raises(InboxValidationError):
        await inbox.reorder(a)
    with pytest.raises(InboxValidationError):
        await inbox.reorder(a, before=b, after=b)
    with pytest.raises(InboxValidationError):
        await inbox.reorder(a, before=a)
    with pytest.raises(InboxItemNotFoundError):
        await inbox.reorder(a, before="missinganchor")
    with pytest.raises(InboxItemNotFoundError):
        await inbox.reorder("deadbeef", before=a)
    with pytest.raises(InboxLaneMismatchError):
        await inbox.reorder(a, after=cross)
    with pytest.raises(InboxLaneMismatchError):
        await inbox.reorder(cross, after=a, lane="next-step")

    started = await inbox.inject("started", lane="next-step")
    assert await inbox.mark_started(started, lane="next-step", run_id="run-3") is True
    with pytest.raises(InboxItemStartedError):
        await inbox.reorder(started, before=a)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_applies_cross_process_mutations_incrementally(tmp_path):
    home = tmp_path / "engine"
    session = "session-cross-process"
    writer = DurableInbox(home, session)
    a = await writer.inject("a", lane="next-step")
    b = await writer.inject("b", lane="next-step")

    reader = DurableInbox(home, session)
    await reader.restore()
    assert {item.event_id for item in await reader.list_items()} == {a, b}

    await writer.edit(a, "a edited")
    await writer.remove(b)
    c = await writer.inject("c", lane="next-step")
    await writer.reorder(c, before=a)

    await reader.restore()
    assert [(item.event_id, item.content) for item in await reader.list_items()] == [
        (c, "c"), (a, "a edited"),
    ]
    await reader.restore()
    assert [(item.event_id, item.content) for item in await reader.list_items()] == [
        (c, "c"), (a, "a edited"),
    ]


# ---------------------------------------------------------------------------
# HTTP surface (bare FastAPI + AppServices fake)
# ---------------------------------------------------------------------------


class FakeRun:
    def __init__(self, conversation_id: str, status: str = "running") -> None:
        self.conversation_id = conversation_id
        self.status = status
        self.ephemeral = False
        self.inbox = None


class FakeRuntimeManager:
    def __init__(self) -> None:
        self.runs: dict[str, FakeRun] = {}


class ApiHarness:
    def __init__(self, client: TestClient, services: AppServices, engine_home) -> None:
        self.client = client
        self.services = services
        self.engine_home = engine_home


@pytest.fixture()
def api(tmp_path, monkeypatch):
    engine_home = tmp_path / "engine"
    monkeypatch.setattr(inbox_router_module, "_engine_home", lambda: engine_home)
    services = AppServices(runtime_mgr=FakeRuntimeManager())
    app = FastAPI()
    app.state.services = services
    app.include_router(inbox_router)
    return ApiHarness(TestClient(app), services, engine_home)


def _ids(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["event_id"] for item in response.json()["items"]]


def test_api_lists_items_and_validates_lane(api):
    conversation = "api-list"
    first, second = _seed(api.engine_home, conversation, "one", "two")

    assert _ids(api.client.get(f"/api/conversations/{conversation}/inbox")) == [first, second]
    assert _ids(api.client.get(
        f"/api/conversations/{conversation}/inbox", params={"lane": "next-step"},
    )) == [first, second]
    assert _ids(api.client.get(
        f"/api/conversations/{conversation}/inbox", params={"lane": "next-turn"},
    )) == []
    assert api.client.get(
        f"/api/conversations/{conversation}/inbox", params={"lane": "bogus"},
    ).status_code == 422


def test_api_edit_returns_item_and_maps_errors(api):
    conversation = "api-edit"
    event_id = _seed(api.engine_home, conversation, "original")[0]

    edited = api.client.put(
        f"/api/conversations/{conversation}/inbox/{event_id}",
        json={"content": "  changed  ", "lane": "next-step"},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["item"]["content"] == "changed"
    assert _ids(api.client.get(f"/api/conversations/{conversation}/inbox")) == [event_id]

    assert api.client.put(
        f"/api/conversations/{conversation}/inbox/deadbeef", json={"content": "x"},
    ).status_code == 404
    assert api.client.put(
        f"/api/conversations/{conversation}/inbox/{event_id}", json={"content": "   "},
    ).status_code == 422
    assert api.client.put(
        f"/api/conversations/{conversation}/inbox/{event_id}",
        json={"content": "x" * (MAX_INBOX_CONTENT_CHARS + 1)},
    ).status_code == 422
    assert api.client.put(
        f"/api/conversations/{conversation}/inbox/{event_id}",
        json={"content": "x", "lane": "next-turn"},
    ).status_code == 409

    started = _seed(api.engine_home, "api-edit-started", "started")[0]
    _mark_started(api.engine_home, "api-edit-started", started, "next-step")
    refused = api.client.put(
        f"/api/conversations/api-edit-started/inbox/{started}", json={"content": "x"},
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "inbox_item_started"


def test_api_delete_removes_item_and_maps_errors(api):
    conversation = "api-delete"
    first, second = _seed(api.engine_home, conversation, "one", "two")

    removed = api.client.delete(
        f"/api/conversations/{conversation}/inbox/{first}", params={"lane": "next-step"},
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] is True
    assert _ids(api.client.get(f"/api/conversations/{conversation}/inbox")) == [second]
    assert api.client.delete(
        f"/api/conversations/{conversation}/inbox/{first}", params={"lane": "next-step"},
    ).status_code == 404
    assert api.client.delete(
        f"/api/conversations/{conversation}/inbox/{second}", params={"lane": "bogus"},
    ).status_code == 422

    started = _seed(api.engine_home, "api-delete-started", "started")[0]
    _mark_started(api.engine_home, "api-delete-started", started, "next-step")
    assert api.client.delete(
        "/api/conversations/api-delete-started/inbox/" + started,
        params={"lane": "next-step"},
    ).status_code == 409


def test_api_reorder_returns_new_order_and_maps_errors(api):
    conversation = "api-reorder"
    a, b, c = _seed(api.engine_home, conversation, "a", "b", "c")
    cross = _seed(api.engine_home, conversation, "cross", lane="next-turn")[0]

    moved = api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder", json={"before": a},
    )
    assert moved.status_code == 200, moved.text
    assert [item["event_id"] for item in moved.json()["items"]] == [c, a, b]
    assert _ids(api.client.get(
        f"/api/conversations/{conversation}/inbox", params={"lane": "next-step"},
    )) == [c, a, b]

    assert api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder", json={},
    ).status_code == 422
    assert api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder",
        json={"before": a, "after": b},
    ).status_code == 422
    assert api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder", json={"before": c},
    ).status_code == 422
    assert api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder",
        json={"before": "missinganchor"},
    ).status_code == 404
    assert api.client.post(
        f"/api/conversations/{conversation}/inbox/{c}/reorder", json={"after": cross},
    ).status_code == 409

    started = _seed(api.engine_home, "api-reorder-started", "started")[0]
    _mark_started(api.engine_home, "api-reorder-started", started, "next-step")
    assert api.client.post(
        "/api/conversations/api-reorder-started/inbox/" + started + "/reorder",
        json={"before": "deadbeef"},
    ).status_code == 409


def test_api_reuses_an_active_run_inbox_and_does_not_attach_to_terminal_runs(api):
    conversation = "api-run"
    event_id = _seed(api.engine_home, conversation, "original")[0]
    run = FakeRun(conversation)
    api.services.runtime_mgr.runs["run-active"] = run

    assert _ids(api.client.get(f"/api/conversations/{conversation}/inbox")) == [event_id]
    assert isinstance(run.inbox, DurableInbox)
    assert run.inbox.session_id == conversation

    edited = api.client.put(
        f"/api/conversations/{conversation}/inbox/{event_id}", json={"content": "shared"},
    )
    assert edited.status_code == 200, edited.text
    # The live run's kernel snapshot sees the edit without another restore.
    assert [item.content for item in run.inbox._pending["next-step"]] == ["shared"]

    terminal = FakeRun("api-run-terminal", status="completed")
    api.services.runtime_mgr.runs["run-terminal"] = terminal
    terminal_event = _seed(api.engine_home, "api-run-terminal", "queued")[0]
    assert _ids(api.client.get("/api/conversations/api-run-terminal/inbox")) == [terminal_event]
    # A terminal run is not an owner: the router used a standalone instance.
    assert terminal.inbox is None
