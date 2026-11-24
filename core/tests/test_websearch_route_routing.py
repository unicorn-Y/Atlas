"""DSH rc.5 search-routing parity: model-route preference, DeepSeek providers, settings.

All HTTP is a real loopback server. No paid provider is called; the DeepSeek
endpoints are pointed at the loopback fixture, and the key is a literal test value.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi import HTTPException

from atlas import config as config_module
from atlas.api.websearch_settings_router import (
    WebSearchSettingsBody,
    _payload,
    save_websearch_settings,
)
from atlas.tools.web import WebRuntime
from atlas.websearch import WebSearchService, WebSettings, cache
from atlas.websearch import providers as provider_registry
from atlas.websearch.common import search_fail, search_ok
from atlas.websearch.providers.base import WebProvider
from atlas.websearch.providers.deepseek import (
    clear_deepseek_key_cache,
    map_messages_response,
    map_search_api_response,
)
from atlas.websearch.routing import (
    DEEPSEEK_OFFICIAL,
    DEEPSEEK_SEARCH_API,
    auto_search_order,
    preferred_search_provider,
    route_kind,
)


@pytest.fixture(autouse=True)
def _isolated_deepseek_key(monkeypatch):
    """Never read the operator's real keyring; tests use literal settings keys."""
    import atlas.websearch.providers.deepseek as deepseek_module

    monkeypatch.setattr(deepseek_module, "_keyring_deepseek_key", lambda: "")
    clear_deepseek_key_cache()
    yield
    clear_deepseek_key_cache()


@pytest.fixture(autouse=True)
def _clear_search_cache():
    cache.search_memo.clear()
    yield
    cache.search_memo.clear()


# ---------------------------------------------------------------------------
# Route classification: aliases and relays must never look official
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("route", "expected"), [
    ({"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"}, DEEPSEEK_OFFICIAL),
    ({"provider": "deepseek", "base_url": "https://api.deepseek.com"}, DEEPSEEK_OFFICIAL),
    ({"provider": "deepseek", "base_url": "https://api.deepseek.com/anthropic/v1"},
     DEEPSEEK_OFFICIAL),
    ({"provider": "deepseek-account", "base_url": "https://api.deepseek.com/v1"},
     "deepseek-account"),
    # A model name alone never promotes an unrelated provider.
    ({"provider": "deepseek", "model": "deepseek-account", "base_url": "https://api.deepseek.com/v1"},
     DEEPSEEK_OFFICIAL),
])
def test_official_routes(route: dict[str, str], expected: str) -> None:
    assert route_kind(route) == expected


@pytest.mark.parametrize("route", [
    # A relay forwarding DeepSeek models is not the official route.
    {"provider": "deepseek", "base_url": "https://d1api.example.com/v1"},
    {"provider": "deepseek", "model": "deepseek-v4.1-flash", "base_url": "https://relay.example/v1"},
    # A similar model/provider alias is not the official route.
    {"provider": "deepseek-official", "base_url": "https://api.deepseek.com/v1"},
    {"provider": "openai", "model": "deepseek-official", "base_url": "https://api.deepseek.com/v1"},
    {"provider": "d1api", "model": "deepseek-account", "base_url": "https://api.deepseek.com/v1"},
    # Account-route names do not widen the canonical provider id either.
    {"provider": "deepseek-account", "base_url": "https://relay.example/v1"},
    {"provider": "deepseek-account-official", "base_url": "https://api.deepseek.com/v1"},
    # Lookalike hosts and plain-HTTP endpoints do not qualify.
    {"provider": "deepseek", "base_url": "https://api.deepseek.com.evil.test/v1"},
    {"provider": "deepseek", "base_url": "https://evil.test/api.deepseek.com"},
    {"provider": "deepseek", "base_url": "http://api.deepseek.com/v1"},
    {"provider": "deepseek", "base_url": "https://api.deepseek.com@evil.test/v1"},
    {"provider": "deepseek", "base_url": "https://api.deepseek.com./v1"},
    {"provider": "deepseek", "base_url": ""},
    None,
])
def test_other_or_unknown_routes(route: dict[str, str] | None) -> None:
    assert route_kind(route) == "other"


