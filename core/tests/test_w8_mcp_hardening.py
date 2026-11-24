"""W8-2: MCP hardening — OAuth 2.1/PKCE, resource event, legacy double-connect.

Every test is ``@pytest.mark.unit`` because the default ``addopts = "-m unit"``
silently deselects unmarked tests.  The OAuth round-trip uses real loopback
sockets (a threaded mock authorization server plus the production callback
listener) but no external network and no external MCP process.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def _urlopen_loopback(url: str, data: Any = None, timeout: float | None = None):
    """Open a loopback URL without the host's HTTP_PROXY.

    This machine exports a system proxy; urllib honours it even for
    127.0.0.1, and the proxy answers 502 for loopback. The OAuth callback
    listener is a real loopback socket, so the test must dial it directly.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, data=data, timeout=timeout)
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from atlas.api import event_names
from atlas.api.app_services import AppServices
from atlas.mcp.legacy_view import McpManagerLegacyView
from atlas.mcp.manager import default_path_owned_by_manager
from atlas.mcp.oauth import (
    LocalCredentialSource,
    OAuthCredentialManager,
    OAuthError,
    local_credential_source,
)
from atlas.mcp.oauth_flow import (
    AuthorizationServerMetadata,
    LoopbackCallbackReceiver,
    OAuthAuthorizationFlow,
    OAuthCallbackTimeoutError,
    OAuthDiscoveryError,
    OAuthPKCEError,
    PKCEParameters,
    authorize_mcp_server,
    build_authorization_url,
    discover_authorization_server_metadata,
    discover_protected_resource_metadata,
    protected_resource_discovery_urls,
    register_client,
    select_code_challenge_method,
)
from atlas.mcp.resources import McpResourceChange
from atlas.mcp.startup import (
    MCP_RESOURCE_EVENT,
    MCP_RESOURCE_LEGACY_EVENT,
    McpResourceEventBridge,
    autostart_mcp_manager,
)
from atlas.models.credential_store import LocalCredentialStore
from atlas.tools.mcp_client import MCPClient, MCPServerConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_EVENTS_TS = _REPO_ROOT / "frontend/src/renderer/services/runtimeEvents.ts"
_RUNTIME_TS = _REPO_ROOT / "frontend/src/types/runtime.ts"
_DOTTED = re.compile(r"'([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)'")

_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# ---------------------------------------------------------------------------
# Mock authorization server (threaded, loopback only)
# ---------------------------------------------------------------------------


class _MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.oidc_only = False
        self.bad_issuer = False
        self.metadata_requests: list[str] = []
        self.protected_requests: list[str] = []
        self.registration_requests: list[dict[str, Any]] = []
        self.authorize_requests: list[dict[str, str]] = []
        self.token_requests: list[dict[str, str]] = []
        self.challenges: dict[str, str] = {}
        self.codes_issued = 0
        self.redirect_uris: list[str] = []
        self.tokens_issued = 0


