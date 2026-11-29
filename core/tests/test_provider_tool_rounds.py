"""SUP-G04: provider-executed builtin tool rounds.

Covers the model contract, the stream chunk recognizer, ordered persistence /
cold replay, and the model-call integration including cancellation settlement.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atlas.engine.kernel.model_call import complete_stream
from atlas.engine.kernel.tool_finalize import finalize_view
from atlas.models.provider_tool_rounds import (
    EVENT_INTERRUPTED,
    EVENT_RESULT,
    EVENT_SCHEDULED,
    EVENT_STARTED,
    STATUS_INTERRUPTED,
    STATUS_RESULT,
    STATUS_SCHEDULED,
    STATUS_STARTED,
    ProviderToolRoundTracker,
    ordered_round_parts,
    provider_tool_events_from_chunk,
    rounds_from_session_events,
    suppress_provider_rendered_text,
)

pytestmark = pytest.mark.unit


def _chunk(text: str, *, finish_reason: str | None = None) -> dict:
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


def _provider_chunk(*events: dict) -> dict:
    return {"provider_tool_events": list(events)}


def _route() -> SimpleNamespace:
    return SimpleNamespace(
        provider="anthropic", wire_model="test", model="test", key="",
        base_url="http://provider.invalid", api_mode="chat_completions",
        model_id="test", capabilities={},
    )


def _agent(stream) -> SimpleNamespace:
    return SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(return_value=_route()),
        stream=lambda *_args, **_kwargs: iter(stream),
    ))


# --------------------------------------------------------------------------- #
# Normal round order + providerExecuted passthrough
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_complete_stream_emits_scheduled_started_result_in_order():
    events: list[dict] = []
    result = await complete_stream(
        _agent([
            _provider_chunk({
                "event": "scheduled", "id": "srvtoolu_1", "name": "web_search",
                "provider": "anthropic",
            }),
            _provider_chunk({
                "event": "delta", "id": "srvtoolu_1",
                "arguments": '{"query":',
            }),
            _provider_chunk({
                "event": "started", "id": "srvtoolu_1", "name": "web_search",
                "arguments": '{"query": "atlas"}',
            }),
            _provider_chunk({
                "event": "result", "id": "srvtoolu_1", "name": "web_search",
                "result": [{"title": "Atlas", "url": "https://example.test"}],
                "usage": {"output_tokens": 12},
            }),
            _chunk("done", finish_reason="stop"),
        ]),
        "test", [{"role": "user", "content": "search"}], [],
        on_event=events.append,
    )

    round_events = [e for e in events if e["type"] == "provider_tool_round"]
    assert [e["phase"] for e in round_events] == [
        STATUS_SCHEDULED, STATUS_STARTED, STATUS_RESULT,
    ]
    assert [e["round"]["status"] for e in round_events] == [
        STATUS_SCHEDULED, STATUS_STARTED, STATUS_RESULT,
    ]
    # Every transition is the same round, in a stable order.
    assert {e["round"]["round_id"] for e in round_events} == {
        round_events[0]["round"]["round_id"],
    }
    assert [e["round"]["order"] for e in round_events] == [0, 0, 0]

    assert len(result.provider_tool_rounds) == 1
    part = result.provider_tool_rounds[0]
    assert part["status"] == STATUS_RESULT
    assert part["tool"] == "web_search"
    assert part["provider"] == "anthropic"
    assert part["providerExecuted"] is True
    assert part["provider_executed"] is True
    assert part["usage"] == {"output_tokens": 12}
    assert part["result"]

    # Existing timeline card events: Scheduled -> Started -> Result.  The
    # kernel mirrors each canonical round event onto this existing shape.
    ui_types = [e["ui_event"]["type"] for e in round_events]
    assert ui_types == ["tool_preparing", "tool_call", "tool_result"]
    result_card = round_events[-1]["ui_event"]
    assert result_card["data"]["state"] == "completed"
    assert result_card["data"]["providerExecuted"] is True


@pytest.mark.asyncio
async def test_provider_round_only_response_is_not_treated_as_empty():
    result = await complete_stream(
        _agent([
            _provider_chunk({
                "event": "scheduled", "id": "srv-only", "name": "web_search",
                "provider": "anthropic",
            }),
            _provider_chunk({
                "event": "result", "id": "srv-only", "name": "web_search",
                "result": [{"title": "Atlas"}], "provider": "anthropic",
            }),
            _chunk("", finish_reason="stop"),
        ]),
        "test", [{"role": "user", "content": "search"}], [],
        on_event=lambda event: None,
    )
    assert result.text == ""
    assert len(result.provider_tool_rounds) == 1
    assert result.provider_tool_rounds[0]["status"] == STATUS_RESULT


@pytest.mark.asyncio
async def test_provider_executed_metadata_survives_cold_replay():
    tracker = ProviderToolRoundTracker(provider="anthropic", attempt_id="attempt-1")
    for event in (
        {"event": "scheduled", "id": "srv-a", "name": "web_search"},
        {"event": "started", "id": "srv-a", "name": "web_search", "arguments": '{"q":"a"}'},
        {"event": "result", "id": "srv-a", "name": "web_search", "result": "A"},
    ):
        tracker.observe(event)

    persisted = tracker.parts()
    assert persisted[0]["providerExecuted"] is True

    rows = [{
        "seq": 1, "event_type": "provider_tool_round",
        "payload": {"run_id": "run-1", "part": persisted[-1]},
    }]
    replay = rounds_from_session_events(rows)
    assert len(replay) == 1
    assert replay[0]["round_id"] == persisted[0]["round_id"]
    assert replay[0]["status"] == STATUS_RESULT
    assert replay[0]["providerExecuted"] is True
    assert replay[0]["provider_executed"] is True


def test_ordered_round_parts_sorts_and_merges_snapshots():
    scheduled_a = {
        "type": "provider_tool_round", "round_id": "b", "order": 1,
        "provider": "anthropic", "tool": "web_search", "status": STATUS_SCHEDULED,
        "args": "", "result": "", "providerExecuted": True,
    }
    result_a = {**scheduled_a, "status": STATUS_RESULT, "result": "second"}
    scheduled_b = {
        "type": "provider_tool_round", "round_id": "a", "order": 0,
        "provider": "anthropic", "tool": "web_search", "status": STATUS_SCHEDULED,
        "args": "q", "result": "", "providerExecuted": True,
    }
    result_b = {**scheduled_b, "status": STATUS_RESULT, "result": "first"}

    # Persisted out of order and with intermediate snapshots: replay must
    # collapse by round id and restore provider order.
    replay = ordered_round_parts([result_a, scheduled_a, result_b, scheduled_b])
    assert [part["round_id"] for part in replay] == ["a", "b"]
    assert [part["status"] for part in replay] == [STATUS_RESULT, STATUS_RESULT]
    assert [part["result"] for part in replay] == ["first", "second"]


# --------------------------------------------------------------------------- #
# Interrupted settlement
# --------------------------------------------------------------------------- #
def test_interrupted_round_settles_once_and_stays_terminal():
    tracker = ProviderToolRoundTracker(provider="anthropic")
    tracker.observe({"event": "scheduled", "id": "srv-x", "name": "web_search"})
    tracker.observe({"event": "started", "id": "srv-x", "name": "web_search"})

    settled = tracker.settle_interrupted("cancelled")
    assert len(settled) == 1
    assert settled[0].status == STATUS_INTERRUPTED
    assert settled[0].round.reason == "cancelled"
    assert settled[0].round.result_summary == "cancelled"
    assert settled[0].round.as_part()["providerExecuted"] is True
    # A second settlement (e.g. cancel racing failure) never replays the event.
    assert tracker.settle_interrupted("cancelled") == []
    # A late provider result cannot resurrect a settled round.
    assert tracker.observe({
        "event": "result", "id": "srv-x", "name": "web_search", "result": "late",
    }) == []
    assert tracker.parts()[0]["status"] == STATUS_INTERRUPTED


@pytest.mark.asyncio
async def test_cancelled_model_stream_settles_open_round_and_does_not_lose_it():
    def cancelled_stream():
        yield _provider_chunk({
            "event": "scheduled", "id": "srv-cancel", "name": "web_search",
            "provider": "anthropic",
        })
        yield _provider_chunk({
            "event": "started", "id": "srv-cancel", "name": "web_search",
            "arguments": '{"query": "x"}',
        })
        raise asyncio.CancelledError

    events: list[dict] = []
    with pytest.raises(asyncio.CancelledError):
        await complete_stream(
            _agent(cancelled_stream()),
            "test", [{"role": "user", "content": "search"}], [],
            on_event=events.append,
        )

    round_events = [e for e in events if e["type"] == "provider_tool_round"]
    assert [e["phase"] for e in round_events] == [
        STATUS_SCHEDULED, STATUS_STARTED, STATUS_INTERRUPTED,
    ]
    final = round_events[-1]
    assert final["round"]["status"] == STATUS_INTERRUPTED
    assert final["round"]["providerExecuted"] is True
    assert final["ui_event"]["type"] == "tool_result"
    assert final["ui_event"]["data"]["state"] == "cancelled"


# --------------------------------------------------------------------------- #
# No builtin tool => safe no-op
# --------------------------------------------------------------------------- #
def test_ordinary_tool_calls_are_not_provider_rounds():
    chunk = {"choices": [{"delta": {"tool_calls": [{
        "index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": "{}"},
    }]}}]}
    assert provider_tool_events_from_chunk(chunk) == []

    tracker = ProviderToolRoundTracker(provider="openai")
    assert tracker.observe({}) == []
    assert tracker.parts() == []


@pytest.mark.asyncio
async def test_model_call_without_provider_tools_yields_no_rounds():
    events: list[dict] = []
    result = await complete_stream(
        _agent([_chunk("plain answer", finish_reason="stop")]),
        "test", [{"role": "user", "content": "hi"}], [],
        on_event=events.append,
    )
    assert result.provider_tool_rounds == []
    assert [e for e in events if e["type"] == "provider_tool_round"] == []


def test_anthropic_stream_surfaces_provider_round_events(monkeypatch):
    import json as json_module

    import atlas.models.router as router_module

    class _Response:
        headers = {"content-type": "text/event-stream"}
        status_code = 200

        def __init__(self, lines):
            self._lines = lines

        def iter_lines(self):
            return iter(self._lines)

        def close(self):
            return None

    class _Client:
        def open_stream(self, url, headers=None, json=None):
            events = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
                {"type": "content_block_start", "index": 0, "content_block": {
                    "type": "server_tool_use", "id": "srv-1",
                    "name": "web_search", "input": {},
                }},
                {"type": "content_block_delta", "index": 0, "delta": {
                    "type": "input_json_delta", "partial_json": '{"query": "atlas"}',
                }},
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1, "content_block": {
                    "type": "web_search_tool_result", "tool_use_id": "srv-1",
                    "content": [{"title": "Atlas"}],
                }},
                {"type": "content_block_stop", "index": 1},
                {"type": "content_block_start", "index": 2, "content_block": {
                    "type": "text", "text": "",
                }},
                {"type": "content_block_delta", "index": 2, "delta": {
                    "type": "text_delta", "text": "done",
                }},
                {"type": "content_block_stop", "index": 2},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                 "usage": {"output_tokens": 4}},
            ]
            return _Response([f"data: {json_module.dumps(event)}" for event in events])

    class _Context:
        def __enter__(self):
            return _Client()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(router_module, "_client", lambda *_a, **_k: _Context())
    route = SimpleNamespace(
        provider="anthropic", wire_model="test", model="test", model_id="test",
        key="key", base_url="http://provider.invalid", api_mode="anthropic_messages",
        capabilities={}, purpose="conversation", extra_headers=None,
        credential_pool=None, organization=None,
    )
    chunks = list(router_module._stream_completion(
        route, [{"role": "user", "content": "hi"}], {},
        SimpleNamespace(), allow_transport_retries=False,
    ))
    provider_events = [
        event
        for chunk in chunks
        for event in (chunk.get("provider_tool_events") or [])
    ]
    assert [event["event"] for event in provider_events] == [
        "scheduled", "delta", "started", "result",
    ]
    assert provider_events[0]["id"] == "srv-1"
    assert provider_events[-1]["result"] == [{"title": "Atlas"}]

    # Feed the exact router output through the kernel-side tracker.
    tracker = ProviderToolRoundTracker(provider="anthropic")
    for event in provider_events:
        tracker.observe(event)
    parts = tracker.parts()
    assert len(parts) == 1
    assert parts[0]["status"] == STATUS_RESULT
    assert parts[0]["providerExecuted"] is True
    assert parts[0]["args"] == '{"query": "atlas"}'


def test_provider_tool_events_from_chunk_recognizes_server_tool_blocks():
    events = provider_tool_events_from_chunk({"choices": [{"delta": {"content": [
        {"type": "server_tool_use", "id": "srv-1", "name": "web_search",
         "input": {"query": "atlas"}},
        {"type": "web_search_tool_result", "tool_use_id": "srv-1",
         "content": [{"title": "Atlas"}]},
    ]}}]})
    assert [event["event"] for event in events] == ["started", "result"]
    assert events[0]["id"] == "srv-1"
    assert events[1]["result"] == [{"title": "Atlas"}]


def test_rendered_call_and_summary_copies_are_dropped_for_native_mcp_round():
    blocks = [
        {"type": "text", "text": "**🌐 正在读取网页…**"},
        {"type": "mcp_tool_use", "id": "srv-1", "name": "webReader",
         "input": {"url": "https://example.test"}},
        {"type": "mcp_tool_result", "tool_use_id": "srv-1",
         "content": [{"type": "text", "text": "page body"}]},
        {"type": "text",
         "text": "**Output:**\n**webReader_result_summary:** 已读取 1 个网页"},
        {"type": "text", "text": "总结完成。"},
    ]
    kept = suppress_provider_rendered_text(blocks)
    assert [block["type"] for block in kept] == [
        "mcp_tool_use", "mcp_tool_result", "text",
    ]
    assert kept[-1]["text"] == "总结完成。"
    # The caller's blocks are untouched.
    assert blocks[0]["type"] == "text"


def test_rendered_legacy_result_copy_between_call_and_bare_result_is_dropped():
    blocks = [
        {"type": "text", "text": "**🌐 正在分析图片**"},
        {"type": "server_tool_use", "id": "srv-2", "name": "analyze_image",
         "input": {"url": "https://example.test/a.png"}},
        {"type": "text", "text": "**Output:** 图片里有一只猫。"},
        {"type": "tool_result", "tool_use_id": "srv-2",
         "content": [{"type": "text", "text": "cat"}]},
        {"type": "text", "text": "完成。"},
    ]
    kept = suppress_provider_rendered_text(blocks)
    assert [block["type"] for block in kept] == [
        "server_tool_use", "tool_result", "text",
    ]


def test_model_answer_that_starts_with_output_is_not_suppressed():
    blocks = [
        {"type": "mcp_tool_use", "id": "srv-3", "name": "analyze_image", "input": {}},
        {"type": "mcp_tool_result", "tool_use_id": "srv-3", "content": [{"type": "text", "text": "ok"}]},
        {"type": "text", "text": "**Output:** 这是我自己的回答，不是工具摘要。"},
        {"type": "text", "text": "第二段。"},
    ]
    kept = suppress_provider_rendered_text(blocks)
    assert [block["type"] for block in kept] == [
        "mcp_tool_use", "mcp_tool_result", "text", "text",
    ]


def test_local_tool_result_is_not_mistaken_for_a_provider_result():
    blocks = [
        {"type": "tool_use", "id": "local-1", "name": "read_file",
         "input": {"path": "a.txt"}},
        {"type": "tool_result", "tool_use_id": "local-1", "content": "file body"},
        {"type": "text", "text": "**Output:** 已读取文件。"},
    ]
    kept = suppress_provider_rendered_text(blocks)
    assert [block["type"] for block in kept] == ["tool_use", "tool_result", "text"]


def test_event_type_constants_match_round_status():
    from atlas.models.provider_tool_rounds import ProviderToolRound

    round_ = ProviderToolRound(round_id="r", provider="p", tool="t")
    assert round_.as_event()["type"] == EVENT_SCHEDULED
    round_.status = STATUS_STARTED
    assert round_.as_event()["type"] == EVENT_STARTED
    round_.status = STATUS_RESULT
    assert round_.as_event()["type"] == EVENT_RESULT
    round_.status = STATUS_INTERRUPTED
    assert round_.as_event()["type"] == EVENT_INTERRUPTED


def test_finalizer_view_carries_provider_executed_metadata():
    view = finalize_view(
        {"state": "completed", "providerExecuted": True},
        name="web_search", arguments={"query": "atlas"},
    )
    assert view.provider_executed is True
    assert view.name == "web_search"


def test_glm_builtin_tool_names_map_to_named_cards():
    from atlas.models.provider_tool_rounds import (
        ProviderStreamDeduper,
        canonical_provider_tool_name,
        provider_tool_display_name,
    )

    assert canonical_provider_tool_name("webreader", "server_tool_use") == "webReader"
    assert canonical_provider_tool_name("analyze-image", "server_tool_use") == "analyze_image"
    assert canonical_provider_tool_name("", "server_tool_use") == "server_tool_use"
    assert provider_tool_display_name("webReader") == "网页阅读"
    assert provider_tool_display_name("analyze_image") == "图像分析"

    tracker = ProviderToolRoundTracker(provider="zai")
    transitions = tracker.observe({
        "event": "started", "id": "call-1", "name": "webReader",
        "block_type": "server_tool_use", "provider": "zai",
    })
    part = transitions[0].round.as_part()
    assert part["tool"] == "webReader"
    assert part["display_name"] == "网页阅读"
    assert part["card_title"] == "网页阅读"


def test_glm_result_block_recovers_the_call_name():
    from atlas.models import router as model_router

    events = model_router._provider_tool_events_from_anthropic_blocks([
        {"type": "server_tool_use", "id": "srv-1", "name": "webReader",
         "input": {"url": "https://example.invalid"}},
        {"type": "web_search_tool_result", "tool_use_id": "srv-1",
         "content": [{"type": "text", "text": "page body"}]},
    ], provider="zai")
    assert [event["event"] for event in events] == ["started", "result"]
    assert events[1]["name"] == "webReader"


def test_stream_deduper_drops_a_confirmed_rendered_call_header():
    from atlas.models.provider_tool_rounds import ProviderStreamDeduper

    deduper = ProviderStreamDeduper(provider="zai")
    assert deduper.push_text("**🌐 正在读取网页") == []
    assert deduper.text_boundary() == []  # held until the round confirms
    pieces, suppressed = deduper.observe_provider_event({
        "event": "scheduled", "id": "srv-1", "name": "webReader",
        "block_type": "server_tool_use", "provider": "zai",
    })
    assert pieces == [] and suppressed is True
    # Everything remaining in the rendered copy is dropped until the block ends.
    assert deduper.push_text("…") == []
    assert deduper.text_boundary() == []
    assert deduper.finish() == []


def test_stream_deduper_releases_normal_text_and_unconfirmed_bold_text():
    from atlas.models.provider_tool_rounds import ProviderStreamDeduper

    deduper = ProviderStreamDeduper()
    assert deduper.push_text("plain answer") == ["plain answer"]
    assert deduper.push_text(
        "**This is a normal bold answer that is quite long.**"
    ) == ["**This is a normal bold answer that is quite long.**"]

    held = ProviderStreamDeduper()
    assert held.push_text("**bold**") == []
    assert held.text_boundary() == []
    assert held.push_text(" next text") == ["**bold**", " next text"]


def test_stream_deduper_drops_summary_copy_only_for_the_paired_tool():
    from atlas.models.provider_tool_rounds import ProviderStreamDeduper

    deduper = ProviderStreamDeduper()
    deduper.push_text("**Output:** **webReader_result_summary:** 摘要正文")
    pieces, suppressed = deduper.observe_provider_event({
        "event": "result", "id": "srv-1", "name": "webReader",
        "block_type": "web_search_tool_result",
    })
    assert pieces == [] and suppressed is True

    other = ProviderStreamDeduper()
    other.push_text("**Output:** 这是模型的普通回答")
    pieces, suppressed = other.observe_provider_event({
        "event": "result", "id": "srv-2", "name": "analyze_image",
        "block_type": "web_search_tool_result",
    })
    assert suppressed is False
    assert pieces == ["**Output:** 这是模型的普通回答"]


def test_stream_deduper_limit_fails_open():
    from atlas.models.provider_tool_rounds import ProviderStreamDeduper

    deduper = ProviderStreamDeduper()
    payload = "**" + "x" * 5000
    assert deduper.push_text(payload) == [payload]