def test_route_classification_normalizes_case_and_whitespace() -> None:
    assert route_kind(
        {"provider": "  DEEPSEEK ", "base_url": "https://API.DEEPSEEK.COM/v1"},
    ) == DEEPSEEK_OFFICIAL
    assert route_kind(
        {"provider": "DeepSeek-Account", "base_url": "https://api.deepseek.com:443/v1"},
    ) == "deepseek-account"


def test_preference_and_order() -> None:
    assert preferred_search_provider(DEEPSEEK_OFFICIAL) == DEEPSEEK_OFFICIAL
    assert preferred_search_provider("deepseek-account") == DEEPSEEK_OFFICIAL
    assert preferred_search_provider("other") == DEEPSEEK_SEARCH_API

    assert auto_search_order(
        ["exa", DEEPSEEK_SEARCH_API, DEEPSEEK_OFFICIAL], DEEPSEEK_OFFICIAL,
    ) == [DEEPSEEK_OFFICIAL, DEEPSEEK_SEARCH_API, "exa"]
    # The route's preferred provider is absent: its sibling is the first fallback.
    assert auto_search_order(["exa", DEEPSEEK_SEARCH_API], DEEPSEEK_OFFICIAL) == [
        DEEPSEEK_SEARCH_API, "exa",
    ]
    assert auto_search_order(["exa", "brave"], DEEPSEEK_SEARCH_API) == ["exa", "brave"]


# ---------------------------------------------------------------------------
# Response mapping
# ---------------------------------------------------------------------------


def test_messages_mapping_uses_item_snippet_then_citation() -> None:
    rows = map_messages_response({"content": [
        {"type": "text", "citations": [
            {"url": "https://own.test", "cited_text": "citation own"},
            {"url": "https://empty.test", "cited_text": "citation empty"},
            {"url": "https://null.test", "cited_text": "citation null"},
        ]},
        {"type": "web_search_tool_result", "content": [
            {"type": "web_search_result", "url": "https://own.test", "title": "Own",
             "snippet": "item own", "page_age": "2026-01-02"},
            {"type": "web_search_result", "url": "https://uncited.test", "snippet": "uncited"},
            {"type": "web_search_result", "url": "https://empty.test", "snippet": ""},
            {"type": "web_search_result", "url": "https://null.test", "snippet": None},
            # Duplicate URL: first occurrence wins, later snippet is ignored.
            {"type": "web_search_result", "url": "https://own.test", "title": "Dup",
             "snippet": "later"},
        ]},
    ]})
    assert rows == [
        {"title": "Own", "url": "https://own.test", "description": "item own", "position": 1,
         "published": "2026-01-02"},
        {"title": "", "url": "https://uncited.test", "description": "uncited", "position": 2},
        {"title": "", "url": "https://empty.test", "description": "citation empty", "position": 3},
        {"title": "", "url": "https://null.test", "description": "citation null", "position": 4},
    ]


def test_messages_mapping_errors() -> None:
    with pytest.raises(ValueError, match="no web_search_tool_result"):
        map_messages_response({"content": [{"type": "text", "text": "prose only"}]})
    with pytest.raises(ValueError, match="web search failed"):
        map_messages_response({"content": [
            {"type": "web_search_tool_result", "content": {"type": "web_search_tool_result_error",
                                                           "error_code": "max_uses_exceeded"}},
        ]})


