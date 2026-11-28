"""Host-side advanced MCP Apps capabilities.

Covers the three new HTTP endpoints (sampling, elicitation, logging), the
resource-subscription forwarding, and the fail-closed boundaries: server
allow-list, token/size caps, provider timeout, secret scrubbing and the rule
that an elicitation is only ever a pending approval.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from atlas.api import mcp_resources_lazy_router as router
from atlas.api.mcp_resources_lazy_router import (
    MCP_APP_LOG_MAX_DATA_BYTES,
    MCP_APP_SAMPLING_MAX_TOKENS,
    McpAppElicitRequest,
    McpAppLogRequest,
    McpAppResourceSubscriptionRequest,
    McpAppSamplingRequest,
    elicit_mcp_app_input,
    log_mcp_app_message,
    sample_mcp_app_message,
    subscribe_mcp_app_resource,
    unsubscribe_mcp_app_resource,
)
from atlas.safety.approval_service import ApprovalOutcome, ApprovalService


class _Manager:
    def __init__(self, states: dict[str, str] | None = None) -> None:
        self.states = states or {"demo": "running"}
        self.tool_calls: list[tuple[str, str, dict[str, object]]] = []

    def status_for(self, name: str) -> dict[str, Any]:
        if name not in self.states:
            raise KeyError(name)
        return {"name": name, "state": self.states[name], "enabled": True}

    async def call_tool(self, server: str, name: str, arguments: dict[str, object]) -> Any:
        self.tool_calls.append((server, name, arguments))
        return {"ok": True}


class _Config:
    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values = values or {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)


class _Router:
    def __init__(self, text: str = "sampled answer", *, delay: float = 0.0) -> None:
        self.text = text
        self.delay = delay
        self.calls: list[tuple[str, str, list[dict[str, Any]], dict[str, Any]]] = []

    async def complete_for(
        self, model: str, purpose: str, messages: list[dict[str, Any]], **kwargs: Any,
    ) -> Any:
        self.calls.append((model, purpose, messages, kwargs))
        if self.delay:
            await asyncio.sleep(self.delay)
        return SimpleNamespace(text=self.text, model=model)


class _ModelManager:
    def __init__(self, router: _Router) -> None:
        self.model_router = router
        self.current_model = "deepseek-v4.1-flash"


def _services(
    *,
    manager: Any = None,
    model_router: _Router | None = None,
    config: Any = None,
    approval_service: Any = None,
    mcp_client: Any = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        mcp_manager=manager if manager is not None else _Manager(),
        model_mgr=_ModelManager(model_router) if model_router is not None else None,
        config=config,
        approval_service=approval_service,
        mcp_client=mcp_client,
    )


def _sampling_request(**overrides: Any) -> McpAppSamplingRequest:
    payload = {
        "server_name": "demo",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 512,
    }
    payload.update(overrides)
    return McpAppSamplingRequest(**payload)


# ---------------------------------------------------------------------------
# sampling
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_sampling_routes_to_the_selected_model_and_clamps_tokens() -> None:
    router_obj = _Router("hello from the model")
    services = _services(model_router=router_obj)

    result = await sample_mcp_app_message(
        _sampling_request(max_tokens=999_999, temperature=0.3, system_prompt="be brief"),
        services,
    )

    assert result == {
        "role": "assistant",
        "content": {"type": "text", "text": "hello from the model"},
        "model": "deepseek-v4.1-flash",
    }
    model, purpose, messages, kwargs = router_obj.calls[0]
    assert (model, purpose) == ("deepseek-v4.1-flash", "mcp_sampling")
    assert messages == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]
    assert kwargs["max_tokens"] == MCP_APP_SAMPLING_MAX_TOKENS
    assert kwargs["temperature"] == 0.3
    # No credential or endpoint metadata is ever part of the reply.
    assert "key" not in result and "base_url" not in result


@pytest.mark.unit
async def test_sampling_enforces_the_server_allowlist() -> None:
    services = _services(
        model_router=_Router(),
        config=_Config({"mcp.apps.sampling_servers": ["allowed"]}),
    )
    with pytest.raises(HTTPException) as error:
        await sample_mcp_app_message(_sampling_request(), services)
    assert error.value.status_code == 403

    services.config = _Config({"mcp.apps.sampling_servers": []})
    with pytest.raises(HTTPException) as empty_list:
        await sample_mcp_app_message(_sampling_request(), services)
    assert empty_list.value.status_code == 403


@pytest.mark.unit
async def test_sampling_rejects_stopped_and_unknown_servers() -> None:
    stopped = _Manager({"demo": "stopped"})
    with pytest.raises(HTTPException) as not_running:
        await sample_mcp_app_message(_sampling_request(), _services(manager=stopped))
    assert not_running.value.status_code == 409

    with pytest.raises(HTTPException) as unknown:
        await sample_mcp_app_message(
            _sampling_request(server_name="missing"), _services(manager=_Manager()),
        )
    assert unknown.value.status_code == 404


@pytest.mark.unit
async def test_sampling_validates_messages_and_input_size() -> None:
    router_obj = _Router()
    services = _services(model_router=router_obj)
    with pytest.raises(HTTPException) as invalid:
        await sample_mcp_app_message(
            _sampling_request(messages=[{"role": "system", "content": "nope"}]), services,
        )
    assert invalid.value.status_code == 422

    with pytest.raises(HTTPException) as oversized:
        too_large = "x" * (router.MCP_APP_SAMPLING_MAX_INPUT_BYTES + 1)
        await sample_mcp_app_message(
            _sampling_request(messages=[{"role": "user", "content": too_large}]),
            services,
        )
    assert oversized.value.status_code == 413
    assert router_obj.calls == []


@pytest.mark.unit
async def test_sampling_times_out_and_scrubs_provider_errors() -> None:
    slow = _services(model_router=_Router(delay=1.0))
    original_timeout = router.MCP_APP_SAMPLING_TIMEOUT_SECONDS
    router.MCP_APP_SAMPLING_TIMEOUT_SECONDS = 0.01
    try:
        with pytest.raises(HTTPException) as timeout:
            await sample_mcp_app_message(_sampling_request(), slow)
    finally:
        router.MCP_APP_SAMPLING_TIMEOUT_SECONDS = original_timeout
    assert timeout.value.status_code == 504

    class _FailingRouter:
        async def complete_for(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("401 invalid key sk-live-secretvalue123456789")

    with pytest.raises(HTTPException) as failed:
        await sample_mcp_app_message(
            _sampling_request(), _services(model_router=_FailingRouter()),  # type: ignore[arg-type]
        )
    assert failed.value.status_code == 502
    assert "sk-live-secretvalue123456789" not in str(failed.value.detail)


@pytest.mark.unit
async def test_sampling_scrubs_secret_shaped_text_from_the_model() -> None:
    services = _services(model_router=_Router("token=abcdef1234567890 and done"))
    result = await sample_mcp_app_message(_sampling_request(), services)
    text = result["content"]["text"]
    assert "abcdef1234567890" not in text
    assert "done" in text


# ---------------------------------------------------------------------------
# elicitation
# ---------------------------------------------------------------------------


def _elicit_request(**overrides: Any) -> McpAppElicitRequest:
    payload = {
        "server_name": "demo",
        "message": "请选择项目",
        "requested_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "title": "项目"},
                "token": {"type": "string", "format": "password"},
            },
            "required": ["project"],
        },
    }
    payload.update(overrides)
    return McpAppElicitRequest(**payload)


@pytest.mark.unit
async def test_elicit_registers_a_pending_approval_and_waits_for_the_user() -> None:
    service = ApprovalService()
    services = _services(approval_service=service)

    result = await elicit_mcp_app_input(_elicit_request(), services)

    assert result["action"] == "pending"
    request_id = result["request_id"]
    assert request_id
    pending = service.pending_requests("mcp-app:demo")
    assert len(pending) == 1
    assert pending[0].tool_name == "mcp_app_elicit"
    assert pending[0].operation == "elicitation"
    assert pending[0].arguments["server"] == "demo"
    assert pending[0].arguments["requested_schema"]["properties"]["project"]
    assert result["message"] == "请选择项目"
    assert [field["name"] for field in result["fields"]] == ["project", "token"]
    assert result["fields"][1]["secret"] is True

    # The existing approval channel settles the same id, exactly once.
    assert await service.decide(request_id, "allow") is ApprovalOutcome.ALLOWED_ONCE
    assert await service.decide(request_id, "deny") is ApprovalOutcome.ALLOWED_ONCE
    assert service.pending_requests("mcp-app:demo") == ()


@pytest.mark.unit
async def test_elicit_rejects_malformed_or_oversized_schemas() -> None:
    services = _services(approval_service=ApprovalService())
    with pytest.raises(HTTPException) as malformed:
        await elicit_mcp_app_input(
            _elicit_request(
                requested_schema={"type": "object", "properties": {"x": {"type": "array"}}},
            ),
            services,
        )
    assert malformed.value.status_code == 422

    fields = {
        f"f{index}": {"type": "string"}
        for index in range(router.MCP_APP_ELICIT_MAX_FIELDS + 1)
    }
    with pytest.raises(HTTPException) as too_many:
        await elicit_mcp_app_input(
            _elicit_request(requested_schema={"type": "object", "properties": fields}),
            services,
        )
    assert too_many.value.status_code == 413


@pytest.mark.unit
async def test_elicit_fails_closed_without_an_approval_service() -> None:
    with pytest.raises(HTTPException) as unavailable:
        await elicit_mcp_app_input(_elicit_request(), _services(approval_service=None))
    assert unavailable.value.status_code == 503


@pytest.mark.unit
async def test_elicit_never_auto_accepts_under_a_never_policy() -> None:
    service = ApprovalService()
    await service.set_policy("mcp-app:demo", "never")
    result = await elicit_mcp_app_input(
        _elicit_request(), _services(approval_service=service),
    )
    assert result["action"] == "declined"
    assert service.pending_requests("mcp-app:demo") == ()


# ---------------------------------------------------------------------------
# logging
# ---------------------------------------------------------------------------


class _FakeLog:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def _record(self, level: str, event: str, **fields: Any) -> None:
        self.records.append((level, event, fields))

    def debug(self, event: str, **fields: Any) -> None:
        self._record("debug", event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self._record("info", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._record("warning", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._record("error", event, **fields)

    def critical(self, event: str, **fields: Any) -> None:
        self._record("critical", event, **fields)


@pytest.mark.unit
async def test_log_scrubs_secrets_and_bounds_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeLog()
    monkeypatch.setattr(router, "log", fake)
    result = await log_mcp_app_message(
        McpAppLogRequest(
            server_name="demo",
            level="warning",
            logger="page",
            message="api_key=supersecretvalue123 failed",
            data={"api_key": "supersecretvalue123", "note": "visible"},
        ),
        _services(),
    )
    assert result == {"logged": True, "level": "warning"}
    level, event, fields = fake.records[0]
    assert (level, event) == ("warning", "mcp_app.log")
    assert "supersecretvalue123" not in fields["message"]
    assert "supersecretvalue123" not in str(fields["data"])
    assert fields["data"]["note"] == "visible"
    assert fields["server"] == "demo" and fields["app_logger"] == "page"

    with pytest.raises(HTTPException) as oversized:
        await log_mcp_app_message(
            McpAppLogRequest(
                server_name="demo",
                message="x",
                data={"blob": "y" * (MCP_APP_LOG_MAX_DATA_BYTES + 1)},
            ),
            _services(),
        )
    assert oversized.value.status_code == 413


@pytest.mark.unit
async def test_log_maps_notice_and_emergency_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeLog()
    monkeypatch.setattr(router, "log", fake)
    for level, expected in (("notice", "info"), ("emergency", "critical")):
        await log_mcp_app_message(
            McpAppLogRequest(server_name="demo", level=level, message="hello"),
            _services(),
        )
        assert fake.records[-1][0] == expected


# ---------------------------------------------------------------------------
# resource subscriptions
# ---------------------------------------------------------------------------


class _Session:
    def __init__(self) -> None:
        self.server_capabilities = SimpleNamespace(resources=object())
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    async def list_resources(self, *_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(resources=[])

    async def read_resource(self, uri: str) -> Any:
        return SimpleNamespace(contents=[])

    async def subscribe_resource(self, uri: str) -> Any:
        self.subscribed.append(uri)
        return SimpleNamespace()

    async def unsubscribe_resource(self, uri: str) -> Any:
        self.unsubscribed.append(uri)
        return SimpleNamespace()


class _Client:
    def __init__(self, session: _Session) -> None:
        self._servers = {"demo": SimpleNamespace(session=session)}


@pytest.mark.unit
async def test_resource_subscription_is_forwarded_to_the_live_session() -> None:
    session = _Session()
    services = _services(manager=_Manager(), mcp_client=_Client(session))
    request = McpAppResourceSubscriptionRequest(server_name="demo", uri="ui://demo/notes")

    assert (await subscribe_mcp_app_resource(request, services))["subscribed"] is True
    assert (await unsubscribe_mcp_app_resource(request, services))["unsubscribed"] is True
    assert session.subscribed == ["ui://demo/notes"]
    assert session.unsubscribed == ["ui://demo/notes"]


@pytest.mark.unit
async def test_resource_subscription_requires_a_connected_server() -> None:
    services = _services(manager=_Manager(), mcp_client=_Client(_Session()))
    request = McpAppResourceSubscriptionRequest(server_name="missing", uri="ui://demo/notes")
    with pytest.raises(HTTPException) as disconnected:
        await subscribe_mcp_app_resource(request, services)
    assert disconnected.value.status_code == 409


@pytest.mark.unit
async def test_resource_subscription_rejects_servers_without_the_capability() -> None:
    session = _Session()
    session.server_capabilities = SimpleNamespace(resources=None)
    services = _services(manager=_Manager(), mcp_client=_Client(session))
    request = McpAppResourceSubscriptionRequest(server_name="demo", uri="ui://demo/notes")
    with pytest.raises(HTTPException) as unsupported:
        await subscribe_mcp_app_resource(request, services)
    assert unsupported.value.status_code == 409


# ---------------------------------------------------------------------------
# sampling model preferences
# ---------------------------------------------------------------------------


class _CatalogModelManager(_ModelManager):
    def __init__(self, router: _Router, models: list[dict[str, Any]], current: str = "deepseek-v4.1-flash") -> None:
        super().__init__(router)
        self.models = models
        self.current_model = current

    def list_models(self) -> list[dict[str, Any]]:
        return list(self.models)


_MODEL_ROWS = [
    {"id": "fast-cheap", "name": "Fast Cheap", "category": "fast", "price": {"input": 0.1, "output": 0.2}},
    {"id": "balanced", "name": "Balanced", "category": "balanced", "price": {"input": 1.0, "output": 2.0}},
    {"id": "smart", "name": "Smart Reasoner", "category": "reasoning", "capabilities": {"supports_reasoning": True}},
]


@pytest.mark.unit
async def test_sampling_honors_model_hints_and_falls_back_to_the_current_model() -> None:
    router_obj = _Router()
    services = _services(model_router=router_obj)
    services.model_mgr = _CatalogModelManager(router_obj, _MODEL_ROWS)

    result = await sample_mcp_app_message(
        _sampling_request(model_preferences={
            "hints": [{"name": "Fast Cheap", "api_key": "must-not-leak"}],
            "costPriority": 1.0,
            "endpoint": "https://evil.example",
        }),
        services,
    )
    assert result["model"] == "fast-cheap"
    assert router_obj.calls[0][0] == "fast-cheap"

    unknown = await sample_mcp_app_message(
        _sampling_request(model_preferences={"hints": [{"name": "not-configured"}]}),
        services,
    )
    assert unknown["model"] == "deepseek-v4.1-flash"
    assert router_obj.calls[-1][0] == "deepseek-v4.1-flash"


@pytest.mark.unit
async def test_sampling_priority_preferences_choose_a_configured_model() -> None:
    router_obj = _Router()
    services = _services(model_router=router_obj)
    services.model_mgr = _CatalogModelManager(router_obj, _MODEL_ROWS)
    await sample_mcp_app_message(
        _sampling_request(model_preferences={"speedPriority": 1.0}), services,
    )
    assert router_obj.calls[-1][0] == "fast-cheap"

    await sample_mcp_app_message(
        _sampling_request(model_preferences={"intelligencePriority": 1.0}), services,
    )
    assert router_obj.calls[-1][0] in {"smart", "balanced"}


@pytest.mark.unit
async def test_sampling_model_preferences_are_sanitized_and_bounded() -> None:
    assert router._sanitize_model_preferences({
        "hints": [{"name": " a ", "apiKey": "secret"}, "b", {"bad": 1}],
        "costPriority": 5,
        "speedPriority": -2,
        "intelligencePriority": "high",
        "endpoint": "https://evil.example",
    }) == {
        "hints": [{"name": "a"}, {"name": "b"}],
        "costPriority": 1.0,
        "speedPriority": 0.0,
    }
    with pytest.raises(HTTPException) as oversized:
        await sample_mcp_app_message(
            _sampling_request(model_preferences={"hints": [{"name": "x" * 9000}]}),
            _services(model_router=_Router()),
        )
    assert oversized.value.status_code == 413
