"""Wave 6 / W6-1: MCP client lifecycle, OAuth, breaker, and approval tests.

Every test is synchronous-friendly (pytest-asyncio auto mode) and uses fake
transports, fake clocks, recording sleeps, and injected token endpoints. There
is no network and no MCP subprocess.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest

from atlas.mcp.client import (
    BreakerState,
    CircuitBreakerPolicy,
    MCPClient,
    MCPConnectionState,
    MCPFailureKind,
    MCPNotReadyError,
    MCPServerSpec,
    MCPToolRisk,
    ReconnectPolicy,
    backoff_delay,
)
from atlas.mcp.oauth import (
    InMemoryCredentialSource,
    LocalCredentialSource,
    OAuthAuthorizationRequiredError,
    OAuthCredentialManager,
    OAuthGrant,
    OAuthRefreshError,
    OAuthTokens,
    bearer_auth_flow,
    default_credential_ref,
    default_record_key,
)
from atlas.mcp.transport import (
    FakeTransport,
    TransportClosedError,
    TransportConfigError,
    TransportServerError,
    TransportTimeoutError,
    TransportUnauthorizedError,
)
from atlas.models.credential_store import GrantRecord, LocalCredentialStore
from atlas.safety.approval_service import ApprovalService

SERVER = "demo"
SERVER_URL = "https://mcp.example.test/rpc"
TOKEN_URL = "https://auth.example.test/token"
RECORD_KEY = "mcp-oauth/demo"
SECRET_VALUE = "sk-w6-FAKE-access-token-0123456789"
REFRESH_VALUE = "sk-w6-FAKE-refresh-token-9876543210"


# ---------------------------------------------------------------------------
# Deterministic scaffolding
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, value: float = 1_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class RecordingSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        # Yield to the loop without spending wall-clock time.
        await asyncio.sleep(0)


class TransportFactory:
    """Returns scripted transports and records the headers handed to each."""

    def __init__(self, transports: list[FakeTransport]) -> None:
        self.transports = list(transports)
        self.headers: list[dict[str, str]] = []

    def __call__(self, headers: dict[str, str]) -> FakeTransport:
        self.headers.append(dict(headers))
        if not self.transports:
            raise AssertionError("transport factory exhausted")
        return self.transports.pop(0)


def tools_payload(tools: list[dict[str, Any]]) -> dict[str, Any]:
    return {"tools": tools}


def read_tool(name: str = "read") -> dict[str, Any]:
    return {
        "name": name,
        "description": "read something",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }


def destructive_tool(name: str = "destroy") -> dict[str, Any]:
    return {
        "name": name,
        "description": "destroy something",
        "inputSchema": {"type": "object"},
        "annotations": {"destructiveHint": True},
    }


def happy_responder(tools: list[dict[str, Any]], *, tool_result: Any = None) -> Any:
    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {"serverInfo": {"name": "fake", "version": "1.0"}}
        if method == "tools/list":
            return tools_payload(tools)
        if method == "tools/call":
            return (
                tool_result
                if tool_result is not None
                else {
                    "content": [{"type": "text", "text": "done"}],
                    "isError": False,
                }
            )
        if method == "ping":
            return {}
        raise AssertionError(f"unexpected method {method!r}")

    return responder


def client_for(
    transport: FakeTransport,
    *,
    tools: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> tuple[MCPClient, TransportFactory]:
    factory = TransportFactory([transport])
    client = MCPClient(SERVER, factory, **kwargs)
    return client, factory


def _make_manager(
    source: InMemoryCredentialSource,
    http_post: Any,
    *,
    client_id: str | None = None,
    refresh_leeway: float = 60.0,
) -> OAuthCredentialManager:
    return OAuthCredentialManager(
        server_url=SERVER_URL,
        credential_source=source,
        token_endpoint=TOKEN_URL,
        client_id=client_id,
        record_key=RECORD_KEY,
        server_name=SERVER,
        http_post=http_post,
        clock=FakeClock(1_000.0),
        refresh_leeway=refresh_leeway,
    )


def _grant_record(*, access: str = "OLD", refresh: str | None = "R1") -> dict[str, Any]:
    tokens: dict[str, Any] = {"access_token": access}
    if refresh is not None:
        tokens["refresh_token"] = refresh
    return {
        "version": 1,
        "type": "mcp-oauth-grant",
        "server_url": SERVER_URL,
        "token_endpoint": TOKEN_URL,
        "tokens": tokens,
    }


class TokenEndpoint:
    """Injected ``http_post``; records calls and returns a fake response."""

    def __init__(
        self,
        payload: dict[str, Any] | None = None,
        *,
        status: int = 200,
        yield_to_loop: bool = True,
    ) -> None:
        self.payload = payload or {
            "access_token": "NEW",
            "refresh_token": "R2",
            "expires_in": 3600,
        }
        self.status = status
        self.calls: list[tuple[str, dict[str, str], dict[str, str]]] = []
        self.yield_to_loop = yield_to_loop

    async def __call__(self, url: str, data: dict[str, str], headers: dict[str, str]) -> Any:
        self.calls.append((url, dict(data), dict(headers)))
        if self.yield_to_loop:
            await asyncio.sleep(0)
        return _FakeResponse(self.status, dict(self.payload))


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return dict(self._payload)


@dataclass
class _Request:
    headers: dict[str, str]


async def _wait_for_pending(service: ApprovalService, count: int = 1) -> list[Any]:
    for _ in range(200):
        pending = service.pending_requests()
        if len(pending) >= count:
            return list(pending)
        await asyncio.sleep(0)
    raise AssertionError(f"approval did not register {count} pending request(s)")


class _ApprovalSpy:
    def __init__(self, outcome: str = "allowed-once") -> None:
        self.calls: list[dict[str, Any]] = []
        self.outcome = outcome

    async def request(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.outcome


# ---------------------------------------------------------------------------
# State machine + lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_happy_path_state_history_and_close() -> None:
    transport = FakeTransport(happy_responder([read_tool()]))
    client, factory = client_for(transport)

    assert await client.connect() is True
    assert client.state == MCPConnectionState.READY.value
    assert [(t.from_state, t.to_state) for t in client.state_history] == [
        ("disconnected", "connecting"),
        ("connecting", "ready"),
    ]
    assert [tool.qualified_name for tool in client.tools] == ["mcp__demo__read"]
    assert client.tools[0].risk is MCPToolRisk.LOW
    assert [call[0] for call in transport.calls] == ["initialize", "tools/list"]

    status = client.status
    assert status.tool_count == 1
    assert status.healthy is True
    assert status.degradation_reason is None
    assert json.loads(json.dumps(status.to_dict()))["state"] == "ready"
    assert factory.headers == [{}]

    result = await client.call_tool("mcp__demo__read", {"query": "x"})
    assert result.code == "ok" and result.is_error is False
    assert result.content == ({"type": "text", "text": "done"},)
    assert result.risk == MCPToolRisk.LOW.value
    assert transport.calls[-1] == ("tools/call", {"name": "read", "arguments": {"query": "x"}})

    await client.close()
    assert client.state == MCPConnectionState.CLOSED.value
    assert client.state_history[-1].to_state == "closed"
    assert transport.close_count == 1


@pytest.mark.unit
async def test_permanent_config_failure_stops_without_reconnecting() -> None:
    transport = FakeTransport(happy_responder([]), start_error=TransportConfigError("bad command"))
    factory = TransportFactory([transport, FakeTransport(happy_responder([]))])
    sleep = RecordingSleep()
    client = MCPClient(SERVER, factory, sleep=sleep)

    assert await client.connect() is False
    assert client.state == MCPConnectionState.FAILED.value
    assert client.status.failure_kind == MCPFailureKind.PERMANENT.value
    assert client.status.reason == "config_error"
    assert sleep.delays == []
    assert [t.to_state for t in client.state_history] == ["connecting", "failed"]
    await client.close()


@pytest.mark.unit
async def test_reconnect_backoff_is_exponential_capped_and_recovers() -> None:
    failing = [
        FakeTransport(happy_responder([]), start_error=TransportClosedError("down")),
        FakeTransport(happy_responder([]), start_error=TransportClosedError("down")),
        FakeTransport(happy_responder([]), start_error=TransportClosedError("down")),
    ]
    good = FakeTransport(happy_responder([read_tool()]))
    factory = TransportFactory([*failing, good])
    sleep = RecordingSleep()
    policy = ReconnectPolicy(
        initial_delay=0.5,
        max_delay=2.0,
        factor=2.0,
        jitter=0.0,
        max_attempts=5,
        reset_after=60.0,
    )
    client = MCPClient(SERVER, factory, reconnect=policy, sleep=sleep)

    assert await client.connect() is False
    assert client.state == MCPConnectionState.RECONNECTING.value
    assert client.status.failure_kind == MCPFailureKind.RECOVERABLE.value
    assert await client.wait_ready() is True
    assert client.state == MCPConnectionState.READY.value
    assert sleep.delays == [0.5, 1.0, 2.0]  # initial failure is not a reconnect delay
    assert len(factory.headers) == 4  # initial + three reconnects

    pairs = [(t.from_state, t.to_state) for t in client.state_history]
    assert pairs[:2] == [("disconnected", "connecting"), ("connecting", "reconnecting")]
    assert ("reconnecting", "connecting") in pairs
    assert pairs[-1] == ("connecting", "ready")
    assert client.status.attempt == 0
    assert client.status.failure_kind is None
    await client.close()


@pytest.mark.unit
def test_backoff_jitter_bounds_and_max_cap() -> None:
    policy = ReconnectPolicy(
        initial_delay=1.0,
        max_delay=10.0,
        factor=3.0,
        jitter=0.5,
        max_attempts=5,
    )
    assert backoff_delay(1, policy, rng=lambda: 0.0) == pytest.approx(0.5)
    assert backoff_delay(1, policy, rng=lambda: 1.0) == pytest.approx(1.5)
    assert backoff_delay(2, policy, rng=lambda: 0.0) == pytest.approx(1.5)
    assert backoff_delay(3, policy, rng=lambda: 1.0) == pytest.approx(10.0)
    assert backoff_delay(9, policy, rng=lambda: 1.0) == pytest.approx(10.0)


@pytest.mark.unit
async def test_reconnect_gives_up_after_max_attempts() -> None:
    transports = [
        FakeTransport(happy_responder([]), start_error=TransportClosedError("down"))
        for _ in range(4)
    ]
    factory = TransportFactory(transports)
    sleep = RecordingSleep()
    policy = ReconnectPolicy(
        initial_delay=0.1,
        max_delay=10.0,
        factor=2.0,
        jitter=0.0,
        max_attempts=2,
        reset_after=60.0,
    )
    client = MCPClient(SERVER, factory, reconnect=policy, sleep=sleep)

    assert await client.connect() is False
    assert await client.wait_ready() is False
    assert client.state == MCPConnectionState.FAILED.value
    assert client.status.reason == "retries_exhausted"
    assert client.status.failure_kind == MCPFailureKind.RECOVERABLE.value
    assert sleep.delays == [0.1, 0.2]
    assert len(factory.headers) == 3  # initial + two reconnects
    await client.close()


@pytest.mark.unit
async def test_close_during_reconnect_stops_the_loop() -> None:
    transports = [
        FakeTransport(happy_responder([]), start_error=TransportClosedError("down"))
        for _ in range(3)
    ]
    factory = TransportFactory(transports)
    gate = asyncio.Event()

    async def blocked_sleep(delay: float) -> None:
        await gate.wait()

    client = MCPClient(
        SERVER,
        factory,
        reconnect=ReconnectPolicy(initial_delay=0.1, max_attempts=3, jitter=0.0),
        sleep=blocked_sleep,
    )
    assert await client.connect() is False
    assert client.state == MCPConnectionState.RECONNECTING.value
    await client.close()
    gate.set()
    await asyncio.sleep(0)
    assert client.state == MCPConnectionState.CLOSED.value
    assert len(factory.headers) == 1


# ---------------------------------------------------------------------------
# OAuth credentials and single-flight refresh
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_concurrent_401s_share_one_refresh() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    assert manager.load() is not None

    tokens = await asyncio.gather(*[manager.handle_unauthorized("OLD") for _ in range(6)])
    assert tokens == ["NEW"] * 6
    assert len(endpoint.calls) == 1
    assert endpoint.calls[0][1]["grant_type"] == "refresh_token"
    assert endpoint.calls[0][1]["refresh_token"] == "R1"
    assert source.records[RECORD_KEY]["tokens"]["access_token"] == "NEW"

    # A late caller carrying the superseded token is served from memory.
    assert await manager.handle_unauthorized("OLD") == "NEW"
    assert len(endpoint.calls) == 1


@pytest.mark.unit
async def test_bearer_auth_flow_injects_header_and_retries_once_on_401() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    request = _Request(headers={})

    flow = bearer_auth_flow(manager, request)
    first = await flow.__anext__()
    assert first.headers["Authorization"] == "Bearer OLD"
    second = await flow.asend(_FakeResponse(401, {}))
    assert second.headers["Authorization"] == "Bearer NEW"
    with pytest.raises(StopAsyncIteration):
        await flow.asend(_FakeResponse(200, {}))
    assert len(endpoint.calls) == 1
    assert manager.auth_rejection_count == 0


@pytest.mark.unit
async def test_bearer_auth_flow_records_final_rejection() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    request = _Request(headers={})

    flow = bearer_auth_flow(manager, request)
    assert (await flow.__anext__()).headers["Authorization"] == "Bearer OLD"
    assert (await flow.asend(_FakeResponse(401, {}))).headers["Authorization"] == "Bearer NEW"
    with pytest.raises(StopAsyncIteration):
        await flow.asend(_FakeResponse(401, {}))
    assert manager.auth_rejection_count == 1
    assert manager.last_auth_rejection_permanent is True
    assert manager.last_auth_rejection_reason == "rejected"


@pytest.mark.unit
async def test_client_recovers_auth_failure_from_sdk_internal_error() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            # The SDK turns an HTTP 401 into this generic JSON-RPC error; the
            # httpx auth flow records the authoritative rejection separately.
            manager.note_auth_rejected(permanent=True, reason="rejected")
            raise TransportServerError(500, "Server returned an error response")
        raise AssertionError(method)

    transport = FakeTransport(responder)
    client, _factory = client_for(transport, auth=manager)
    assert await client.connect() is True
    result = await client.call_tool("mcp__demo__read", {})
    assert result.code == "auth_failed"
    assert result.is_error is True
    assert client.state == MCPConnectionState.FAILED.value
    assert client.status.failure_kind == MCPFailureKind.PERMANENT.value
    await client.close()


@pytest.mark.unit
async def test_client_refreshes_once_and_retries_after_401() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            if manager.cached_token() == "OLD":
                raise TransportUnauthorizedError("expired", token_used="OLD")
            return {"content": [{"type": "text", "text": "refreshed"}], "isError": False}
        raise AssertionError(method)

    transport = FakeTransport(responder)
    client, factory = client_for(transport, auth=manager)
    assert await client.connect() is True
    assert factory.headers[0]["Authorization"] == "Bearer OLD"

    result = await client.call_tool("mcp__demo__read", {})
    assert result.code == "ok"
    assert result.content[0]["text"] == "refreshed"
    assert len(endpoint.calls) == 1
    tool_calls = [call for call in transport.calls if call[0] == "tools/call"]
    assert len(tool_calls) == 2
    await client.close()


@pytest.mark.unit
async def test_client_401_retries_exactly_once_then_fails_permanently() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            raise TransportUnauthorizedError("still rejected", token_used=manager.cached_token())
        raise AssertionError(method)

    transport = FakeTransport(responder)
    client, _factory = client_for(transport, auth=manager)
    assert await client.connect() is True

    result = await client.call_tool("mcp__demo__read", {})
    assert result.code == "auth_failed"
    assert result.is_error is True
    assert len(endpoint.calls) == 1
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 2
    assert client.state == MCPConnectionState.FAILED.value
    assert client.status.failure_kind == MCPFailureKind.PERMANENT.value
    await client.close()


@pytest.mark.unit
async def test_connect_auth_failure_from_sdk_internal_error_is_permanent() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            manager.note_auth_rejected(permanent=True, reason="rejected")
            raise TransportServerError(500, "Server returned an error response")
        raise AssertionError(method)

    transport = FakeTransport(responder)
    factory = TransportFactory([transport])
    sleep = RecordingSleep()
    client = MCPClient(SERVER, factory, auth=manager, sleep=sleep)
    assert await client.connect() is False
    assert client.state == MCPConnectionState.FAILED.value
    assert client.status.failure_kind == MCPFailureKind.PERMANENT.value
    assert client.status.reason == "authorization_required:rejected"
    assert sleep.delays == []
    await client.close()


@pytest.mark.unit
async def test_concurrent_tool_call_401s_share_one_refresh() -> None:
    endpoint = TokenEndpoint()
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    barrier = asyncio.Barrier(2)

    async def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            if manager.cached_token() == "OLD":
                # Hold both callers until each has observed the stale token.
                await barrier.wait()
                raise TransportUnauthorizedError("expired", token_used="OLD")
            return {"content": [{"type": "text", "text": "new-token"}], "isError": False}
        raise AssertionError(method)

    transport = FakeTransport(responder)
    client, _factory = client_for(transport, auth=manager)
    assert await client.connect() is True

    results = await asyncio.wait_for(
        asyncio.gather(
            client.call_tool("mcp__demo__read", {}),
            client.call_tool("mcp__demo__read", {}),
        ),
        2.0,
    )
    assert [result.code for result in results] == ["ok", "ok"]
    assert len(endpoint.calls) == 1
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 4
    await client.close()


@pytest.mark.unit
async def test_authorization_header_injection_from_static_credential_ref() -> None:
    ref = default_credential_ref(SERVER)
    source = InMemoryCredentialSource(refs={ref: "STATIC"})
    transport = FakeTransport(happy_responder([read_tool()]))
    factory = TransportFactory([transport])
    manager = OAuthCredentialManager(
        server_url=SERVER_URL,
        credential_source=source,
        record_key=default_record_key(SERVER),
        credential_ref=ref,
        server_name=SERVER,
    )
    client = MCPClient(SERVER, factory, auth=manager)
    assert await client.connect() is True
    assert factory.headers == [{"Authorization": "Bearer STATIC"}]
    assert manager.has_refresh_token is False
    await client.close()


@pytest.mark.unit
async def test_local_credential_store_round_trip_hides_token_material(tmp_path: Any) -> None:
    store = LocalCredentialStore(
        tmp_path / ".credentials.yaml",
        environment={},
        project_env_path=tmp_path / "absent-project.env",
        user_env_path=tmp_path / "absent-user.env",
    )
    source = LocalCredentialSource(store, record_key=RECORD_KEY)
    manager = OAuthCredentialManager(
        server_url=SERVER_URL,
        credential_source=source,
        token_endpoint=TOKEN_URL,
        record_key=RECORD_KEY,
        server_name=SERVER,
        clock=FakeClock(1_000.0),
    )
    with pytest.raises(OAuthAuthorizationRequiredError):
        await manager.ensure_token()

    manager.store_tokens(
        OAuthTokens(
            access_token=SECRET_VALUE,
            refresh_token=REFRESH_VALUE,
            expires_in=3600,
        )
    )
    record = store.read_record(RECORD_KEY)
    assert isinstance(record, GrantRecord)
    assert record.payload["tokens"]["access_token"] == SECRET_VALUE
    assert record.payload["tokens"]["refresh_token"] == REFRESH_VALUE

    # A second manager reads the persisted grant.
    reloaded = OAuthCredentialManager(
        server_url=SERVER_URL,
        credential_source=LocalCredentialSource(store, record_key=RECORD_KEY),
        token_endpoint=TOKEN_URL,
        record_key=RECORD_KEY,
        server_name=SERVER,
        clock=FakeClock(1_000.0),
    )
    assert await reloaded.ensure_token() == SECRET_VALUE
    rendered = json.dumps(reloaded.status(), default=str)
    assert SECRET_VALUE not in rendered
    assert REFRESH_VALUE not in rendered
    assert SECRET_VALUE not in repr(reloaded.tokens)
    assert REFRESH_VALUE not in repr(reloaded.tokens)

    # A static reference is resolved through LocalCredentialStore.set_ref().
    store.set_ref("ATLAS_MCP_OAUTH_DEMO", "STATIC-FROM-REF")
    static_manager = OAuthCredentialManager(
        server_url=SERVER_URL,
        credential_source=LocalCredentialSource(
            store,
            record_key="mcp-oauth/static",
            ref="ATLAS_MCP_OAUTH_DEMO",
        ),
        record_key="mcp-oauth/static",
        credential_ref="ATLAS_MCP_OAUTH_DEMO",
        server_name=SERVER,
        clock=FakeClock(1_000.0),
    )
    assert await static_manager.ensure_token() == "STATIC-FROM-REF"
    assert static_manager.has_refresh_token is False
    assert static_manager.status()["source"] == "ref"


@pytest.mark.unit
async def test_refresh_failure_is_typed_and_leaves_old_token() -> None:
    endpoint = TokenEndpoint({"error": "invalid_grant"}, status=400)
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    manager.load()
    with pytest.raises(OAuthRefreshError) as info:
        await manager.handle_unauthorized("OLD")
    assert info.value.permanent is True
    assert info.value.kind.value == "rejected"
    assert manager.cached_token() == "OLD"


@pytest.mark.unit
async def test_refresh_server_error_is_transient() -> None:
    endpoint = TokenEndpoint({}, status=503)
    source = InMemoryCredentialSource(records={RECORD_KEY: _grant_record()})
    manager = _make_manager(source, endpoint)
    manager.load()
    with pytest.raises(OAuthRefreshError) as info:
        await manager.handle_unauthorized("OLD")
    assert info.value.permanent is False
    assert info.value.kind.value == "unavailable"
    assert manager.cached_token() == "OLD"
    assert manager.status()["last_error"] == "unavailable"


# ---------------------------------------------------------------------------
# Circuit breaker + health probe
# ---------------------------------------------------------------------------


def _breaker_client(
    responder: Any,
    *,
    clock: FakeClock,
    policy: CircuitBreakerPolicy,
    **kwargs: Any,
) -> tuple[MCPClient, FakeTransport]:
    transport = FakeTransport(responder)
    client, _factory = client_for(
        transport,
        clock=clock,
        breaker=policy,
        tool_timeout=None,
        **kwargs,
    )
    return client, transport


@pytest.mark.unit
async def test_breaker_opens_after_consecutive_timeouts_and_short_circuits() -> None:
    clock = FakeClock()
    state = {"tool_calls": 0}

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            state["tool_calls"] += 1
            raise TransportTimeoutError("slow")
        raise AssertionError(method)

    client, transport = _breaker_client(
        responder,
        clock=clock,
        policy=CircuitBreakerPolicy(failure_threshold=2, reset_timeout=30.0),
    )
    assert await client.connect() is True

    first = await client.call_tool("mcp__demo__read", {})
    second = await client.call_tool("mcp__demo__read", {})
    third = await client.call_tool("mcp__demo__read", {})

    assert first.code == "timeout" and first.degradation_reason == "timeout"
    assert second.code == "timeout"
    assert third.code == "circuit_open"
    assert third.degradation_reason == "circuit_open"
    assert state["tool_calls"] == 2  # the third call never touched the transport
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 2
    assert client.breaker_state == BreakerState.OPEN.value
    assert client.status.consecutive_failures == 2
    assert client.status.degradation_reason == "circuit_open"
    await client.close()


@pytest.mark.unit
async def test_breaker_half_open_probe_recovers_after_reset_window() -> None:
    clock = FakeClock()
    state = {"fail": True}

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            if state["fail"]:
                raise TransportTimeoutError("slow")
            return {"content": [{"type": "text", "text": "recovered"}], "isError": False}
        raise AssertionError(method)

    client, _transport = _breaker_client(
        responder,
        clock=clock,
        policy=CircuitBreakerPolicy(failure_threshold=1, reset_timeout=10.0),
    )
    assert await client.connect() is True
    failed = await client.call_tool("mcp__demo__read", {})
    assert failed.code == "timeout"
    assert client.breaker_state == BreakerState.OPEN.value

    state["fail"] = False
    clock.advance(11.0)
    recovered = await client.call_tool("mcp__demo__read", {})
    assert recovered.code == "ok"
    assert recovered.content[0]["text"] == "recovered"
    assert client.breaker_state == BreakerState.CLOSED.value
    assert client.breaker_history == ("closed", "open", "half_open", "closed")
    assert client.status.consecutive_failures == 0
    await client.close()


@pytest.mark.unit
async def test_health_probe_repairs_an_open_breaker() -> None:
    clock = FakeClock()
    state = {"fail_timeout": True, "ping_fail": True}

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            raise TransportTimeoutError("slow")
        if method == "ping":
            if state["ping_fail"]:
                raise TransportTimeoutError("ping timeout")
            return {}
        raise AssertionError(method)

    client, _transport = _breaker_client(
        responder,
        clock=clock,
        policy=CircuitBreakerPolicy(failure_threshold=1, reset_timeout=30.0),
    )
    assert await client.connect() is True
    assert (await client.call_tool("mcp__demo__read", {})).code == "timeout"
    assert client.breaker_state == BreakerState.OPEN.value

    # An open breaker still admits an explicit health probe; a failure keeps it open.
    failed_probe = await client.health_probe()
    assert failed_probe.ok is False
    assert client.breaker_state == BreakerState.OPEN.value

    state["ping_fail"] = False
    healthy = await client.health_probe()
    assert healthy.ok is True
    assert healthy.breaker_state == BreakerState.CLOSED.value
    assert client.breaker_state == BreakerState.CLOSED.value
    await client.close()


@pytest.mark.unit
async def test_5xx_counts_against_the_breaker_but_4xx_does_not() -> None:
    clock = FakeClock()
    state = {"status": 503}

    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "tools/call":
            raise TransportServerError(state["status"])
        raise AssertionError(method)

    client, _transport = _breaker_client(
        responder,
        clock=clock,
        policy=CircuitBreakerPolicy(failure_threshold=1, reset_timeout=30.0),
    )
    assert await client.connect() is True
    server_error = await client.call_tool("mcp__demo__read", {})
    assert server_error.code == "server_error"
    assert server_error.degradation_reason == "server_error:503"
    assert client.breaker_state == BreakerState.OPEN.value

    # A new client: 4xx is a client/tool problem, not a health signal.
    state["status"] = 400

    def responder_400(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize" or method == "tools/list":
            return responder(method, params)
        raise TransportServerError(400)

    client2, _transport2 = _breaker_client(
        responder_400,
        clock=clock,
        policy=CircuitBreakerPolicy(failure_threshold=1, reset_timeout=30.0),
    )
    assert await client2.connect() is True
    http_error = await client2.call_tool("mcp__demo__read", {})
    assert http_error.code == "http_error"
    assert client2.breaker_state == BreakerState.CLOSED.value
    await client.close()
    await client2.close()


# ---------------------------------------------------------------------------
# Approval linkage
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_destructive_tool_routes_to_approval_service_with_audit() -> None:
    audit: list[dict[str, Any]] = []
    service = ApprovalService(default_policy="ask", audit=audit.append)
    transport = FakeTransport(
        happy_responder(
            [destructive_tool()],
            tool_result={
                "content": [{"type": "text", "text": "removed"}],
                "isError": False,
            },
        )
    )
    client, _factory = client_for(transport, approval_service=service)
    assert await client.connect() is True

    task = asyncio.create_task(
        client.call_tool(
            "mcp__demo__destroy",
            {"target": "thing"},
            call_id="call-1",
            session_id="sess-1",
        )
    )
    pending = await _wait_for_pending(service)
    request = pending[0]
    assert request.tool_name == "mcp__demo__destroy"
    assert request.operation == "mcp_tool_call"
    assert request.risk.value == "high"
    assert request.session_id == "sess-1"
    assert request.call_id == "call-1"
    assert dict(request.arguments) == {"target": "thing"}

    await service.decide(request.id, "allow")
    result = await asyncio.wait_for(task, 1.0)

    assert result.code == "ok"
    assert result.is_error is False
    assert result.approval_outcome == "allowed-once"
    assert result.risk == MCPToolRisk.HIGH.value
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 1

    events = [record["event"] for record in audit]
    assert "requested" in events
    requested = next(record for record in audit if record["event"] == "requested")
    assert requested["tool"] == "mcp__demo__destroy"
    assert requested["risk"] == "high"
    assert requested["operation"] == "mcp_tool_call"
    assert requested["session_id"] == "sess-1"
    assert any(record.get("decision") == "allow" for record in audit)
    assert client.risk_events[-1]["approval_outcome"] == "allowed-once"
    await client.close()


@pytest.mark.unit
async def test_destructive_tool_denial_does_not_execute() -> None:
    audit: list[dict[str, Any]] = []
    service = ApprovalService(default_policy="ask", audit=audit.append)
    transport = FakeTransport(happy_responder([destructive_tool()]))
    client, _factory = client_for(transport, approval_service=service)
    assert await client.connect() is True

    task = asyncio.create_task(client.call_tool("mcp__demo__destroy", {}))
    pending = await _wait_for_pending(service)
    await service.decide(pending[0].id, "deny")
    result = await asyncio.wait_for(task, 1.0)

    assert result.code == "approval_rejected"
    assert result.is_error is True
    assert result.approval_outcome == "rejected"
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 0
    assert client.breaker_state == BreakerState.CLOSED.value
    assert any(record.get("decision") == "deny" for record in audit)
    await client.close()


@pytest.mark.unit
async def test_read_only_tool_never_asks_for_approval() -> None:
    spy = _ApprovalSpy()
    transport = FakeTransport(happy_responder([read_tool()]))
    client, _factory = client_for(transport, approval_service=spy)
    assert await client.connect() is True

    result = await client.call_tool("mcp__demo__read", {})
    assert result.code == "ok"
    assert spy.calls == []
    event = client.risk_events[-1]
    assert event["risk"] == MCPToolRisk.LOW.value
    assert event["approval_required"] is False
    assert event["approval_outcome"] is None
    await client.close()


@pytest.mark.unit
async def test_destructive_tool_without_approval_service_is_allowed_and_classified() -> None:
    transport = FakeTransport(happy_responder([destructive_tool()]))
    client, _factory = client_for(transport)
    assert await client.connect() is True

    result = await client.call_tool("mcp__demo__destroy", {"target": "x"})
    assert result.code == "ok"
    assert result.risk == MCPToolRisk.HIGH.value
    assert result.approval_outcome is None
    assert len([call for call in transport.calls if call[0] == "tools/call"]) == 1
    event = client.risk_events[-1]
    assert event["destructive"] is True
    assert event["approval_required"] is False
    assert event["risk"] == MCPToolRisk.HIGH.value
    await client.close()


# ---------------------------------------------------------------------------
# Specification alignment
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_server_spec_adapts_legacy_config_shape() -> None:
    class LegacyConfig:
        name = SERVER
        transport = "sse"
        command = ""
        args = ["--flag"]
        env = {"A": "1"}
        cwd = None
        url = "http://127.0.0.1:9000/sse"
        headers = {"X-Test": "yes"}
        oauth_scope = "read"

    spec = MCPServerSpec.from_config(LegacyConfig())
    assert spec.name == SERVER
    assert spec.transport == "sse"
    assert spec.args == ("--flag",)
    assert spec.env == {"A": "1"}
    assert spec.headers == {"X-Test": "yes"}
    assert spec.oauth_scope == "read"


@pytest.mark.unit
def test_tool_annotation_mapping_is_conservative() -> None:
    from atlas.mcp.client import tool_from_payload

    both = tool_from_payload(
        SERVER,
        {
            "name": "mixed",
            "annotations": {"readOnlyHint": True, "destructiveHint": True},
        },
    )
    assert both is not None and both.risk is MCPToolRisk.HIGH
    unknown = tool_from_payload(SERVER, {"name": "unknown"})
    assert unknown is not None and unknown.risk is MCPToolRisk.MEDIUM
    assert unknown.destructive is False
    assert tool_from_payload(SERVER, {"name": ""}) is None
    assert tool_from_payload(SERVER, "not-a-tool") is None


@pytest.mark.unit
async def test_oauth_grant_payload_round_trips_without_repr_leaks() -> None:
    grant = OAuthGrant(
        server_url=SERVER_URL,
        tokens=OAuthTokens(
            access_token=SECRET_VALUE,
            refresh_token=REFRESH_VALUE,
            expires_in=60,
        ),
        token_endpoint=TOKEN_URL,
    )
    payload = grant.to_payload()
    restored = OAuthGrant.from_payload(payload, now=1_000.0)
    assert restored.tokens.access_token == SECRET_VALUE
    assert restored.tokens.refresh_token == REFRESH_VALUE
    assert SECRET_VALUE not in repr(grant)
    assert REFRESH_VALUE not in repr(grant)
    # The opaque credential-store payload necessarily carries the token: the
    # secure store is the sanctioned persistence. User-facing views do not.
    assert payload["tokens"]["access_token"] == SECRET_VALUE


@pytest.mark.unit
async def test_manager_facing_discovery_and_resource_methods() -> None:
    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {}
        if method == "tools/list":
            return tools_payload([read_tool()])
        if method == "resources/list":
            return {"resources": [{"uri": "file:///a.txt", "name": "a"}]}
        if method == "resources/templates/list":
            return {"resourceTemplates": [{"uriTemplate": "file:///{path}", "name": "t"}]}
        if method == "resources/read":
            return {"contents": [{"uri": params["uri"], "text": "hello"}]}
        raise AssertionError(method)

    transport = FakeTransport(responder)
    client, _factory = client_for(transport)
    assert await client.connect() is True

    catalog = await client.list_tools()
    entry = catalog["tools"][0]
    assert entry["name"] == "read"
    assert entry["inputSchema"] == {"type": "object", "properties": {}}
    assert entry["annotations"] == {"readOnlyHint": True, "destructiveHint": False}

    resources = await client.list_resources()
    assert resources["resources"][0]["uri"] == "file:///a.txt"
    templates = await client.list_resource_templates()
    assert templates["resourceTemplates"][0]["uriTemplate"] == "file:///{path}"
    payload = await client.read_resource("file:///a.txt")
    assert payload["contents"][0]["text"] == "hello"

    await client.close()
    with pytest.raises(MCPNotReadyError):
        await client.list_resources()