def test_search_api_mapping_snippet_summary_and_dedupe() -> None:
    rows = map_search_api_response({"results": [
        {"url": "https://x.test", "title": "X", "snippet": "x snippet", "summary": "x summary",
         "date": "2026-02-03"},
        {"url": "https://y.test", "title": "Y", "snippet": "", "summary": "y summary",
         "date": None},
        {"url": "https://x.test", "title": "dup", "snippet": "dup", "date": None},
    ]})
    assert rows[0]["description"] == "x snippet" and rows[0]["published"] == "2026-02-03"
    assert rows[1]["description"] == "y summary" and "published" not in rows[1]
    assert [row["url"] for row in rows] == ["https://x.test", "https://y.test"]
    assert rows[0]["summary"] == "x summary"


def test_search_api_mapping_rejects_invalid_bodies() -> None:
    with pytest.raises(ValueError, match="invalid response body"):
        map_search_api_response({"nope": []})
    with pytest.raises(ValueError, match="invalid response body"):
        map_search_api_response({"results": [{"url": "https://x", "title": 3, "snippet": ""}]})


# ---------------------------------------------------------------------------
# Loopback HTTP fixture
# ---------------------------------------------------------------------------


class _Loopback:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.bodies: dict[str, dict[str, Any]] = {}
        self.status = 200
        self.delay = 0.0
        self.received = threading.Event()

    def paths(self) -> list[str]:
        return [item["path"] for item in self.requests]


def _make_handler(state: _Loopback) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, TypeError):
                body = {}
            state.requests.append({
                "path": self.path, "body": body,
                "authorization": self.headers.get("authorization") or "",
                "x-api-key": self.headers.get("x-api-key") or "",
            })
            state.received.set()
            if state.delay:
                time.sleep(state.delay)
            payload = json.dumps(
                state.bodies.get(self.path, {"error": "not found"}),
            ).encode("utf-8")
            try:
                self.send_response(state.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *_args: Any) -> None:
            return

    return Handler


@contextmanager
def _loopback_server():
    state = _Loopback()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _settings(base: str, **overrides: Any) -> WebSettings:
    values: dict[str, Any] = {
        "search_order": (), "keyless": False, "cache_enabled": False,
        "keys": {"deepseek": "sk-loopback-test"},
        "deepseek_base_url": f"{base}/anthropic/v1",
        "deepseek_search_base_url": f"{base}/v1/tools",
        "deepseek_max_uses": 3,
        "deepseek_search_count": 10,
    }
    values.update(overrides)
    return WebSettings(**values)


_MESSAGES_BODY = {"content": [
    {"type": "text", "citations": [{"url": "https://b.test", "cited_text": "citation b"}]},
    {"type": "web_search_tool_result", "content": [
        {"type": "web_search_result", "url": "https://a.test", "title": "A",
         "snippet": "item a", "page_age": "2026-01-02"},
        {"type": "web_search_result", "url": "https://b.test", "title": "B", "snippet": ""},
    ]},
]}

_SEARCH_API_BODY = {"results": [
    {"url": "https://x.test", "title": "X", "snippet": "x snippet", "summary": "x summary",
     "date": "2026-02-03"},
]}


def _runtime(settings: WebSettings) -> WebRuntime:
    return WebRuntime(WebSearchService(settings))


# ---------------------------------------------------------------------------
# Normal tool entry, real loopback HTTP
# ---------------------------------------------------------------------------


async def test_official_route_uses_server_side_search_and_consumes_model_tokens() -> None:
    with _loopback_server() as (state, base):
        state.bodies["/anthropic/v1/messages"] = _MESSAGES_BODY
        runtime = _runtime(_settings(base))
        out = await runtime.call_tool(
            "web_search", {"query": "atlas search"},
            llm_route={"provider": "deepseek", "model": "deepseek-v4-flash",
                       "base_url": "https://api.deepseek.com/v1"},
        )
    assert out["is_error"] is False
    assert out["data"]["provider"] == DEEPSEEK_OFFICIAL
    assert out["data"]["billing"] == "model_tokens"
    assert [row["url"] for row in out["data"]["results"]] == [
        "https://a.test/", "https://b.test/",
    ]
    assert state.paths() == ["/anthropic/v1/messages"]
    body = state.requests[0]["body"]
    assert body["model"] == "deepseek-v4-flash"
    assert body["tools"] == [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]
    assert body["thinking"] == {"type": "disabled"}
    assert state.requests[0]["x-api-key"] == "sk-loopback-test"


