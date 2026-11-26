"""HPACK-43: PKCE generation, authorization URLs, and real token exchange."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from atlas.mcp.oauth import (
    OAuthAuthorizationDenied,
    OAuthError,
    OAuthErrorKind,
    OAuthStateMismatch,
    PkcePair,
    exchange_authorization_code,
    generate_pkce,
    parse_callback_url,
    validate_authorization_url,
)

TOKEN_URL_PATH = "/token"


class _LoopbackTokenServer:
    """Real HTTP server on 127.0.0.1:0 that answers token POSTs."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[dict[str, Any]] = []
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
                record = {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "accept": self.headers.get("Accept", ""),
                    "form": form,
                }
                outer.requests.append(record)
                status, payload = outer.handler(record)
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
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

    def __enter__(self) -> _LoopbackTokenServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def endpoint(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}{TOKEN_URL_PATH}"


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


CHALLENGE_VERIFIER = "V" * 64
CALLBACK_CODE = "SECRET-CODE-abc123"
REDIRECT_URI = "http://127.0.0.1:41000/callback"


@pytest.mark.unit
def test_generate_pkce_and_pair_validation() -> None:
    pkce = generate_pkce()
    assert isinstance(pkce, PkcePair)
    assert 43 <= len(pkce.verifier) <= 128
    assert pkce.method == "S256"
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(pkce.verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert pkce.challenge == expected
    assert pkce.verify(pkce.challenge) is True
    assert pkce.verify("not-the-challenge") is False
    assert pkce.verifier not in repr(pkce)

    derived = generate_pkce(verifier=CHALLENGE_VERIFIER)
    assert derived.verifier == CHALLENGE_VERIFIER
    assert derived.challenge == expected_for(CHALLENGE_VERIFIER)

    with pytest.raises(OAuthError) as too_short:
        generate_pkce(verifier="short")
    assert too_short.value.kind == OAuthErrorKind.PKCE
    with pytest.raises(OAuthError):
        generate_pkce(verifier="A" * 64 + "!")
    with pytest.raises(OAuthError):
        PkcePair(verifier=CHALLENGE_VERIFIER, challenge="wrong")


def expected_for(verifier: str) -> str:
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")


@pytest.mark.unit
async def test_exchange_authorization_code_round_trip_over_real_http() -> None:
    history: list[dict[str, Any]] = []

    def handler(record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        form = record["form"]
        verifier = form.get("code_verifier", "")
        challenge = expected_for(verifier) if verifier else ""
        if challenge != expected_for(CHALLENGE_VERIFIER):
            return 400, {"error": "invalid_grant"}
        history.append(form)
        return 200, {
            "access_token": "real-access-token",
            "refresh_token": "real-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    with _LoopbackTokenServer(handler) as server:
        tokens = await exchange_authorization_code(
            token_endpoint=server.endpoint,
            code=CALLBACK_CODE,
            redirect_uri=REDIRECT_URI,
            client_id="atlas-client",
            code_verifier=CHALLENGE_VERIFIER,
            http_post=_http_post,
        )
        assert len(server.requests) == 1
        record = server.requests[0]
        assert record["path"] == TOKEN_URL_PATH
        assert record["content_type"].startswith("application/x-www-form-urlencoded")

    assert tokens.access_token == "real-access-token"
    assert tokens.refresh_token == "real-refresh-token"
    assert tokens.token_type == "Bearer"
    assert tokens.expires_in == 3600
    assert tokens.expires_at is not None
    assert history and history[0]["grant_type"] == "authorization_code"
    assert history[0]["code"] == CALLBACK_CODE
    assert history[0]["redirect_uri"] == REDIRECT_URI
    assert history[0]["client_id"] == "atlas-client"
    assert history[0]["code_verifier"] == CHALLENGE_VERIFIER


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "expected_kind"),
    [
        ("rejected", OAuthErrorKind.REJECTED),
        ("boom", OAuthErrorKind.UNAVAILABLE),
        ("bad-json", OAuthErrorKind.INVALID_RESPONSE),
        ("no-token", OAuthErrorKind.INVALID_RESPONSE),
        ("not-bearer", OAuthErrorKind.INVALID_RESPONSE),
        ("negative-expiry", OAuthErrorKind.INVALID_RESPONSE),
    ],
)
async def test_exchange_authorization_code_error_mapping(
    mode: str, expected_kind: OAuthErrorKind
) -> None:
    def handler(record: dict[str, Any]) -> tuple[int, Any]:
        if mode == "rejected":
            return 400, {"error": "invalid_grant", "error_description": CALLBACK_CODE}
        if mode == "boom":
            return 503, {"error": "temporarily_unavailable"}
        if mode == "bad-json":
            return 200, b"this is not json"
        if mode == "no-token":
            return 200, {"token_type": "Bearer"}
        if mode == "not-bearer":
            return 200, {"access_token": "a-token", "token_type": "mac"}
        return 200, {"access_token": "a-token", "token_type": "Bearer", "expires_in": -5}

    with _LoopbackTokenServer(handler) as server:
        with pytest.raises(OAuthError) as caught:
            await exchange_authorization_code(
                token_endpoint=server.endpoint,
                code=CALLBACK_CODE,
                redirect_uri=REDIRECT_URI,
                client_id="atlas-client",
                code_verifier=CHALLENGE_VERIFIER,
                http_post=_http_post,
            )
    error = caught.value
    assert error.kind == expected_kind
    text = str(error)
    assert CALLBACK_CODE not in text
    assert CHALLENGE_VERIFIER not in text
    assert "real-access-token" not in text


@pytest.mark.unit
async def test_exchange_authorization_code_transport_failure_is_typed() -> None:
    async def broken_post(
        url: str, form: dict[str, str], headers: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        raise OSError("connection refused")

    with pytest.raises(OAuthError) as caught:
        await exchange_authorization_code(
            token_endpoint="https://auth.example/token",
            code=CALLBACK_CODE,
            redirect_uri=REDIRECT_URI,
            client_id="atlas-client",
            code_verifier=CHALLENGE_VERIFIER,
            http_post=broken_post,
            timeout=5.0,
        )
    assert caught.value.kind == OAuthErrorKind.UNAVAILABLE
    assert CALLBACK_CODE not in str(caught.value)
    assert CHALLENGE_VERIFIER not in str(caught.value)


@pytest.mark.unit
def test_parse_callback_url_state_and_error_handling() -> None:
    code = parse_callback_url(
        f"{REDIRECT_URI}?code={CALLBACK_CODE}&state=expected-state",
        expected_state="expected-state",
    )
    assert code == CALLBACK_CODE
    with pytest.raises(OAuthStateMismatch):
        parse_callback_url(
            f"{REDIRECT_URI}?code={CALLBACK_CODE}&state=other-state",
            expected_state="expected-state",
        )
    with pytest.raises(OAuthStateMismatch):
        parse_callback_url(f"{REDIRECT_URI}?code={CALLBACK_CODE}", expected_state="expected-state")
    with pytest.raises(OAuthAuthorizationDenied) as denied:
        parse_callback_url(
            f"{REDIRECT_URI}?error=access_denied&error_description=user+said+no&state=s",
            expected_state="s",
        )
    assert denied.value.error == "access_denied"
    with pytest.raises(OAuthError) as no_code:
        parse_callback_url(f"{REDIRECT_URI}?state=s", expected_state="s")
    assert no_code.value.kind == OAuthErrorKind.CALLBACK


@pytest.mark.unit
def test_validate_authorization_url_policy() -> None:
    assert validate_authorization_url("https://auth.example/authorize") == (
        "https://auth.example/authorize"
    )
    for loopback in (
        "http://127.0.0.1:8080/callback",
        "http://[::1]:8080/callback",
        "http://localhost:8080/callback",
    ):
        assert validate_authorization_url(loopback) == loopback
    for refused in (
        "http://auth.example/authorize",
        "ftp://auth.example/authorize",
        "https://user:pass@auth.example/authorize",
        "https://auth.example/authorize#fragment",
        "https:///authorize",
        "",
    ):
        with pytest.raises(OAuthError):
            validate_authorization_url(refused)


@pytest.mark.unit
def test_build_authorization_url_contains_pkce_and_state() -> None:
    from atlas.mcp.oauth import build_authorization_url

    pkce = generate_pkce(verifier=CHALLENGE_VERIFIER)
    url = build_authorization_url(
        "https://auth.example/authorize",
        client_id="atlas-client",
        redirect_uri=REDIRECT_URI,
        scopes=["read", "write"],
        state="state-123",
        code_challenge=pkce.challenge,
        extra={"resource": "https://mcp.example/server"},
    )
    params = parse_qs(urlsplit(url).query)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == ["atlas-client"]
    assert params["redirect_uri"] == [REDIRECT_URI]
    assert params["state"] == ["state-123"]
    assert params["code_challenge"] == [pkce.challenge]
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == ["read write"]
    assert params["resource"] == ["https://mcp.example/server"]
    with pytest.raises(OAuthError):
        build_authorization_url(
            "https://auth.example/authorize",
            client_id="atlas-client",
            redirect_uri=REDIRECT_URI,
            scopes=None,
            state="state-123",
            code_challenge=pkce.challenge,
            extra={"state": "hijacked"},
        )
