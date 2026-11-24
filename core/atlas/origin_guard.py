"""Reject browser requests that do not come from the Atlas frontend.

The backend listens on 127.0.0.1, but any web page the user opens can still send
requests there, and WebSockets are not covered by CORS at all. Every HTTP and
WebSocket request therefore has to prove it comes from Atlas itself:

- a loopback client without ``Origin``: a local process (CLI, Electron main);
- an allowed development origin (the Vite dev and preview servers) or one listed in
  ``server.allowed_origins``;
- the per-launch ``ATLAS_API_TOKEN`` in ``X-Atlas-Api-Token``, which the Electron main
  process attaches to its own requests. The packaged renderer loads from ``file://`` and
  sends ``Origin: null``; sandboxed iframes on any site send that too, so ``null`` alone
  is never enough.

Browsers leave ``Origin`` off same-origin GETs, so a page served *by the backend itself*
(say, a previewed workspace HTML file) would look like a local process. The backend never
serves its own UI, so any browser request marked ``Sec-Fetch-Site: same-origin`` is refused
unless it carries the token.

Non-loopback clients always need the token, even if their Origin is allowed.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
from pathlib import Path
from collections.abc import Callable, Iterable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

TOKEN_HEADER = "x-atlas-api-token"
DEV_ORIGINS = frozenset({
    "http://127.0.0.1:5173", "http://localhost:5173",
    "http://127.0.0.1:4173", "http://localhost:4173",
})


def _expected_api_token() -> str:
    expected = os.environ.get("ATLAS_API_TOKEN", "")
    if expected:
        return expected
    data_dir = Path(os.environ.get("ATLAS_DATA_DIR")) / "data" if os.environ.get("ATLAS_DATA_DIR") else Path(__file__).resolve().parents[2] / "data"
    try:
        return (data_dir / "runtime" / "api-token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _token_matches(token: str | None) -> bool:
    """True when *token* is the per-launch API token or a valid remote-access token."""
    if not token:
        return False
    expected = _expected_api_token()
    if expected and secrets.compare_digest(token, expected):
        return True
    try:
        from atlas.remote_access import remote_token_valid

        return bool(remote_token_valid(token))
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False


def is_trusted(
    origin: str | None, token: str | None, extra_origins: Iterable[str] = (),
    fetch_site: str | None = None,
    client_host: str | None = None,
) -> bool:
    if _token_matches(token):
        return True
    if client_host is not None:
        try:
            if not ipaddress.ip_address(client_host).is_loopback:
                return False
        except ValueError:
            # 对端不是合法 IP（ASGI TestClient 的 "testclient"、UDS/嵌入式代理的对端名）。
            # 网络层无法判定就退回 Origin/Token 规则，而不是一律拒绝——否则任何非 IP
            # 对端（含全部 TestClient 请求）都会被判 403，技能等 HTTP 接口整片不可用。
            pass
    if fetch_site in {"same-origin", "cross-site"}:
        # Browser metadata, not a local process: a cross-site navigation/subresource
        # has no Origin on safe GETs, so without this a hostile page's top-level
        # navigation to a GET endpoint looks exactly like the CLI.
        return False
    if origin is None:
        return True
    return origin in DEV_ORIGINS or origin in set(extra_origins)


def _same_origin(origin: str | None, scheme: str, host: str | None) -> bool:
    if origin is None:
        return True
    if origin == "null" or not host:
        return False
    return origin.rstrip("/") == f"{scheme}://{host}".rstrip("/")


def _dashboard_surface_allowed(
    path: str, origin: str | None, fetch_site: str | None,
    headers: Headers, scheme: str, host: str | None,
) -> bool:
    """The bundled console is same-origin HTML; it never needs cross-site reads.

    ``/api/dashboard/access`` is deliberately excluded: it *issues* the token, so
    it must pass the full :func:`is_trusted` gate. A cross-site page could
    otherwise POST a simple request here and obtain a live dashboard token.
    """
    if fetch_site == "cross-site":
        return False
    if origin == "null":
        return False
    if _same_origin(origin, scheme, host):
        return True
    if path.startswith("/api/dashboard/"):
        # A non-same-origin caller may read only with a live dashboard token, and
        # the OriginGuard's job is to keep saying no to the cross-site cases above.
        from atlas.dashboard_access import token_valid

        return token_valid(headers.get("x-atlas-dashboard-token"))
    return False


class NullOriginTokenCors:
    """Narrow CORS shim for the packaged Electron renderer (``file://``).

    ``allow_origins=["null"]`` plus ``allow_credentials=True`` let *any* sandboxed
    iframe read token-bearing responses, so the blanket entry is gone. The
    packaged renderer still loads from ``file://`` and therefore sends
    ``Origin: null``; the Electron main process attaches ``X-Atlas-Api-Token`` to
    its requests. This middleware restores exactly that pair:

    * preflight: answered for the naked ``null`` origin (it carries no request
      data and causes no side effects — Electron injects the token only at the
      network layer, too late for Chromium to list it in the preflight);
    * actual response: ``Access-Control-Allow-Origin: null`` is added only when
      the request proves the API token, and never with credentials.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if headers.get("origin") != "null":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "")).upper()
        requested_method = headers.get("access-control-request-method")
        if method == "OPTIONS" and requested_method:
            # The renderer never names the token header itself — Electron's
            # webRequest layer adds it after Chromium has built the preflight, so
            # the token cannot be required *here*. A preflight has no side
            # effects; the actual request still has to pass OriginGuard with a
            # valid token, and only then does the shim grant a readable response.
            requested_headers = headers.get("access-control-request-headers", "")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"access-control-allow-origin", b"null"),
                    (b"access-control-allow-methods", requested_method.encode("latin-1")),
                    (b"access-control-allow-headers", requested_headers.encode("latin-1")),
                    (b"access-control-max-age", b"600"),
                    (b"vary", b"Origin"),
                ],
            })
            await send({"type": "http.response.body", "body": b""})
            return
        if not _token_matches(headers.get(TOKEN_HEADER)):
            await self.app(scope, receive, send)
            return

        async def send_with_cors(message: dict) -> None:
            if message["type"] == "http.response.start":
                message = dict(message)
                message["headers"] = [
                    item for item in message.get("headers", [])
                    if item[0].lower() not in (b"access-control-allow-origin", b"vary")
                ] + [
                    (b"access-control-allow-origin", b"null"),
                    (b"vary", b"Origin"),
                ]
            await send(message)

        await self.app(scope, receive, send_with_cors)