async def test_non_official_route_uses_search_api() -> None:
    with _loopback_server() as (state, base):
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        runtime = _runtime(_settings(base))
        out = await runtime.call_tool(
            "web_search", {"query": "atlas"},
            llm_route={"provider": "deepseek", "model": "deepseek-v4-flash",
                       "base_url": "https://relay.example/v1"},
        )
    assert out["is_error"] is False
    assert out["data"]["provider"] == DEEPSEEK_SEARCH_API
    assert out["data"]["billing"] == "per_search"
    assert out["data"]["results"][0]["description"] == "x snippet"
    assert state.paths() == ["/v1/tools/search"]
    assert state.requests[0]["body"] == {"query": "atlas", "count": 5, "need_content": False}


async def test_manual_override_wins_over_model_route() -> None:
    with _loopback_server() as (state, base):
        state.bodies["/anthropic/v1/messages"] = _MESSAGES_BODY
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_OFFICIAL))
        official = await runtime.call_tool(
            "web_search", {"query": "q"},
            llm_route={"provider": "openai", "base_url": "https://api.openai.com/v1"},
        )
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_SEARCH_API))
        api = await runtime.call_tool(
            "web_search", {"query": "q2"},
            llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
        )
    assert official["data"]["provider"] == DEEPSEEK_OFFICIAL
    assert api["data"]["provider"] == DEEPSEEK_SEARCH_API
    assert state.paths() == ["/anthropic/v1/messages", "/v1/tools/search"]


async def test_auto_falls_back_after_the_preferred_provider_fails() -> None:
    with _loopback_server() as (state, base):
        state.status = 500
        state.bodies["/anthropic/v1/messages"] = {"error": "gateway"}
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        runtime = _runtime(_settings(base))
        out = await runtime.call_tool(
            "web_search", {"query": "q"},
            llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
        )
    # The server answers every path with 500, so the sibling is attempted too; the
    # test proves the official provider was tried first and the chain continued.
    assert state.paths()[0] == "/anthropic/v1/messages"
    assert out["is_error"] is True
    assert "every web search provider failed" in out["data"]["error"]


async def test_explicit_provider_does_not_silently_fall_back() -> None:
    with _loopback_server() as (state, base):
        state.status = 404
        state.bodies["/anthropic/v1/messages"] = {"error": "no such endpoint"}
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_OFFICIAL))
        out = await runtime.call_tool(
            "web_search", {"query": "q"},
            llm_route={"provider": "openai", "base_url": "https://api.openai.com/v1"},
        )
    assert out["is_error"] is True
    message = out["data"]["error"]
    assert "HTTP 404" in message
    assert "Atlas 设置 → 网页搜索" in message and "deepseek_base_url" in message
    assert state.paths() == ["/anthropic/v1/messages"]  # never tried the Search API


async def test_unsupported_search_api_endpoint_has_actionable_hint() -> None:
    with _loopback_server() as (state, base):
        state.status = 404
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_SEARCH_API))
        out = await runtime.call_tool(
            "web_search", {"query": "q"}, llm_route=None,
        )
    assert out["is_error"] is True
    message = out["data"]["error"]
    assert "/v1/tools/search" in message
    assert "Atlas 设置 → 网页搜索" in message and "deepseek_search_base_url" in message


