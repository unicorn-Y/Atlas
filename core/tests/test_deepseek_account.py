"""DeepSeek account sign-in and account reads (DSH-B-F06-CREDENTIALS-01).

Every case runs the real HTTP protocol against a loopback platform mock: the
browser step is performed by the test fetching the authorize URL, which the mock
redirects to the service's own callback listener with the code and state.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.deepseek_account_router import router as deepseek_account_router
from atlas.credentials.deepseek_account import (
    AccountConfig,
    DeepSeekAccountService,
    PlatformAuthError,
    browser_url,
    validate_origin,
)
from atlas.websearch.providers.deepseek import (
    DeepSeekOfficialProvider,
    set_account_token_source,
)
from atlas.websearch.settings import WebSettings

pytestmark = pytest.mark.unit

TOKEN = "acct-token-1"


class FakeStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []

    def read(self, name: str) -> str | None:
        return self.values.get(name)

    def write(self, name: str, value: str, description: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> bool:
        self.deleted.append(name)
        return self.values.pop(name, None) is not None


def _envelope(payload: Any) -> bytes:
    return json.dumps({"code": 0, "data": {"biz_code": 0, "biz_data": payload}}).encode()


class MockPlatform:
    """Loopback DeepSeek platform: auth endpoints, account reads and logout."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.redirect_uri = ""
        self.state = ""
        self.exchanged: list[dict[str, Any]] = []
        self.logout_attempts = 0
        self.logout_failures = 0
        self.reject_tokens: set[str] = set()
        self.notifications = [{
            "id": "n1", "created_at": "2026-11-20T00:00:00Z", "display_until": None,
            "title": "提示", "body": "余额", "actions": [{"label": "查看", "style": "primary",
                                                       "target": {"type": "app_route", "name": "account"}}],
        }]
        platform = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def _send(self, status: int, payload: Any, *, raw: bytes | None = None) -> None:
                body = raw if raw is not None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict[str, Any]:
                length = int(self.headers.get("content-length") or 0)
                if not length:
                    return {}
                try:
                    parsed = json.loads(self.rfile.read(length))
                except ValueError:
                    return {}
                return parsed if isinstance(parsed, dict) else {}

            def _token(self) -> str:
                return str(self.headers.get("x-dsh-auth-token") or "")

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                platform.requests.append(("GET", parsed.path, None))
                if parsed.path == "/dsh/authorize":
                    platform.redirect_uri = platform.redirect_uri or ""
                    query = parse_qs(parsed.query)
                    location = (f"{platform.redirect_uri}?code=CODE-1&state="
                                f"{platform.state or (query.get('state') or [''])[0]}")
                    self.send_response(302)
                    self.send_header("location", location)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                token = self._token()
                if token in platform.reject_tokens or not token:
                    self._send(200, {"code": 40003, "message": "expired"})
                    return
                if parsed.path == "/auth-api/v0/users/current":
                    self._send(200, json.loads(_envelope({
                        "id": "u1", "email": "user@example.dev",
                        "id_profile": {"name": "测试账户", "picture": "https://img.example/a.png"},
                    })))
                    return
                if parsed.path == "/api/v0/users/get_user_summary":
                    self._send(200, json.loads(_envelope({
                        "normal_wallets": [{"currency": "CNY", "balance": "12.50"}],
                        "bonus_wallets": [],
                    })))
                    return
                if parsed.path == "/api/v0/users/notifications/list":
                    self._send(200, json.loads(_envelope({
                        "next_poll_after": 120, "notifications": platform.notifications,
                    })))
                    return
                self._send(404, {"code": 1, "message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                body = self._body()
                platform.requests.append(("POST", parsed.path, body))
                if parsed.path == "/auth-api/v0/dsh/auth_init":
                    platform.redirect_uri = str(body.get("redirect_uri") or "")
                    platform.state = str(body.get("state") or "")
                    self._send(200, json.loads(_envelope({
                        "authorize_url": f"http://127.0.0.1:{platform.port}/dsh/authorize?flow=1",
                        "authorize_id": "a-1", "expires_in": 60,
                    })))
                    return
                if parsed.path == "/auth-api/v0/dsh/auth_exchange":
                    platform.exchanged.append(body)
                    self._send(200, json.loads(_envelope({
                        "token": TOKEN,
                        "authorized_url": f"http://127.0.0.1:{platform.port}/dsh/authorized",
                        "user": {"id": "u1", "email": "user@example.dev"},
                    })))
                    return
                if parsed.path == "/auth-api/v0/users/logout":
                    platform.logout_attempts += 1
                    if platform.logout_attempts <= platform.logout_failures:
                        self._send(500, {"code": 1, "message": "busy"})
                        return
                    self._send(200, json.loads(_envelope({})))
                    return
                if parsed.path == "/api/v0/users/notifications/events":
                    self._send(200, json.loads(_envelope({"accepted": True})))
                    return
                self._send(404, {"code": 1, "message": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def platform() -> Any:
    server = MockPlatform()
    try:
        yield server
    finally:
        server.close()


def _config(platform: MockPlatform, **overrides: Any) -> AccountConfig:
    raw = {
        "platform_origin": platform.origin,
        "harness_origin": platform.origin,
        "inference_origin": platform.origin,
        "allow_loopback_http": True,
        "attempt_timeout": 20.0,
        "logout_delay": 0.01,
    }
    raw.update(overrides)
    return AccountConfig.from_config(raw)


async def _await_phase(service: DeepSeekAccountService, phase: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = service.get_state()
        attempt = state.get("attempt") or {}
        if attempt.get("phase") == phase:
            return state
        await __import__("asyncio").sleep(0.02)
    raise AssertionError(f"phase {phase!r} not reached: {service.get_state()}")


def _visit(url: str) -> None:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            response.read()
    except urllib.error.HTTPError as exc:  # a 204/302 is still a successful browser step
        if exc.code not in {204, 302}:
            raise


@pytest.mark.asyncio
async def test_browser_sign_in_stores_grant_and_account_reads(platform: MockPlatform) -> None:
    store = FakeStore()
    service = DeepSeekAccountService(_config(platform), store=store)
    try:
        view = await service.start_sign_in(locale="zh", login_source="desktop")
        assert view["phase"] in {"initializing", "waiting-browser"}
        state = await _await_phase(service, "waiting-browser")
        authorize_url = state["attempt"]["authorizeUrl"]
        assert authorize_url.startswith(platform.origin + "/dsh/authorize")

        _visit(authorize_url)
        state = await _await_phase(service, "succeeded")
        assert state["status"] == "credential-stored"
        assert service.token_for_inference() == TOKEN
        grant = json.loads(store.values["deepseek_account"])
        assert grant["token"] == TOKEN and grant["issuer"] == platform.origin
        assert "deepseek_account_device" in store.values
        exchange = platform.exchanged[0]
        assert exchange["redirect_uri"].startswith("http://127.0.0.1:")
        assert exchange["code"] == "CODE-1"
        assert len(exchange["code_verifier"]) >= 40

        profile = await service.get_profile()
        assert profile == {"status": "ready", "value": {
            "id": "u1", "name": "测试账户", "avatarUrl": "https://img.example/a.png",
            "contact": "user@example.dev",
        }}
        balance = await service.get_balance()
        assert balance["status"] == "ready"
        assert balance["value"] == [{"currency": "CNY", "balance": "12.50"}]
        notifications = await service.get_notifications()
        assert notifications["nextPollAfter"] == 120.0
        assert notifications["notifications"][0]["id"] == "n1"
        assert await service.report_notification_event("n1", "displayed") is True

        # A platform 401 (or business code 40003) drops exactly the stored grant.
        platform.reject_tokens.add(TOKEN)
        assert await service.get_profile() is None
        assert service.get_state()["status"] == "signed-out"
        assert service.token_for_inference() is None
        assert "deepseek_account" in store.deleted
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_cancel_leaves_no_grant_and_stops_listener(platform: MockPlatform) -> None:
    store = FakeStore()
    service = DeepSeekAccountService(_config(platform), store=store)
    try:
        await service.start_sign_in()
        await _await_phase(service, "waiting-browser")
        state = await service.cancel_sign_in()
        assert state["status"] == "signed-out"
        assert state["attempt"]["phase"] == "cancelled"
        assert "deepseek_account" not in store.values
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_logout_clears_locally_then_retries_revocation(platform: MockPlatform) -> None:
    store = FakeStore()
    service = DeepSeekAccountService(_config(platform), store=store)
    store.write("deepseek_account", json.dumps({"token": TOKEN, "issuer": platform.origin}),
                "grant")
    platform.logout_failures = 1
    try:
        await service.start_sign_in()
        # The stored grant makes state signed-in before any sign-in completes.
        assert service.get_state()["status"] == "credential-stored"
        state = await service.logout()
        assert state["status"] == "signed-out"
        assert "deepseek_account" in store.deleted
        await service.aclose()
        assert platform.logout_attempts >= 2
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_expired_authorization_reports_expired(platform: MockPlatform) -> None:
    store = FakeStore()
    service = DeepSeekAccountService(
        _config(platform, attempt_timeout=0.2, request_timeout=0.2), store=store,
    )
    try:
        await service.start_sign_in()
        state = await _await_phase(service, "expired", timeout=5.0)
        assert state["status"] == "signed-out"
        assert state["attempt"]["errorCode"] == "expired"
    finally:
        await service.aclose()


def test_origin_and_browser_url_validation() -> None:
    assert validate_origin("https://platform.deepseek.com/", allow_loopback_http=False,
                           field="platform_origin") == "https://platform.deepseek.com"
    with pytest.raises(PlatformAuthError):
        validate_origin("http://127.0.0.1:9000", allow_loopback_http=False, field="platform_origin")
    assert validate_origin("http://127.0.0.1:9000", allow_loopback_http=True,
                           field="platform_origin") == "http://127.0.0.1:9000"
    for bad in ("https://user:pw@platform.deepseek.com", "https://platform.deepseek.com/x",
                "https://platform.deepseek.com?q=1", "ftp://platform.deepseek.com"):
        with pytest.raises(PlatformAuthError):
            validate_origin(bad, allow_loopback_http=False, field="platform_origin")

    assert browser_url("https://platform.deepseek.com/dsh/authorize?x=1",
                       "https://platform.deepseek.com", "/dsh/authorize").endswith("/dsh/authorize?x=1")
    with pytest.raises(PlatformAuthError):
        browser_url("https://evil.example/dsh/authorize", "https://platform.deepseek.com",
                    "/dsh/authorize")
    with pytest.raises(PlatformAuthError):
        browser_url("https://platform.deepseek.com/other", "https://platform.deepseek.com",
                    "/dsh/authorize")


def test_stored_grant_for_another_issuer_is_discarded() -> None:
    store = FakeStore()
    store.write("deepseek_account", json.dumps({"token": "t", "issuer": "https://elsewhere.example"}),
                "grant")
    service = DeepSeekAccountService(
        AccountConfig.from_config({"platform_origin": "https://platform.deepseek.com"}), store=store,
    )
    assert service.get_state()["status"] == "signed-out"
    assert store.deleted == ["deepseek_account"]


def test_router_reports_state_and_503_without_service() -> None:
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(deepseek_account_router)
    client = TestClient(app)
    assert client.get("/api/account/deepseek").status_code == 503

    store = FakeStore()
    store.write("deepseek_account", json.dumps({"token": "t", "issuer": "https://platform.deepseek.com"}),
                "grant")
    app.state.services.deepseek_account = DeepSeekAccountService(
        AccountConfig.from_config({"platform_origin": "https://platform.deepseek.com"}), store=store,
    )
    state = client.get("/api/account/deepseek")
    assert state.status_code == 200
    assert state.json()["status"] == "credential-stored"
    assert "token" not in json.dumps(state.json())


@pytest.mark.asyncio
async def test_search_provider_prefers_account_token_and_invalidates_on_401(
    platform: MockPlatform,
) -> None:
    rejected: list[str] = []
    set_account_token_source(lambda: TOKEN, reject=rejected.append)
    settings = WebSettings(deepseek_base_url=platform.origin + "/anthropic/v1")
    provider = DeepSeekOfficialProvider()
    try:
        assert provider.available(settings) is True

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                body = json.dumps({"error": {"message": "bad token"}}).encode()
                self.send_response(401)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            settings = WebSettings(deepseek_base_url=f"http://127.0.0.1:{server.server_address[1]}/v1")
            result = await provider.search("q", 5, settings)
        finally:
            server.shutdown()
            server.server_close()
        assert result["success"] is False
        assert "重新登录" in result["error"]
        assert rejected == [TOKEN]
    finally:
        set_account_token_source(None)


@pytest.mark.asyncio
async def test_search_provider_reports_missing_credential_without_key_or_account() -> None:
    set_account_token_source(None)
    provider = DeepSeekOfficialProvider()
    settings = WebSettings(deepseek_base_url="https://api.deepseek.com/anthropic/v1")
    assert provider.available(settings) is False
    result = await provider.search("q", 5, settings)
    assert result["success"] is False
    assert "DeepSeek API Key" in result["error"]