"""SDK bridge for persistent MCP OAuth using the MCP SDK's client provider.

This module is the only part of :mod:`atlas.mcp.oauth` that imports the MCP
SDK, which is why the package ``__init__`` never imports it. Tokens are stored
through ``atlas.secrets_store`` (never plaintext), and server names are
validated before they reach a path.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import structlog
from mcp.client.auth import OAuthClientProvider
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

log = structlog.get_logger()

__all__ = [
    "BrowserOAuthCallback",
    "FileTokenStorage",
    "oauth_provider",
    "oauth_streamable_transport",
    "safe_server_name",
]

_SAFE_SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def safe_server_name(server_name: str) -> str:
    """Reject names that could traverse out of the OAuth token directory."""
    name = str(server_name or "")
    if not _SAFE_SERVER_NAME.fullmatch(name) or name in {".", ".."}:
        raise ValueError(
            "MCP OAuth server_name must be a simple identifier "
            "(letters, digits, dot, underscore, hyphen; no path separators)"
        )
    return name


#: Historical private spelling kept for internal callers and old patches.
_safe_server_name = safe_server_name


def _secret_name(server_name: str, kind: str) -> str:
    """A ``secrets_store`` name for one SDK credential slot."""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", safe_server_name(server_name)).strip("_").upper()
    return f"MCP_OAUTH_{slug}_{kind.upper()}"


class FileTokenStorage:
    """Per-server SDK credential storage backed by ``atlas.secrets_store``.

    The class keeps its historical name and ``path`` attribute because the MCP
    SDK transport constructs it positionally, but it no longer writes the
    plaintext JSON file. Reads prefer the encrypted secrets store and fall back
    to the legacy file for backward compatibility; writes go only to the
    secrets store. An existing legacy file is left untouched so a downgrade can
    still read it, and it is never created again.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.server_name = path.stem
        self._lock = asyncio.Lock()

    def _legacy_read(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _read(self, slot: str) -> Any:
        from atlas import secrets_store

        stored = secrets_store.resolve_secret(_secret_name(self.server_name, slot))
        if stored:
            try:
                return json.loads(stored)
            except ValueError:
                return None
        return self._legacy_read().get(slot)

    async def _write(self, slot: str, value: Any) -> None:
        from atlas import secrets_store

        payload = value.model_dump(mode="json", exclude_none=True) if value else None
        async with self._lock:
            secrets_store.set_secret(
                _secret_name(self.server_name, slot),
                json.dumps(payload, separators=(",", ":")),
                f"MCP OAuth {slot} for {self.server_name}",
            )

    async def get_tokens(self) -> OAuthToken | None:
        row = self._read("tokens")
        return OAuthToken.model_validate(row) if isinstance(row, dict) else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        await self._write("tokens", tokens)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        row = self._read("client")
        return OAuthClientInformationFull.model_validate(row) if isinstance(row, dict) else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        await self._write("client", client_info)


class BrowserOAuthCallback:
    """Loopback authorization callback with state/code validation delegated to SDK."""

    def __init__(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = int(sock.getsockname()[1])
        self.redirect_uri = f"http://127.0.0.1:{self.port}/callback"
        self._result: asyncio.Future[AuthorizationCodeResult] | None = None
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._result = loop.create_future()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = (await asyncio.wait_for(reader.readline(), timeout=5)).decode("latin1")
            target = request.split(" ")[1] if len(request.split(" ")) > 1 else "/"
            params = parse_qs(urlsplit(target).query)
            if self._result and not self._result.done():
                if params.get("error"):
                    self._result.set_exception(RuntimeError("MCP OAuth authorization was denied"))
                else:
                    self._result.set_result(AuthorizationCodeResult(
                        code=(params.get("code") or [""])[0],
                        state=(params.get("state") or [None])[0],
                        iss=(params.get("iss") or [None])[0],
                    ))
            body = b"Authorization complete. You can return to Atlas."
            head = (
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                b"Connection: close\r\nContent-Length: "
            )
            writer.write(head + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
        except (
            OSError,
            TimeoutError,
            asyncio.IncompleteReadError,
            ValueError,
            RuntimeError,
        ) as exc:
            # Never log the request target: it may carry an authorization code.
            log.debug("mcp.oauth_callback_ignored", error=type(exc).__name__)
        finally:
            writer.close()
            await writer.wait_closed()

    async def redirect(self, url: str) -> None:
        if not webbrowser.open(url):
            raise RuntimeError(f"Open this MCP authorization URL in a browser: {url}")

    async def callback(self) -> AuthorizationCodeResult:
        assert self._result is not None
        return await asyncio.wait_for(self._result, timeout=300)


@asynccontextmanager
async def oauth_provider(server_name: str, server_url: str, *, scope: str | None = None):
    """Yield SDK OAuth auth and its storage context for an HTTP MCP server."""
    from atlas.config import DATA_ROOT

    safe_name = safe_server_name(server_name)
    storage_dir = (DATA_ROOT / "data" / "mcp-oauth").resolve()
    storage_path = (storage_dir / f"{safe_name}.json").resolve()
    if not storage_path.is_relative_to(storage_dir):
        raise ValueError("MCP OAuth token path escapes the token directory")
    callback = BrowserOAuthCallback()
    await callback.start()
    storage = FileTokenStorage(storage_path)
    metadata = OAuthClientMetadata(
        client_name="Atlas", redirect_uris=[callback.redirect_uri], scope=scope,
        token_endpoint_auth_method="none",
    )
    provider = OAuthClientProvider(
        server_url, metadata, storage, redirect_handler=callback.redirect,
        callback_handler=callback.callback,
    )
    try:
        yield provider
    finally:
        await callback.close()


@asynccontextmanager
async def oauth_streamable_transport(server_name: str, server_url: str,
                                     headers: dict[str, str] | None = None,
                                     *, scope: str | None = None):
    """Create streamable HTTP transport with OAuth and configured proxy headers."""
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async with oauth_provider(server_name, server_url, scope=scope) as auth:
        async with create_mcp_http_client(headers=headers, auth=auth) as client:
            async with streamable_http_client(server_url, http_client=client) as streams:
                yield streams