async def test_cancellation_stops_an_in_flight_search() -> None:
    with _loopback_server() as (state, base):
        state.delay = 5.0
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        cancel = asyncio.Event()
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_SEARCH_API))

        async def run():
            return await runtime.call_tool(
                "web_search", {"query": "q"}, llm_route=None, cancel_event=cancel,
            )

        task = asyncio.create_task(run())
        assert await asyncio.to_thread(state.received.wait, 3.0)
        started = time.monotonic()
        cancel.set()
        out = await asyncio.wait_for(task, 5.0)
        elapsed = time.monotonic() - started
    assert out["is_error"] is True
    assert "cancelled" in out["data"]["error"]
    assert elapsed < 3.0, "cancellation must not wait for the provider timeout"


async def test_official_route_records_secret_free_session_event() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    with _loopback_server() as (state, base):
        state.bodies["/anthropic/v1/messages"] = _MESSAGES_BODY
        runtime = _runtime(_settings(base))
        out = await runtime.call_tool(
            "web_search", {"query": "atlas official"},
            llm_route={"provider": "deepseek", "model": "deepseek-v4-flash",
                       "base_url": "https://api.deepseek.com/v1"},
            event_sink=lambda event_type, payload: events.append((event_type, payload)),
        )
    assert out["is_error"] is False
    assert len(events) == 1
    event_type, payload = events[0]
    assert event_type == "web/deepseek-search-llm-request"
    assert payload["endpoint"].endswith("/anthropic/v1/messages")
    assert payload["apiVersion"] == "2023-06-01"
    # The recorded body is exactly what reached the endpoint and carries no credential.
    assert payload["body"] == state.requests[0]["body"]
    assert "sk-loopback-test" not in json.dumps(payload)


async def test_search_api_route_records_no_auxiliary_session_event() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    with _loopback_server() as (state, base):
        state.bodies["/v1/tools/search"] = _SEARCH_API_BODY
        runtime = _runtime(_settings(base))
        out = await runtime.call_tool(
            "web_search", {"query": "atlas"},
            llm_route={"provider": "deepseek", "base_url": "https://relay.example/v1"},
            event_sink=lambda event_type, payload: events.append((event_type, payload)),
        )
    assert out["is_error"] is False
    assert state.paths() == ["/v1/tools/search"]
    assert events == []


async def test_session_event_failure_stops_server_side_dispatch() -> None:
    def broken_sink(_event_type: str, _payload: dict[str, Any]) -> None:
        raise RuntimeError("session store unavailable")

    with _loopback_server() as (state, base):
        state.bodies["/anthropic/v1/messages"] = _MESSAGES_BODY
        runtime = _runtime(_settings(base, search_provider=DEEPSEEK_OFFICIAL))
        out = await runtime.call_tool(
            "web_search", {"query": "must not leave"},
            llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
            event_sink=broken_sink,
        )
    assert out["is_error"] is True
    assert "会话事件" in out["data"]["error"]
    assert state.requests == []


def test_session_event_sink_persists_to_the_append_only_log(tmp_path) -> None:
    from atlas.engine.session_sync import read_session_events
    from atlas.tools.web import session_event_sink

    sink = session_event_sink(tmp_path / "engine", "conv-t6-19")
    assert sink is not None
    asyncio.run(sink("web/deepseek-search-llm-request", {
        "endpoint": "https://api.deepseek.com/anthropic/v1/messages",
        "apiVersion": "2023-06-01",
        "body": {"model": "deepseek-v4-flash"},
    }))
    events = read_session_events(tmp_path / "engine", "conv-t6-19")
    assert [event["event_type"] for event in events] == ["web/deepseek-search-llm-request"]
    assert events[0]["payload"]["body"] == {"model": "deepseek-v4-flash"}
    # No session id means an ad-hoc search still runs, without inventing a session.
    assert session_event_sink(tmp_path / "engine", "") is None


async def test_zero_available_providers_is_a_clear_error() -> None:
    settings = WebSettings(search_order=(), keyless=False, cache_enabled=False, keys={})
    out = await _runtime(settings).call_tool(
        "web_search", {"query": "q"},
        llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
    )
    assert out["is_error"] is True
    assert "no web search provider is available" in out["data"]["error"]
    assert "Atlas 设置 → 网页搜索" in out["data"]["error"]


