"""HPACK-43: RFC 8628 device authorization against a real HTTP server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from atlas.mcp.oauth import (
    DEVICE_CODE_GRANT_TYPE,
    DeviceFlowError,
    DeviceFlowExpired,
    DeviceFlowPoller,
    OAuthErrorKind,
    request_device_authorization,
)

DEVICE_PATH = "/device"
TOKEN_PATH = "/token"
DEVICE_CODE = "device-code-secret-value"
USER_CODE = "ABCD-EFGH"
VERIFY_URI = "https://verify.example/device"


class _DeviceServer:
    """Real loopback server with a scriptable token endpoint."""

    def __init__(self, mode: str = "pending_twice", *, expires_in: Any = 60) -> None:
        self.mode = mode
        self.expires_in = expires_in
        self.device_requests: list[dict[str, str]] = []
        self.token_requests: list[dict[str, str]] = []
        self._lock = threading.Lock()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8")
                form = {
                    key: values[0]
                    for key, values in parse_qs(raw, keep_blank_values=True).items()
                }
                status, payload = outer._dispatch(self.path, form)
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )

    def _dispatch(self, path: str, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        if path == DEVICE_PATH:
            with self._lock:
                self.device_requests.append(form)
            payload: dict[str, Any] = {
                "device_code": DEVICE_CODE,
                "user_code": USER_CODE,
                "verification_uri": VERIFY_URI,
                "verification_uri_complete": f"{VERIFY_URI}?code={USER_CODE}",
            }
            if self.expires_in is not None:
                payload["expires_in"] = self.expires_in
            if self.mode != "no_interval":
                payload["interval"] = 5
            return 200, payload
        with self._lock:
            self.token_requests.append(form)
            count = len(self.token_requests)
        if self.mode == "pending_twice":
            if count <= 2:
                return 400, {"error": "authorization_pending"}
            return 200, {"access_token": "device-access", "token_type": "Bearer", "expires_in": 600}
        if self.mode == "slow_down":
            if count == 1:
                return 400, {"error": "slow_down"}
            return 200, {"access_token": "device-access", "token_type": "Bearer"}
        if self.mode == "always_pending":
            return 400, {"error": "authorization_pending"}
        if self.mode == "denied":
            return 400, {"error": "access_denied"}
        if self.mode == "expired_token":
            return 400, {"error": "expired_token"}
        return 500, {"error": "server_error"}

    def __enter__(self) -> _DeviceServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def url(self, path: str) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}{path}"


class _FakeTime:
    """Injected sleep/clock that never waits in real time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)


async def _http_post(
    url: str, form: dict[str, str], headers: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    async with httpx.AsyncClient(
        timeout=5.0, follow_redirects=False, trust_env=False
    ) as client:
        response = await client.post(url, data=form, headers=headers)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return response.status_code, payload if isinstance(payload, dict) else {}


@pytest.mark.unit
async def test_request_device_authorization_parses_real_response() -> None:
    with _DeviceServer(mode="pending_twice") as server:
        authorization = await request_device_authorization(
            device_authorization_endpoint=server.url(DEVICE_PATH),
            client_id="atlas-client",
            scopes="read write",
            http_post=_http_post,
        )
        assert server.device_requests == [{"client_id": "atlas-client", "scope": "read write"}]
    assert authorization.device_code == DEVICE_CODE
    assert authorization.user_code == USER_CODE
    assert authorization.verification_uri == VERIFY_URI
    assert authorization.verification_uri_complete == f"{VERIFY_URI}?code={USER_CODE}"
    assert authorization.expires_in == 60.0
    assert authorization.interval == 5.0
    assert DEVICE_CODE not in repr(authorization)


@pytest.mark.unit
async def test_request_device_authorization_rejects_missing_fields() -> None:
    async def fake_post(
        url: str, form: dict[str, str], headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        return 200, {"user_code": USER_CODE, "verification_uri": VERIFY_URI, "expires_in": 60}

    with pytest.raises(DeviceFlowError) as caught:
        await request_device_authorization(
            device_authorization_endpoint="https://auth.example/device",
            client_id="atlas-client",
            scopes=None,
            http_post=fake_post,
        )
    assert "device_code" in str(caught.value)


@pytest.mark.unit
async def test_poller_continues_through_authorization_pending() -> None:
    fake = _FakeTime()
    with _DeviceServer(mode="pending_twice") as server:
        poller = DeviceFlowPoller(
            _http_post, sleep=fake.sleep, clock=fake.clock
        )
        tokens = await poller.poll(
            token_endpoint=server.url(TOKEN_PATH),
            device_code=DEVICE_CODE,
            interval=5.0,
            expires_in=60.0,
            client_id="atlas-client",
        )
        assert len(server.token_requests) == 3
    assert tokens.access_token == "device-access"
    assert tokens.token_type == "Bearer"
    # Three polls (three sleeps) because the token request follows each sleep.
    assert fake.sleeps == [5.0, 5.0, 5.0]
    assert all(
        request["grant_type"] == DEVICE_CODE_GRANT_TYPE
        and request["device_code"] == DEVICE_CODE
        and request["client_id"] == "atlas-client"
        for request in server.token_requests
    )


@pytest.mark.unit
async def test_poller_slow_down_increases_interval() -> None:
    fake = _FakeTime()
    with _DeviceServer(mode="slow_down") as server:
        poller = DeviceFlowPoller(_http_post, sleep=fake.sleep, clock=fake.clock)
        tokens = await poller.poll(
            token_endpoint=server.url(TOKEN_PATH),
            device_code=DEVICE_CODE,
            interval=5.0,
            expires_in=60.0,
            client_id="atlas-client",
        )
    assert tokens.access_token == "device-access"
    assert fake.sleeps == [5.0, 10.0]


@pytest.mark.unit
async def test_poller_expires_before_deadline() -> None:
    fake = _FakeTime()
    with _DeviceServer(mode="always_pending") as server:
        poller = DeviceFlowPoller(_http_post, sleep=fake.sleep, clock=fake.clock)
        with pytest.raises(DeviceFlowExpired) as caught:
            await poller.poll(
                token_endpoint=server.url(TOKEN_PATH),
                device_code=DEVICE_CODE,
                interval=5.0,
                expires_in=12.0,
                client_id="atlas-client",
            )
        assert len(server.token_requests) == 2
    assert fake.sleeps == [5.0, 5.0]
    assert DEVICE_CODE not in str(caught.value)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "kind"),
    [
        ("denied", OAuthErrorKind.DENIED),
        ("expired_token", OAuthErrorKind.EXPIRED),
        ("server_error", OAuthErrorKind.UNAVAILABLE),
    ],
)
async def test_poller_terminates_on_terminal_errors(mode: str, kind: OAuthErrorKind) -> None:
    fake = _FakeTime()
    with _DeviceServer(mode=mode) as server:
        poller = DeviceFlowPoller(_http_post, sleep=fake.sleep, clock=fake.clock)
        with pytest.raises(DeviceFlowError) as caught:
            await poller.poll(
                token_endpoint=server.url(TOKEN_PATH),
                device_code=DEVICE_CODE,
                interval=5.0,
                expires_in=60.0,
                client_id="atlas-client",
            )
    assert caught.value.kind == kind
    assert fake.sleeps == [5.0]
