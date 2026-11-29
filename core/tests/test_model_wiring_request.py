"""Main-turn request wiring: structured output, responseJsonSchema and option maps."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atlas.engine.kernel.model_call import complete_stream
from atlas.models.codex_responses import build_codex_payload
from atlas.models.router import RouteSpec, _request_details

pytestmark = pytest.mark.unit

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def _chunk(text: str, *, finish_reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


class _RecordingRouter:
    def __init__(self, route):
        self.route = route
        self.calls: list[dict] = []
        self.resolve = AsyncMock(return_value=route)
        self.stream = self._stream

    def _stream(self, route, messages, **kwargs):
        self.calls.append({"route": route, "messages": messages, "kwargs": kwargs})
        return iter([_chunk("ok", finish_reason="stop")])


class _OptionMapManager:
    def __init__(self, body: dict):
        self.body = body

    def model_option_map_patches(self, model_id, *, reasoning_level=None, max_output_tokens=None):
        return {"body": dict(self.body), "issues": []}


def _route(**overrides):
    values = {
        "provider": "deepseek",
        "wire_model": "deepseek-v4",
        "model": "deepseek-v4",
        "key": "k",
        "base_url": "https://api.deepseek.com/v1",
        "api_mode": "chat_completions",
        "model_id": "deepseek-v4",
        "capabilities": {"supports_json_schema_output": True, "input_modalities": ["text"]},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_complete_stream_applies_option_map_and_json_schema() -> None:
    router = _RecordingRouter(_route())
    agent = SimpleNamespace(
        _model_router=router,
        _model_mgr=_OptionMapManager({"reasoning_effort": "high", "thinking": {"type": "enabled"}}),
    )

    result = await complete_stream(
        agent, "deepseek-v4", [{"role": "user", "content": "hi"}], [],
        reasoning_effort="high",
        max_output_tokens=8192,
        response_json_schema=SCHEMA,
    )

    assert result.text == "ok"
    sent = router.calls[0]["kwargs"]
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["schema"] == SCHEMA
    assert sent["response_format"]["json_schema"]["strict"] is True
    assert sent["_atlas_option_map_patch"] == {
        "reasoning_effort": "high", "thinking": {"type": "enabled"},
    }


@pytest.mark.asyncio
async def test_complete_stream_accepts_response_schema_alias_and_emits_issue_for_anthropic() -> None:
    router = _RecordingRouter(_route(api_mode="anthropic_messages", provider="anthropic"))
    events: list[dict] = []
    agent = SimpleNamespace(_model_router=router, _model_mgr=_OptionMapManager({}))

    await complete_stream(
        agent, "claude-sonnet-4", [{"role": "user", "content": "hi"}], [],
        response_schema=SCHEMA,
        on_event=events.append,
    )

    assert "response_format" not in router.calls[0]["kwargs"]
    issues = [event for event in events if event.get("type") == "structured_output_issue"]
    assert issues and issues[0]["issues"][0]["code"] == "structured-output-wire-unsupported"


def test_request_details_merges_response_format_and_option_map() -> None:
    route = RouteSpec(
        provider="deepseek", api_mode="chat_completions", model="deepseek-v4",
        base_url="https://api.deepseek.com/v1", key="k", model_id="deepseek-v4",
        capabilities={"supports_json_schema_output": True},
    )
    url, _headers, payload = _request_details(
        route,
        [{"role": "user", "content": "hi"}],
        {
            "stream": True,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "atlas_response", "schema": SCHEMA, "strict": True},
            },
            "_atlas_option_map_patch": {
                "reasoning_effort": "high",
                "max_output_tokens": 8192,
                # Structural protocol keys must never be replaced by a rule.
                "messages": [{"role": "user", "content": "hijacked"}],
            },
        },
    )
    assert url.endswith("/chat/completions")
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["reasoning_effort"] == "high"
    assert payload["max_output_tokens"] == 8192
    assert payload["messages"] == [{"role": "user", "content": "hi"}]


def test_codex_responses_payload_maps_response_format_to_text_format() -> None:
    payload = build_codex_payload(
        "gpt-5", [{"role": "user", "content": "hi"}], [],
        {
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "atlas_response", "schema": SCHEMA, "strict": True},
            }
        },
    )
    assert payload["text"]["format"]["type"] == "json_schema"
    assert payload["text"]["format"]["name"] == "atlas_response"
    assert payload["text"]["format"]["schema"] == SCHEMA