# ---------------------------------------------------------------------------
# Fake-provider fixtures: ordering, fallback, explicit errors
# ---------------------------------------------------------------------------


class _FakeSearch(WebProvider):
    needs_key = False

    def __init__(self, name: str, *, available: bool = True,
                 rows: list[dict[str, Any]] | None = None, error: str = "") -> None:
        self.name = name
        self.display_name = name
        self._available = available
        self._rows = rows if rows is not None else [
            {"title": name, "url": f"https://{name}.test/", "description": name, "position": 1},
        ]
        self._error = error
        self.calls: list[str] = []

    def available(self, settings: WebSettings) -> bool:
        return self._available

    async def search(self, query: str, limit: int, settings: WebSettings, *, cancel_event=None):
        self.calls.append(query)
        if self._error:
            return search_fail(self._error)
        return search_ok([dict(row) for row in self._rows], served_by=self.name)


@pytest.fixture
def fake_providers(monkeypatch):
    def install(*items: _FakeSearch) -> dict[str, _FakeSearch]:
        for item in items:
            monkeypatch.setitem(provider_registry.PROVIDERS, item.name, item)
        return {item.name: item for item in items}
    return install


async def test_auto_order_is_route_preferred_then_sibling_then_configured(
    fake_providers,
) -> None:
    fakes = fake_providers(
        _FakeSearch(DEEPSEEK_OFFICIAL), _FakeSearch(DEEPSEEK_SEARCH_API), _FakeSearch("exa"),
    )
    settings = WebSettings(search_order=("exa",), keyless=False, cache_enabled=False)
    service = WebSearchService(settings)
    await service.search("q", llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"})
    assert fakes[DEEPSEEK_OFFICIAL].calls == ["q"]
    assert fakes[DEEPSEEK_SEARCH_API].calls == [] and fakes["exa"].calls == []

    cache.search_memo.clear()
    await service.search("q2", llm_route={"provider": "openai", "base_url": "https://api.openai.com/v1"})
    assert fakes[DEEPSEEK_SEARCH_API].calls == ["q2"]
    assert fakes[DEEPSEEK_OFFICIAL].calls == ["q"] and fakes["exa"].calls == []


async def test_account_route_prefers_server_side_search(fake_providers) -> None:
    fakes = fake_providers(_FakeSearch(DEEPSEEK_OFFICIAL), _FakeSearch(DEEPSEEK_SEARCH_API))
    service = WebSearchService(WebSettings(
        search_order=(), keyless=False, cache_enabled=False,
    ))
    result = await service.search(
        "q", llm_route={"provider": "deepseek-account", "base_url": "https://api.deepseek.com/v1"},
    )
    assert result["success"] is True and result["data"]["served_by"] == DEEPSEEK_OFFICIAL
    assert fakes[DEEPSEEK_OFFICIAL].calls == ["q"]
    assert fakes[DEEPSEEK_SEARCH_API].calls == []


async def test_preferred_unavailable_uses_the_other_deepseek_provider(fake_providers) -> None:
    fakes = fake_providers(
        _FakeSearch(DEEPSEEK_OFFICIAL, available=False),
        _FakeSearch(DEEPSEEK_SEARCH_API),
        _FakeSearch("exa"),
    )
    service = WebSearchService(WebSettings(
        search_order=("exa",), keyless=False, cache_enabled=False,
    ))
    await service.search(
        "q", llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
    )
    assert fakes[DEEPSEEK_SEARCH_API].calls == ["q"]
    assert fakes["exa"].calls == []


async def test_many_candidates_resolve_deterministically(fake_providers) -> None:
    fakes = fake_providers(
        _FakeSearch(DEEPSEEK_OFFICIAL),
        _FakeSearch(DEEPSEEK_SEARCH_API),
        _FakeSearch("exa"), _FakeSearch("brave"),
    )
    service = WebSearchService(WebSettings(
        search_order=("exa", "brave"), keyless=False, cache_enabled=False,
    ))
    result = await service.search(
        "q", llm_route={"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"},
    )
    assert result["success"] is True and result["data"]["served_by"] == DEEPSEEK_OFFICIAL
    assert len(fakes[DEEPSEEK_OFFICIAL].calls) == 1


async def test_same_query_on_two_routes_does_not_share_cached_results(fake_providers) -> None:
    official = _FakeSearch(DEEPSEEK_OFFICIAL, rows=[{
        "title": "official", "url": "https://official.test/", "description": "official",
        "position": 1,
    }])
    api = _FakeSearch(DEEPSEEK_SEARCH_API, rows=[{
        "title": "api", "url": "https://api.test/", "description": "api", "position": 1,
    }])
    fakes = fake_providers(official, api)
    service = WebSearchService(WebSettings(
        search_order=(), keyless=False, cache_enabled=True,
    ))
    official_route = {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"}
    relay_route = {"provider": "deepseek", "base_url": "https://relay.example/v1"}
    first = await service.search("same query", llm_route=official_route)
    second = await service.search("same query", llm_route=relay_route)
    third = await service.search("same query", llm_route=official_route)
    assert first["data"]["served_by"] == DEEPSEEK_OFFICIAL
    assert second["data"]["served_by"] == DEEPSEEK_SEARCH_API
    assert third["data"]["served_by"] == DEEPSEEK_OFFICIAL
    assert third["data"]["cached"] is True
    # Each route called only its own preferred provider; the third call was a memo hit.
    assert official.calls == ["same query"]
    assert api.calls == ["same query"]
    assert fakes[DEEPSEEK_OFFICIAL].calls == ["same query"]


async def test_route_identity_alone_separates_the_cache(fake_providers) -> None:
    """Different model routes with the same provider chain still get separate entries."""
    official = _FakeSearch(DEEPSEEK_OFFICIAL)
    fake_providers(official)
    service = WebSearchService(WebSettings(
        search_order=(), keyless=False, cache_enabled=True,
    ))
    api_key_route = {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1"}
    account_route = {"provider": "deepseek-account", "base_url": "https://api.deepseek.com/v1"}
    first = await service.search("route identity", llm_route=api_key_route)
    second = await service.search("route identity", llm_route=account_route)
    third = await service.search("route identity", llm_route=api_key_route)
    assert first["data"]["served_by"] == DEEPSEEK_OFFICIAL
    assert second["data"]["served_by"] == DEEPSEEK_OFFICIAL
    # Both routes prefer the same provider, but the route identity keeps the memo
    # entries apart: the account search is a fresh call, not the API-key hit.
    assert second["data"].get("cached") is not True
    assert official.calls == ["route identity", "route identity"]
    assert third["data"]["cached"] is True
    assert official.calls == ["route identity", "route identity"]


async def test_explicit_unknown_or_unavailable_provider_errors(fake_providers) -> None:
    fakes = fake_providers(_FakeSearch("exa"), _FakeSearch(DEEPSEEK_OFFICIAL, available=False))
    service = WebSearchService(WebSettings(
        search_provider="deepseek", search_order=("exa",), keyless=False, cache_enabled=False,
    ))
    unknown = await service.search("q")
    assert not unknown.get("success")
    assert "not a known Atlas search provider" in unknown["error"]
    assert fakes["exa"].calls == []

    service = WebSearchService(WebSettings(
        search_provider=DEEPSEEK_OFFICIAL,
        search_order=("exa",), keyless=False, cache_enabled=False,
    ))
    unavailable = await service.search("q")
    assert not unavailable.get("success")
    assert "is unavailable" in unavailable["error"] and "不会改投" in unavailable["error"]
    assert fakes["exa"].calls == []


async def test_legacy_settings_without_new_fields_still_search(fake_providers) -> None:
    fakes = fake_providers(_FakeSearch("exa"))
    settings = WebSettings(search_order=("exa",), keyless=False, cache_enabled=False)
    assert settings.search_provider == ""
    result = await WebSearchService(settings).search("q", llm_route=None)
    assert result["success"] is True and result["data"]["served_by"] == "exa"
    assert fakes["exa"].calls == ["q"]


# ---------------------------------------------------------------------------
# Settings: defaults, UI overlay, API persistence, validation
# ---------------------------------------------------------------------------


def test_settings_defaults_and_legacy_config() -> None:
    settings = WebSettings()
    assert settings.search_provider == ""
    assert settings.deepseek_base_url == ""
    assert settings.deepseek_model == "deepseek-v4-flash"
    assert settings.deepseek_max_uses == 5
    assert settings.deepseek_search_count == 10
    assert any(
        provider.name == DEEPSEEK_OFFICIAL for provider in provider_registry.PROVIDERS.values()
    )


def test_settings_page_overlay_wins_over_atlas_toml(monkeypatch) -> None:
    from atlas.websearch import settings as settings_module

    monkeypatch.setattr(
        config_module, "load_user_settings",
        lambda: {"web": {"search_provider": DEEPSEEK_OFFICIAL,
                         "deepseek_base_url": "http://127.0.0.1:9/anthropic/v1"}},
    )
    effective = settings_module.load_settings()
    assert effective.search_provider == DEEPSEEK_OFFICIAL
    assert effective.deepseek_base_url == "http://127.0.0.1:9/anthropic/v1"
    # Explicit raw input stays pure (fixtures must not see the operator's UI file).
    pure = settings_module.load_settings(raw={"web": {}})
    assert pure.search_provider == ""


async def test_settings_api_persists_to_user_settings(monkeypatch) -> None:
    stored: dict[str, Any] = {}

    monkeypatch.setattr(config_module, "load_user_settings", lambda: dict(stored))
    monkeypatch.setattr(config_module, "save_user_settings", lambda data: stored.update(data))

    result = await save_websearch_settings(WebSearchSettingsBody(
        search_provider=DEEPSEEK_SEARCH_API,
        deepseek_base_url="http://127.0.0.1:9/anthropic/v1",
        deepseek_search_base_url="http://127.0.0.1:9/v1/tools",
        deepseek_max_uses=7,
        deepseek_search_count=12,
    ))
    assert stored["web"]["search_provider"] == DEEPSEEK_SEARCH_API
    assert stored["web"]["deepseek_max_uses"] == 7
    assert result["search_provider"] == DEEPSEEK_SEARCH_API
    assert result["deepseek"]["max_uses"] == 7
    assert result["deepseek"]["search_count"] == 12
    assert result["deepseek"]["key_present"] is False  # no key is ever echoed
    assert all("key" not in provider or provider["id"] == DEEPSEEK_SEARCH_API
               for provider in result["providers"])

    payload = _payload()
    assert payload["search_provider"] == DEEPSEEK_SEARCH_API
    assert {item["id"] for item in payload["providers"]} >= {DEEPSEEK_OFFICIAL, DEEPSEEK_SEARCH_API}


@pytest.mark.parametrize("body,match", [
    (WebSearchSettingsBody(search_provider="deepseek"), "未知的网页搜索提供方"),
    (WebSearchSettingsBody(deepseek_base_url="ftp://x"), "http:// 或 https://"),
    (WebSearchSettingsBody(deepseek_max_uses=0), "1 到 20"),
    (WebSearchSettingsBody(deepseek_search_count=51), "1 到 50"),
])
async def test_settings_api_validation(body: WebSearchSettingsBody, match: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await save_websearch_settings(body)
    assert exc_info.value.status_code == 422
    assert match in str(exc_info.value.detail)