class OriginGuard:
    """ASGI middleware applying :func:`is_trusted` to every HTTP and WebSocket request."""

    def __init__(self, app: ASGIApp, extra_origins: Callable[[], Iterable[str]] = tuple) -> None:
        self.app = app
        self.extra_origins = extra_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        # CORS preflights carry no body and cause no side effects; the CORS middleware
        # decides whether the browser may continue with the real request.
        is_preflight = (scope["type"] == "http" and scope["method"] == "OPTIONS"
                        and "access-control-request-method" in headers)
        origin, token = headers.get("origin"), headers.get(TOKEN_HEADER)
        if scope["type"] == "websocket" and not token:
            protocols = [item.strip() for item in headers.get("sec-websocket-protocol", "").split(",")]
            if len(protocols) > 1 and protocols[0] == "atlas":
                token = protocols[1]
        fetch_site = headers.get("sec-fetch-site")
        client = scope.get("client")
        client_host = client[0] if client else None
        method = str(scope.get("method", "")).upper()
        path = str(scope.get("path", ""))
        # Nearby devices do not have the Atlas API token during enrollment. These
        # narrowly scoped routes validate a one-time code/proof or paired bearer.
        device_pairing_protocol = scope["type"] == "http" and (
            (method == "GET" and path == "/api/devices/pairing/enroll")
            or (method == "GET" and path == "/api/devices/node-client.js")
            or
            (method == "POST" and path == "/api/devices/pairing/claim")
            or (method == "GET" and re.fullmatch(r"/api/devices/pairing/claim/[0-9a-f]{32}", path) is not None)
            or (method == "GET" and re.fullmatch(r"/api/devices/node/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/commands", path) is not None)
            or (method == "PUT" and re.fullmatch(r"/api/devices/node/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/capabilities", path) is not None)
            or (method == "POST" and re.fullmatch(r"/api/devices/node/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/presence", path) is not None)
            or (method == "POST" and re.fullmatch(r"/api/devices/node/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/commands/[0-9a-f]{32}/result", path) is not None)
        )
        public_remote_document = (
            scope["type"] == "http" and scope["method"] == "GET"
            and scope.get("path") == "/remote"
        )
        public_share_surface = scope["type"] == "http" and (
            method == "GET" and re.fullmatch(r"/api/shared/[A-Za-z0-9_-]{20,128}(?:/export)?", path) is not None
            or method == "POST" and re.fullmatch(r"/api/shared/[A-Za-z0-9_-]{20,128}/export", path) is not None
        )
        loopback_dashboard_surface = False
        if scope["type"] == "http" and client_host:
            try:
                is_loopback_client = ipaddress.ip_address(client_host).is_loopback
            except ValueError:
                is_loopback_client = False
            dashboard_path = (
                path == "/dashboard"
                or path.startswith("/dashboard/assets/")
                or path.startswith("/api/dashboard/")
            )
            if is_loopback_client and dashboard_path and path != "/api/dashboard/access":
                loopback_dashboard_surface = _dashboard_surface_allowed(
                    path, origin, fetch_site, headers,
                    str(scope.get("scheme") or "http"), headers.get("host"),
                )
        if (is_preflight or public_remote_document or public_share_surface or loopback_dashboard_surface or device_pairing_protocol
                or is_trusted(origin, token, self.extra_origins(), fetch_site, client_host)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 1008, "reason": "untrusted origin"})
            return
        response = JSONResponse({"detail": "Requests from this origin are not allowed"},
                                status_code=403)
        await response(scope, receive, send)