def _make_handler(state: _MockState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *_args: Any) -> None:  # keep pytest output clean
            return

        @property
        def base_url(self) -> str:
            host, port = self.server.server_address[:2]
            return f"http://{host}:{port}"

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _metadata(self) -> dict[str, Any]:
            host, port = self.server.server_address[:2]
            issuer = "http://127.0.0.1:1" if state.bad_issuer else f"http://{host}:{port}"
            return {
                "issuer": issuer,
                "authorization_endpoint": f"{self.base_url}/authorize",
                "token_endpoint": f"{self.base_url}/token",
                "registration_endpoint": f"{self.base_url}/register",
                "scopes_supported": ["mcp:read", "mcp:write"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
            }

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            parsed = urlsplit(self.path)
            with state.lock:
                state.metadata_requests.append(self.path)
            if parsed.path.startswith("/.well-known/oauth-protected-resource"):
                with state.lock:
                    state.protected_requests.append(self.path)
                host, port = self.server.server_address[:2]
                self._json(200, {
                    "resource": f"http://{host}:{port}",
                    "authorization_servers": [self.base_url],
                    "scopes_supported": ["mcp:read", "mcp:write"],
                })
                return
            if parsed.path == "/.well-known/oauth-authorization-server":
                if state.oidc_only:
                    self.send_response(404)
                    self.end_headers()
                    return
                self._json(200, self._metadata())
                return
            if parsed.path == "/.well-known/openid-configuration":
                self._json(200, self._metadata())
                return
            if parsed.path == "/authorize":
                params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                with state.lock:
                    state.authorize_requests.append(params)
                missing = [
                    name
                    for name in (
                        "response_type", "client_id", "redirect_uri",
                        "state", "code_challenge", "code_challenge_method",
                    )
                    if not params.get(name)
                ]
                if missing or params.get("response_type") != "code":
                    self._json(400, {"error": "invalid_request", "missing": missing})
                    return
                if params.get("code_challenge_method") != "S256":
                    self._json(400, {"error": "invalid_request"})
                    return
                with state.lock:
                    state.codes_issued += 1
                    code = f"code-{state.codes_issued}"
                    state.challenges[code] = params["code_challenge"]
                    state.redirect_uris.append(params["redirect_uri"])
                location = (
                    f"{params['redirect_uri']}?code={code}"
                    f"&state={urllib.parse.quote(params['state'])}"
                )
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            parsed = urlsplit(self.path)
            if parsed.path == "/register":
                payload = json.loads(raw.decode("utf-8"))
                with state.lock:
                    state.registration_requests.append(payload)
                self._json(201, {
                    "client_id": "atlas-test-client",
                    "client_secret": "atlas-test-secret",
                    "token_endpoint_auth_method": "none",
                    "redirect_uris": payload.get("redirect_uris", []),
                })
                return
            if parsed.path == "/token":
                params = {
                    key: values[0]
                    for key, values in parse_qs(raw.decode("utf-8")).items()
                }
                with state.lock:
                    state.token_requests.append(params)
                    challenge = state.challenges.get(params.get("code", ""))
                verifier = params.get("code_verifier", "")
                computed = base64.urlsafe_b64encode(
                    hashlib.sha256(verifier.encode("ascii")).digest()
                ).rstrip(b"=").decode("ascii")
                if (
                    not challenge
                    or computed != challenge
                    or not params.get("client_id")
                    or params.get("grant_type") != "authorization_code"
                ):
                    self._json(400, {"error": "invalid_grant"})
                    return
                with state.lock:
                    state.tokens_issued += 1
                    number = state.tokens_issued
                self._json(200, {
                    "access_token": f"access-token-{number}",
                    "refresh_token": f"refresh-token-{number}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "mcp:read",
                })
                return
            self.send_response(404)
            self.end_headers()

    return Handler


class MockAuthorizationServer:
    def __init__(self) -> None:
        self.state = _MockState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> MockAuthorizationServer:
        self.thread.start()
        return self

    def __exit__(self, *_exc_info: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5.0)

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# PKCE S256
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_pkce_s256_matches_rfc7636_reference_vector() -> None:
    params = PKCEParameters.from_verifier(_VERIFIER)
    assert params.code_challenge == _CHALLENGE
    assert params.verify(_CHALLENGE)
    assert _VERIFIER not in repr(params)
    assert "code_verifier" not in repr(params)

    generated = PKCEParameters.generate()
    assert 43 <= len(generated.code_verifier) <= 128
    assert generated.code_challenge == base64.urlsafe_b64encode(
        hashlib.sha256(generated.code_verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")


@pytest.mark.unit
def test_pkce_s256_rejects_wrong_verifier_and_malformed_pairs() -> None:
    params = PKCEParameters.generate()
    assert not params.verify("A" * 43)
    assert not params.verify("")
    # A verifier/challenge pair that does not hash together is not constructible.
    with pytest.raises(OAuthPKCEError):
        PKCEParameters(code_verifier=params.code_verifier, code_challenge="A" * 43)
    with pytest.raises(OAuthPKCEError):
        PKCEParameters.from_verifier("too-short")
    with pytest.raises(OAuthPKCEError):
        PKCEParameters.from_verifier("x" * 42 + "!")


@pytest.mark.unit
def test_pkce_refuses_plaintext_downgrade() -> None:
    metadata = AuthorizationServerMetadata(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
        code_challenge_methods_supported=("plain",),
    )
    with pytest.raises(OAuthPKCEError):
        select_code_challenge_method(metadata)
    with pytest.raises(OAuthPKCEError):
        build_authorization_url(
            metadata,
            client_id="client",
            redirect_uri="http://127.0.0.1:43210/callback",
            state="state-value",
            pkce=PKCEParameters.generate(),
        )

    s256 = AuthorizationServerMetadata(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
        code_challenge_methods_supported=("S256", "plain"),
    )
    url = build_authorization_url(
        s256,
        client_id="client",
        redirect_uri="http://127.0.0.1:43210/callback",
        state="state-value",
        pkce=PKCEParameters.generate(),
        scope="mcp:read",
    )
    query = parse_qs(urlsplit(url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-value"]
    assert query["scope"] == ["mcp:read"]


@pytest.mark.unit
def test_oauth_urls_require_https_except_loopback() -> None:
    metadata = AuthorizationServerMetadata(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
    )
    from atlas.mcp.oauth_flow import OAuthConfigError, validate_oauth_url

    assert validate_oauth_url("https://auth.example.test/token")
    assert validate_oauth_url("http://127.0.0.1:8765/token")
    assert validate_oauth_url("http://localhost:8765/token")
    with pytest.raises(OAuthConfigError):
        validate_oauth_url("http://auth.example.test/token")
    with pytest.raises(OAuthConfigError):
        validate_oauth_url("ftp://auth.example.test/token")
    assert metadata.issuer.startswith("https://")


# ---------------------------------------------------------------------------
# Metadata discovery + dynamic registration
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_metadata_discovery_falls_back_to_openid_configuration() -> None:
    with MockAuthorizationServer() as server:
        server.state.oidc_only = True
        metadata = _run(discover_authorization_server_metadata(server.base_url))
        assert metadata.issuer == server.base_url
        assert metadata.authorization_endpoint == f"{server.base_url}/authorize"
        assert metadata.token_endpoint == f"{server.base_url}/token"
        assert metadata.registration_endpoint == f"{server.base_url}/register"
        assert metadata.supports_s256 is True
        assert server.state.metadata_requests == [
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ]


@pytest.mark.unit
def test_protected_resource_metadata_discovers_authorization_server() -> None:
    with MockAuthorizationServer() as server:
        server_url = f"{server.base_url}/mcp"
        assert protected_resource_discovery_urls(server_url) == (
            f"{server.base_url}/.well-known/oauth-protected-resource/mcp",
            f"{server.base_url}/.well-known/oauth-protected-resource",
        )
        metadata = _run(discover_protected_resource_metadata(server_url))
        assert metadata is not None
        assert metadata.authorization_servers == (server.base_url,)
        assert metadata.scopes_supported == ("mcp:read", "mcp:write")
        assert server.state.protected_requests == [
            "/.well-known/oauth-protected-resource/mcp",
        ]


@pytest.mark.unit
def test_metadata_discovery_rejects_mismatched_issuer() -> None:
    with MockAuthorizationServer() as server:
        server.state.bad_issuer = True
        with pytest.raises(OAuthDiscoveryError):
            _run(discover_authorization_server_metadata(server.base_url))


@pytest.mark.unit
def test_dynamic_client_registration_rfc7591() -> None:
    with MockAuthorizationServer() as server:
        metadata = _run(discover_authorization_server_metadata(server.base_url))
        registered = _run(register_client(
            metadata,
            redirect_uri="http://127.0.0.1:54321/mcp/oauth/callback",
            client_name="Atlas",
            scope="mcp:read",
        ))
        assert registered.client_id == "atlas-test-client"
        assert registered.client_secret == "atlas-test-secret"
        assert registered.token_endpoint_auth_method == "none"
        assert "client_secret" not in repr(registered)
        sent = server.state.registration_requests[0]
        assert sent["client_name"] == "Atlas"
        assert sent["redirect_uris"] == ["http://127.0.0.1:54321/mcp/oauth/callback"]
        assert sent["grant_types"] == ["authorization_code", "refresh_token"]
        assert sent["response_types"] == ["code"]
        assert sent["token_endpoint_auth_method"] == "none"
        assert sent["scope"] == "mcp:read"


@pytest.mark.unit
def test_dynamic_registration_requires_an_advertised_endpoint() -> None:
    from atlas.mcp.oauth_flow import OAuthRegistrationError

    metadata = AuthorizationServerMetadata(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
    )
    with pytest.raises(OAuthRegistrationError):
        _run(register_client(metadata, redirect_uri="http://127.0.0.1:1/cb"))


# ---------------------------------------------------------------------------
# Loopback callback listener (real socket, loopback only)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_loopback_callback_validates_state_and_binds_loopback() -> None:
    async def scenario() -> None:
        receiver = LoopbackCallbackReceiver(state="expected-state", timeout=5.0)
        await receiver.start()
        try:
            sockets = receiver._server.sockets  # type: ignore[union-attr]
            assert sockets and sockets[0].getsockname()[0] == "127.0.0.1"
            assert receiver.port > 0
            assert receiver.redirect_uri.startswith("http://127.0.0.1:")

            def fetch(url: str) -> tuple[int, bytes]:
                try:
                    with _urlopen_loopback(url, timeout=5.0) as response:
                        return response.status, response.read()
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.read()

            bad = await asyncio.to_thread(
                fetch, f"{receiver.redirect_uri}?state=wrong&code=abc",
            )
            assert bad[0] == 400
            duplicate = await asyncio.to_thread(
                fetch,
                f"{receiver.redirect_uri}?state=expected-state&state=expected-state&code=abc",
            )
            assert duplicate[0] == 400
            both = await asyncio.to_thread(
                fetch,
                f"{receiver.redirect_uri}?state=expected-state&code=abc&error=denied",
            )
            assert both[0] == 400

            good = await asyncio.to_thread(
                fetch, f"{receiver.redirect_uri}?state=expected-state&code=the-code",
            )
            assert good[0] == 200
            outcome = await receiver.wait(1.0)
            assert outcome.code == "the-code"
            assert outcome.state == "expected-state"

            again = await asyncio.to_thread(
                fetch, f"{receiver.redirect_uri}?state=expected-state&code=second",
            )
            assert again[0] == 410
        finally:
            await receiver.close()

    _run(scenario())


@pytest.mark.unit
def test_loopback_callback_timeout_and_cleanup() -> None:
    async def scenario() -> None:
        receiver = LoopbackCallbackReceiver(state="state", timeout=5.0)
        await receiver.start()
        port = receiver.port
        try:
            with pytest.raises(OAuthCallbackTimeoutError):
                await receiver.wait(0.05)
        finally:
            await receiver.close()
        # The listener is gone: the port refuses connections and the flow can
        # mint another listener without leaking the first socket.
        with pytest.raises(OSError):
            await asyncio.to_thread(
                _urlopen_loopback,
                f"http://127.0.0.1:{port}/mcp/oauth/callback?state=state&code=x",
                None,
                1.0,
            )

    _run(scenario())


@pytest.mark.unit
def test_authorization_cancellation_closes_the_loopback_listener() -> None:
    opened: list[str] = []

    async def scenario() -> None:
        with MockAuthorizationServer() as server:
            flow = OAuthAuthorizationFlow(
                server_url="http://127.0.0.1:9999/mcp",
                credentials=OAuthCredentialManager(
                    server_url="http://127.0.0.1:9999/mcp",
                    credential_source=local_credential_source("w8-cancel"),
                    record_key="mcp-oauth/w8-cancel",
                    server_name="w8-cancel",
                ),
                opener=lambda url: opened.append(url),
                timeout=30.0,
            )
            task = asyncio.create_task(flow.authorize(authorization_server=server.base_url))
            for _ in range(200):
                if opened:
                    break
                await asyncio.sleep(0.01)
            assert opened, "the browser opener was never asked to open the authorization URL"
            query = parse_qs(urlsplit(opened[0]).query)
            redirect = query["redirect_uri"][0]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # The cancellation path must release the loopback socket, not leave
            # a listener holding a random port until process exit.
            with pytest.raises(OSError):
                await asyncio.to_thread(
                    _urlopen_loopback,
                    f"{redirect}?state=late&code=late",
                    None,
                    1.0,
                )

    _run(scenario())


# ---------------------------------------------------------------------------
# Full authorization-code flow: discovery -> DCR -> browser -> callback -> token
# ---------------------------------------------------------------------------


def _opener_using_urllib(url: str) -> bytes:
    """Stand-in browser: follow the AS redirect and read the callback page."""
    with _urlopen_loopback(url, timeout=10.0) as response:
        return response.read()


@pytest.mark.unit
def test_full_loopback_oauth_flow_persists_grant_to_local_credential_store(tmp_path: Path) -> None:
    store = LocalCredentialStore(
        tmp_path / ".credentials.yaml",
        environment={},
        project_env_path=tmp_path / "absent-project.env",
        user_env_path=tmp_path / "absent-user.env",
    )
    record_key = "mcp-oauth/w8-2"

    with MockAuthorizationServer() as server:
        server_url = f"{server.base_url}/mcp"
        manager = OAuthCredentialManager(
            server_url=server_url,
            credential_source=LocalCredentialSource(store, record_key=record_key),
            record_key=record_key,
            server_name="w8-2",
        )
        flow = OAuthAuthorizationFlow(
            server_url=server_url,
            credentials=manager,
            opener=_opener_using_urllib,
            timeout=10.0,
        )
        # No explicit authorization_server: the flow must discover it through
        # RFC 9728 protected-resource metadata, then RFC 8414 AS metadata.
        grant = _run(flow.authorize(scope="mcp:read"))

        assert server.state.protected_requests == [
            "/.well-known/oauth-protected-resource/mcp",
        ]
        assert len(server.state.registration_requests) == 1
        assert len(server.state.authorize_requests) == 1
        authorize = server.state.authorize_requests[0]
        assert authorize["code_challenge_method"] == "S256"
        assert authorize["client_id"] == "atlas-test-client"
        assert authorize["state"]
        redirect = authorize["redirect_uri"]
        assert redirect.startswith("http://127.0.0.1:")

        assert len(server.state.token_requests) == 1
        token_request = server.state.token_requests[0]
        assert token_request["grant_type"] == "authorization_code"
        assert token_request["client_id"] == "atlas-test-client"
        assert token_request["redirect_uri"] == redirect
        assert token_request["code_verifier"]
        assert token_request["code_verifier"] not in repr(grant)

    assert grant.tokens.access_token == "access-token-1"
    assert grant.tokens.refresh_token == "refresh-token-1"
    assert grant.client_id == "atlas-test-client"
    assert grant.token_endpoint.endswith("/token")

    record = store.read_record(record_key)
    assert record is not None
    payload = record.payload
    assert payload["server_url"] == server_url
    assert payload["tokens"]["access_token"] == "access-token-1"
    assert payload["tokens"]["refresh_token"] == "refresh-token-1"
    assert payload["client_id"] == "atlas-test-client"
    assert "code_verifier" not in json.dumps(payload)

    # The refresh path reads the same record and needs no browser.
    reloaded = OAuthCredentialManager(
        server_url=server_url,
        credential_source=local_credential_source("w8-2", store=store, record_key=record_key),
        record_key=record_key,
        server_name="w8-2",
    )
    assert _run(reloaded.ensure_token()) == "access-token-1"
    rendered = json.dumps(reloaded.status(), default=str)
    assert "access-token-1" not in rendered
    assert "refresh-token-1" not in rendered


@pytest.mark.unit
def test_authorize_mcp_server_entry_point_uses_default_credential_record(tmp_path: Path) -> None:
    from atlas.mcp.oauth import default_record_key

    store = LocalCredentialStore(
        tmp_path / ".credentials.yaml",
        environment={},
        project_env_path=tmp_path / "absent-project.env",
        user_env_path=tmp_path / "absent-user.env",
    )
    with MockAuthorizationServer() as server:
        grant = _run(authorize_mcp_server(
            server_name="W8 Default",
            server_url="http://127.0.0.1:9999/mcp",
            store=store,
            authorization_server=server.base_url,
            opener=_opener_using_urllib,
            timeout=10.0,
        ))
    key = default_record_key("W8 Default")
    assert key == "mcp-oauth/w8-default"
    record = store.read_record(key)
    assert record is not None
    assert record.payload["tokens"]["access_token"] == grant.tokens.access_token


@pytest.mark.unit
def test_token_exchange_rejects_wrong_pkce_verifier() -> None:
    with MockAuthorizationServer() as server:
        metadata = _run(discover_authorization_server_metadata(server.base_url))
        server.state.challenges["code-fixed"] = PKCEParameters.generate().code_challenge
        from atlas.mcp.oauth_flow import exchange_authorization_code

        with pytest.raises(OAuthError) as info:
            _run(exchange_authorization_code(
                metadata,
                code="code-fixed",
                pkce=PKCEParameters.generate(),
                client_id="atlas-test-client",
                redirect_uri="http://127.0.0.1:43210/callback",
            ))
        assert info.value.kind.value == "rejected"


# ---------------------------------------------------------------------------
# Legacy default double-connect retirement
# ---------------------------------------------------------------------------


class _CountingClient:
    def __init__(
        self,
        name: str,
        counter: list[str],
        *,
        tools: list[tuple[str, str]] | None = None,
        resource_calls: list[tuple[str, Any]] | None = None,
    ) -> None:
        self.name = name
        self.counter = counter
        self.tool_specs = tools or []
        self.resource_calls = resource_calls if resource_calls is not None else []

    async def connect(self) -> None:
        self.counter.append(self.name)

    async def close(self) -> None:
        return None

    async def list_tools(self) -> dict[str, Any]:
        return {
            "tools": [
                {
                    "name": tool_name,
                    "description": description,
                    "inputSchema": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                    },
                }
                for tool_name, description in self.tool_specs
            ],
        }

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        return name

    async def list_resources(self, cursor: str | None = None) -> dict[str, Any]:
        self.resource_calls.append(("list_resources", cursor))
        return {
            "resources": [
                {
                    "uri": f"res://{self.name}",
                    "name": f"{self.name} resource",
                    "mimeType": "text/plain",
                },
            ],
            "nextCursor": None,
        }

    async def list_resource_templates(self, cursor: str | None = None) -> dict[str, Any]:
        self.resource_calls.append(("list_resource_templates", cursor))
        return {"resourceTemplates": [], "nextCursor": None}

    async def read_resource(self, uri: str) -> dict[str, Any]:
        self.resource_calls.append(("read_resource", uri))
        return {
            "contents": [
                {"uri": uri, "mimeType": "text/plain", "text": f"text:{uri}"},
            ],
        }

    def set_resource_change_handler(self, handler: Any) -> None:
        return None


class _FakeRegistry:
    def __init__(self) -> None:
        self.entries: dict[str, Any] = {}

    def register(self, name: str, toolset: str, schema: dict, handler: Any, **kwargs: Any) -> None:
        self.entries[name] = SimpleNamespace(
            name=name, toolset=toolset, schema=schema, handler=handler,
        )

    def snapshot_registration(self, name: str, scope: str | None = None) -> Any:
        return self.entries.get(name)

    def get_entry(self, name: str, scope: str | None = None) -> Any:
        return self.entries.get(name)

    def restore_registration(
        self, name: str, entry: Any, _old: Any, scope: str | None = None,
    ) -> bool:
        if self.entries.get(name) is entry:
            self.entries.pop(name, None)
            return True
        return False

    def get_all_tool_names(self) -> list[str]:
        return sorted(self.entries)


@pytest.mark.unit
def test_default_startup_spawns_each_mcp_server_once() -> None:
    counter: list[str] = []
    configs = [
        MCPServerConfig(name="alpha", command="alpha"),
        MCPServerConfig(name="beta", command="beta"),
    ]

    async def scenario() -> None:
        legacy = MCPClient()
        services = SimpleNamespace(mcp_manager=None, mcp_client=legacy)
        report = await autostart_mcp_manager(
            services,
            config={
                "tools": {
                    "servers": {
                        "alpha": {"transport": "stdio", "command": "alpha"},
                        "beta": {"transport": "stdio", "command": "beta"},
                    },
                },
            },
            registry=_FakeRegistry(),
            client_factory=lambda connection: _CountingClient(connection.name, counter),
        )
        assert report.failed == {}
        assert report.legacy_view_bound is True
        assert sorted(counter) == ["alpha", "beta"]
        manager = services.mcp_manager
        assert default_path_owned_by_manager() is True
        view = services.mcp_client
        assert isinstance(view, McpManagerLegacyView)
        assert view.legacy_client is legacy

        connect = AsyncMock()
        with patch("atlas.tools.mcp_client._parse_server_configs", return_value=configs), \
                patch.object(legacy, "_connect_server", connect):
            await legacy.start()
            assert connect.await_count == 0
            statuses = {item["name"]: item for item in legacy.get_runtime_status()["servers"]}
            assert statuses["alpha"]["state"] == "external"
            assert statuses["alpha"]["connected"] is False
            assert "McpManager" in statuses["alpha"]["blocking_reason"]

            # The explicit compatibility escape hatch still connects.
            await legacy.start(connect_configured=True)
            while legacy._startup_tasks:
                await asyncio.sleep(0)
            assert connect.await_count == 2

        await manager.shutdown()
        assert default_path_owned_by_manager() is False
        # After the manager releases the path, the legacy default path works.
        with patch("atlas.tools.mcp_client._parse_server_configs", return_value=configs), \
                patch.object(legacy, "_connect_server", AsyncMock()) as connect_again:
            await legacy.start(connect_configured=None)
            while legacy._startup_tasks:
                await asyncio.sleep(0)
            assert connect_again.await_count == 2

    _run(scenario())


# ---------------------------------------------------------------------------
# Manager-backed legacy compatibility view
# ---------------------------------------------------------------------------

_VIEW_TOOLS: dict[str, list[tuple[str, str]]] = {
    "alpha": [("echo", "Echo tool"), ("wipe", "Wipe tool")],
    "beta": [("ping", "Ping tool")],
}


async def _boot_view(
    counter: list[str],
    clients: dict[str, _CountingClient],
    resource_calls: dict[str, list[tuple[str, Any]]],
    *,
    legacy_client: Any = None,
) -> Any:
    services = AppServices()
    services.mcp_client = legacy_client

    def factory(connection: Any) -> _CountingClient:
        client = _CountingClient(
            connection.name,
            counter,
            tools=_VIEW_TOOLS.get(connection.name),
            resource_calls=resource_calls.setdefault(connection.name, []),
        )
        clients[connection.name] = client
        return client

    report = await autostart_mcp_manager(
        services,
        config={
            "tools": {
                "servers": {
                    "alpha": {"transport": "stdio", "command": "alpha"},
                    "beta": {"transport": "stdio", "command": "beta"},
                },
            },
        },
        registry=_FakeRegistry(),
        client_factory=factory,
    )
    assert report.failed == {}
    assert report.legacy_view_bound is True
    return services


@pytest.mark.unit
def test_legacy_view_lists_manager_servers_and_tools() -> None:
    counter: list[str] = []
    clients: dict[str, _CountingClient] = {}
    resource_calls: dict[str, list[tuple[str, Any]]] = {}

    async def scenario() -> None:
        services = await _boot_view(counter, clients, resource_calls)
        view = services.mcp_client
        assert isinstance(view, McpManagerLegacyView)
        assert set(view.get_server_names()) == {"alpha", "beta"}
        assert view.get_configured_server_names() == ["alpha", "beta"]
        assert view.connected is True

        tools = view.list_tools()
        assert {(tool.server_name, tool.name) for tool in tools} == {
            ("alpha", "echo"), ("alpha", "wipe"), ("beta", "ping"),
        }
        assert view.tool_count == 3
        assert [tool.name for tool in view.get_server_tools("alpha")] == ["echo", "wipe"]
        assert all(
            tool.qualified_name == f"{tool.server_name}__{tool.name}" for tool in tools
        )
        assert all(tool.input_schema["type"] == "object" for tool in tools)
        assert view.get_tool("alpha__echo").description == "Echo tool"
        assert view.get_tool("missing__tool") is None
        assert {
            item["function"]["name"] for item in view.get_tools_for_llm()
        } == {"alpha__echo", "alpha__wipe", "beta__ping"}

        # The view never owns the connections: its stop() is a deliberate no-op.
        await view.stop()
        await view.shutdown()
        assert set(view.get_server_names()) == {"alpha", "beta"}
        await services.mcp_manager.shutdown()

    _run(scenario())


@pytest.mark.unit
def test_legacy_view_runtime_status_is_renderable() -> None:
    counter: list[str] = []
    clients: dict[str, _CountingClient] = {}
    resource_calls: dict[str, list[tuple[str, Any]]] = {}

    async def scenario() -> None:
        services = await _boot_view(counter, clients, resource_calls)
        status = services.mcp_client.get_runtime_status()
        assert status["available"] is True
        assert status["node_required"] is False
        assert status["blocking_reason"] is None
        assert status["startup_progress"] == []
        rows = {row["name"]: row for row in status["servers"]}
        assert set(rows) == {"alpha", "beta"}
        for name, expected_tools in (("alpha", 2), ("beta", 1)):
            row = rows[name]
            assert row["configured"] is True
            assert row["enabled"] is True
            assert row["transport"] == "stdio"
            assert row["connected"] is True
            assert row["state"] == "running"
            assert row["tool_discovery"] == "complete"
            assert row["tool_count"] == expected_tools
            assert row["blocking_reason"] is None
        await services.mcp_manager.shutdown()

    _run(scenario())


@pytest.mark.unit
def test_legacy_view_session_proxies_resource_calls() -> None:
    counter: list[str] = []
    clients: dict[str, _CountingClient] = {}
    resource_calls: dict[str, list[tuple[str, Any]]] = {}

    async def scenario() -> None:
        services = await _boot_view(counter, clients, resource_calls)
        view = services.mcp_client
        handle = view._servers["alpha"]
        assert handle.session is not None
        assert handle.session.server_capabilities.resources is not None

        page = await handle.session.list_resources()
        assert page.resources[0].uri == "res://alpha"
        assert page.resources[0].name == "alpha resource"
        assert page.resources[0].mimeType == "text/plain"
        assert resource_calls["alpha"][-1] == ("list_resources", None)

        paged = await handle.session.list_resources(params=SimpleNamespace(cursor="cursor-2"))
        assert paged.nextCursor is None
        assert resource_calls["alpha"][-1] == ("list_resources", "cursor-2")

        templates = await handle.session.list_resource_templates()
        assert templates.resourceTemplates == []

        read = await handle.session.read_resource("res://alpha")
        assert read.contents[0].uri == "res://alpha"
        assert read.contents[0].text == "text:res://alpha"
        assert read.contents[0].mimeType == "text/plain"
        assert resource_calls["alpha"][-1] == ("read_resource", "res://alpha")
        await services.mcp_manager.shutdown()

    _run(scenario())


@pytest.mark.unit
def test_legacy_view_disconnect_and_connect_delegate_to_manager() -> None:
    counter: list[str] = []
    clients: dict[str, _CountingClient] = {}
    resource_calls: dict[str, list[tuple[str, Any]]] = {}

    async def scenario() -> None:
        sentinel = MCPClient()
        services = await _boot_view(
            counter, clients, resource_calls, legacy_client=sentinel,
        )
        view = services.mcp_client
        assert isinstance(view, McpManagerLegacyView)
        assert view.legacy_client is sentinel
        manager = services.mcp_manager
        assert manager.list_servers() == ("alpha", "beta")
        before = list(counter)

        await view.disconnect_server("alpha")
        assert counter == before, "disconnect must not spawn another MCP connection"
        assert manager.list_servers() == ("alpha", "beta")
        assert set(view.get_server_names()) == {"beta"}
        rows = {row["name"]: row for row in view.get_runtime_status()["servers"]}
        assert rows["alpha"]["connected"] is False
        assert rows["alpha"]["state"] == "stopped"

        config = view.get_server_config("alpha")
        assert isinstance(config, MCPServerConfig)
        assert config.name == "alpha"
        assert config.command == "alpha"
        assert config.transport == "stdio"

        await view._connect_server(config)
        assert counter == before + ["alpha"]
        assert manager.list_servers() == ("alpha", "beta")
        assert set(view.get_server_names()) == {"alpha", "beta"}

        # Closing the view must not close the manager's live connections.
        await view.shutdown()
        assert set(view.get_server_names()) == {"alpha", "beta"}
        await manager.shutdown()

    _run(scenario())


@pytest.mark.unit
def test_bound_view_keeps_tools_and_resources_routes_working() -> None:
    """The actual shipped routes must read the manager through the view."""
    counter: list[str] = []
    clients: dict[str, _CountingClient] = {}
    resource_calls: dict[str, list[tuple[str, Any]]] = {}
    services = _run(_boot_view(counter, clients, resource_calls))

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from atlas.api.mcp_resources_router import router as resources_router
    from atlas.api.tools_router import router as tools_router

    app = FastAPI()
    app.state.services = services
    app.include_router(tools_router)
    app.include_router(resources_router)
    client = TestClient(app)

    tools_response = client.get("/api/tools")
    assert tools_response.status_code == 200
    tools_body = tools_response.json()
    assert set(tools_body["servers"]) == {"alpha", "beta"}
    assert tools_body["tool_count"] == 3
    assert {item["name"] for item in tools_body["tools"]} == {
        "alpha__echo", "alpha__wipe", "beta__ping",
    }

    resources_response = client.get("/api/mcp/resources")
    assert resources_response.status_code == 200
    resources_body = resources_response.json()
    assert resources_body["available"] is True
    rows = {row["name"]: row for row in resources_body["servers"]}
    assert set(rows) == {"alpha", "beta"}
    assert rows["alpha"]["resources"][0]["uri"] == "res://alpha"
    assert rows["alpha"]["resources"][0]["mime_type"] == "text/plain"

    read_response = client.post(
        "/api/mcp/resources/read",
        json={"server_name": "alpha", "uri": "res://alpha"},
    )
    assert read_response.status_code == 200
    read_body = read_response.json()
    assert read_body["contents"][0]["uri"] == "res://alpha"
    assert read_body["contents"][0]["text"] == "text:res://alpha"

    _run(services.mcp_manager.shutdown())


# ---------------------------------------------------------------------------
# mcp.resource.updated event contract + bridge
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_mcp_resource_updated_event_is_registered_everywhere() -> None:
    assert "mcp.resource.updated" in event_names.DESKTOP_EVENTS
    assert "mcp.resource.updated" in event_names.RENDERER_EVENTS
    assert "mcp.resource.updated" in event_names.TYPED_EVENTS
    # The legacy name stays registered while the renderer timeline handles it.
    assert "mcp.startup.progress" in event_names.DESKTOP_EVENTS
    assert MCP_RESOURCE_EVENT == "mcp.resource.updated"
    assert MCP_RESOURCE_LEGACY_EVENT == "mcp.startup.progress"

    for path in (_RUNTIME_EVENTS_TS, _RUNTIME_TS):
        assert path.is_file(), f"missing {path}"
        literals = set(_DOTTED.findall(path.read_text(encoding="utf-8")))
        assert "mcp.resource.updated" in literals, f"{path} missing the dedicated event"
        assert "mcp.startup.progress" in literals, f"{path} lost the legacy event"


@pytest.mark.unit
def test_resource_bridge_sends_dedicated_event_and_legacy_compat_frame() -> None:
    sent: list[dict[str, Any]] = []

    class Runtime:
        connections = {"conn-1": object()}

        async def send(self, conn_id: str, envelope: dict[str, Any]) -> None:
            sent.append({"conn_id": conn_id, **envelope})

    bridge = McpResourceEventBridge(SimpleNamespace(runtime_mgr=Runtime()))
    outcome = bridge(McpResourceChange(server="mock", uri="res://w8", payload={"v": 1}))
    assert asyncio.iscoroutine(outcome)
    _run(outcome)

    assert [item["event"] for item in sent] == [
        "mcp.resource.updated",
        "mcp.startup.progress",
    ]
    assert sent[0]["event_id"] != sent[1]["event_id"]
    assert sent[0]["data"]["event"]["event_id"] == sent[1]["data"]["event"]["event_id"]
    assert all(item["data"]["kind"] == "resource_changed" for item in sent)
    assert all(item["data"]["uri"] == "res://w8" for item in sent)
    recent = bridge.recent()
    assert recent[0]["server"] == "mock"
    assert recent[0]["uri"] == "res://w8"
    assert recent[0]["kind"] == "resource_changed"
