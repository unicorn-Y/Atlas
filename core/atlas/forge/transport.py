"""Small injectable HTTP transport for forge adapters.

Adapters never call a real GitHub/GitLab endpoint implicitly: tests inject a base URL
that points at a loopback ``http.server`` and production injects the configured API
base URL. ``http.client`` is used directly (instead of urllib/httpx) so environment
proxy variables cannot redirect a local test to a remote host.
"""
from __future__ import annotations

import http.client
import json
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from atlas.forge.errors import ForgeError, ForgeErrorCode


@dataclass(frozen=True)
class HttpResponse:
    """One complete response; headers are lower-cased for stable lookups."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    url: str

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> object:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ForgeError(
                ForgeErrorCode.UNAVAILABLE,
                "code host returned a non-JSON response",
                details={"url": self.url, "status": self.status},
            ) from exc


class HttpTransport(Protocol):
    """Minimal request surface a provider needs; tests may replace it wholesale."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        ...


class StandardHttpTransport:
    """One-shot HTTP(S) transport with a hard response-size ceiling.

    No redirects are followed and no proxy discovery is performed; a provider always
    talks to exactly the ``base_url`` it was constructed with.
    """

    def __init__(
        self, *, timeout: float = 30.0, max_response_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.timeout = float(timeout)
        self.max_response_bytes = int(max_response_bytes)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> HttpResponse:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            raise ForgeError(
                ForgeErrorCode.UNSUPPORTED,
                f"forge transport supports only http/https, not {parsed.scheme or '(none)'}",
                details={"url": url},
            )
        if not parsed.hostname:
            raise ForgeError(ForgeErrorCode.INVALID_INPUT, "forge request URL has no host",
                             details={"url": url})
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        request_headers = {
            "Accept": "application/json",
            "User-Agent": "atlas-forge/1.0",
            **{str(key): str(value) for key, value in (headers or {}).items()},
        }
        deadline = self.timeout if timeout is None else float(timeout)
        connection: http.client.HTTPConnection
        if parsed.scheme == "https":
            connection = http.client.HTTPSConnection(
                parsed.hostname, port, timeout=deadline, context=ssl.create_default_context(),
            )
        else:
            connection = http.client.HTTPConnection(parsed.hostname, port, timeout=deadline)
        try:
            connection.request(method.upper(), target, body=body, headers=request_headers)
            response = connection.getresponse()
            payload = response.read(self.max_response_bytes + 1)
            status = int(response.status)
            response_headers = {
                str(key).lower(): str(value) for key, value in response.getheaders()
            }
        finally:
            connection.close()
        if len(payload) > self.max_response_bytes:
            raise ForgeError(
                ForgeErrorCode.TOO_LARGE,
                "code host response exceeds the forge transport size limit",
                details={"url": url, "limit_bytes": self.max_response_bytes},
            )
        return HttpResponse(status=status, headers=response_headers, body=payload, url=url)
