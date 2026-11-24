"""Transport seam for the Atlas MCP client.

The connection supervisor only needs three operations from a transport: open
it, exchange one JSON-RPC style ``request(method, params)``, and close it.
Tests provide an in-memory implementation; the SDK adapters below import the
MCP SDK lazily, so importing this module never spawns a process or opens a
socket.

The adapters intentionally understand only the methods Atlas consumes
(``initialize``, ``ping``, ``tools/list``, ``tools/call`` plus a small resource
and prompt surface). A caller asking for anything else gets a typed
:class:`TransportConfigError` rather than an attribute error from the SDK.
"""

from __future__ import annotations

import asyncio
import dataclasses
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from typing import Any, Protocol, runtime_checkable

import structlog

log = structlog.get_logger()

__all__ = [
    "FakeTransport",
    "SseTransport",
    "StdioTransport",
    "StreamableHttpTransport",
    "Transport",
    "TransportClosedError",
    "TransportConfigError",
    "TransportError",
    "TransportFactory",
    "TransportServerError",
    "TransportTimeoutError",
    "TransportUnauthorizedError",
    "build_transport",
    "make_transport_factory",
    "to_plain",
]

#: A transport factory receives the effective HTTP headers (authorization
#: header injected by the caller) and returns an unopened transport.
TransportFactory = Callable[[Mapping[str, str]], "Transport"]

DEFAULT_START_TIMEOUT = 30.0


class TransportError(Exception):
    """Base class for transport failures with a stable machine code."""

    code = "transport_error"
    #: A permanent failure must not be retried: the configuration or the
    #: credential needs a human, not another attempt.
    permanent = False

    def __init__(self, message: str = "", *, cause: BaseException | None = None) -> None:
        super().__init__(message or self.code)
        self.__cause__ = cause


class TransportConfigError(TransportError):
    """The transport specification cannot produce a usable connection."""

    code = "config_error"
    permanent = True


class TransportClosedError(TransportError):
    """The transport was closed before or during a request."""

    code = "connection_closed"


class TransportTimeoutError(TransportError):
    """The request exceeded its deadline."""

    code = "timeout"


class TransportServerError(TransportError):
    """The server answered with a 5xx status (or a JSON-RPC internal error)."""

    code = "server_error"

    def __init__(
        self,
        status: int,
        message: str = "",
        *,
        cause: BaseException | None = None,
    ) -> None:
        self.status = int(status)
        super().__init__(message or f"server returned HTTP {self.status}", cause=cause)


class TransportUnauthorizedError(TransportError):
    """The server rejected the supplied credential (HTTP 401/403).

    The rejected token is retained only so a single-flight refresher can tell
    "already replaced by a concurrent caller" from "still the same token".
    It never appears in ``repr`` or in the message.
    """

    code = "unauthorized"
    permanent = True

    def __init__(
        self,
        message: str = "",
        *,
        status: int = 401,
        token_used: str | None = None,
        cause: BaseException | None = None,
    ) -> None:
        self.status = int(status)
        self._token_used = token_used
        super().__init__(message or f"server rejected the credential (HTTP {status})", cause=cause)

    @property
    def token_used(self) -> str | None:
        """The access token the failed request carried, when known."""
        return self._token_used

    def __repr__(self) -> str:
        return f"TransportUnauthorizedError(status={self.status}, token=***)"


@runtime_checkable
class Transport(Protocol):
    """The minimal async transport contract."""

    async def start(self) -> None:
        """Open the underlying connection. Idempotent."""

    async def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Exchange one request and return plain Python data."""

    async def close(self) -> None:
        """Release every resource. Idempotent and safe after a failed start."""


# ---------------------------------------------------------------------------
# Result normalization
# ---------------------------------------------------------------------------


def to_plain(value: Any) -> Any:
    """Convert an SDK/pydantic/dataclass response into plain JSON-like data.

    The client never depends on a specific SDK model class, which keeps the
    fake transports in tests honest: they return dicts and exercise the same
    parsing path as the SDK adapters.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): to_plain(item) for key, item in value.items()}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return to_plain(dump(by_alias=True, mode="json", exclude_none=True))
        except TypeError:
            try:
                return to_plain(dump())
            except Exception:  # noqa: BLE001 - fall through to the generic paths
                log.debug("mcp.result_dump_failed", error_type=type(value).__name__)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_plain(dataclasses.asdict(value))
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, memoryview)):
        return [to_plain(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Deterministic fake
# ---------------------------------------------------------------------------


class FakeTransport:
    """In-memory transport for tests and probes.

    ``responder(method, params)`` may return a value or an awaitable. Raisng an
    exception (or returning one) simulates a transport failure. Every exchange
    is recorded in ``calls``, and lifecycle counters make assertions exact.
    """

    def __init__(
        self,
        responder: Callable[[str, Mapping[str, Any]], Any] | None = None,
        *,
        start_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self._responder = responder
        self._start_error = start_error
        self._close_error = close_error
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.start_count = 0
        self.close_count = 0
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.start_count += 1
        if self._start_error is not None:
            raise self._start_error
        self.started = True

    async def request(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        if self.closed:
            raise TransportClosedError("transport is closed")
        if not self.started:
            raise TransportClosedError("transport was not started")
        self.calls.append((method, dict(params or {})))
        if self._responder is None:
            raise TransportConfigError(f"fake transport has no responder for {method!r}")
        result = self._responder(method, dict(params or {}))
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    async def close(self) -> None:
        self.close_count += 1
        self.closed = True
        self.started = False
        if self._close_error is not None:
            raise self._close_error


# ---------------------------------------------------------------------------
# Lazy MCP SDK adapters
# ---------------------------------------------------------------------------


class _SdkSessionTransport:
    """Shared session lifecycle for the three SDK transports.

    ``start`` opens the wire plus a :class:`mcp.ClientSession`; ``request``
    maps Atlas method names onto session methods. Nothing is imported until
    ``start`` runs.
    """

    transport_name = "sdk"

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._session: Any = None
        self._initialized: Any = None
        self._started = False
        self._closed = False

    # -- subclass hooks -----------------------------------------------------

    def _open_wire(self) -> AbstractAsyncContextManager[Any]:
        raise NotImplementedError

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        if self._closed:
            raise TransportClosedError(f"{self.transport_name} transport is closed")
        if self._started:
            return
        from mcp import ClientSession

        stack = AsyncExitStack()
        try:
            streams = await stack.enter_async_context(self._open_wire())
            read_stream, write_stream = _streams_pair(streams)
            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        self._session = session
        self._started = True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        stack, self._stack = self._stack, None
        self._session = None
        self._started = False
        if stack is not None:
            await stack.aclose()

    def _require_session(self) -> Any:
        if not self._started or self._session is None:
            raise TransportClosedError(f"{self.transport_name} transport is not started")
        return self._session

    # -- requests -----------------------------------------------------------

    async def request(self, method: str, params: Mapping[str, Any] | None = None) -> Any:
        session = self._require_session()
        arguments = dict(params or {})
        if method == "initialize":
            if self._initialized is None:
                self._initialized = to_plain(await session.initialize())
            return self._initialized
        if method == "ping":
            return to_plain(await session.send_ping())
        if method == "tools/list":
            return await self._list_tools(session)
        if method == "tools/call":
            name = arguments.get("name")
            if not isinstance(name, str) or not name:
                raise TransportConfigError("tools/call requires a tool name")
            call_arguments = arguments.get("arguments")
            if call_arguments is not None and not isinstance(call_arguments, Mapping):
                raise TransportConfigError("tools/call arguments must be an object")
            return to_plain(await session.call_tool(name, dict(call_arguments or {})))
        if method == "resources/list":
            cursor = arguments.get("cursor")
            result = await session.list_resources(params=_pagination(cursor))
            return to_plain(result)
        if method == "resources/templates/list":
            cursor = arguments.get("cursor")
            result = await session.list_resource_templates(params=_pagination(cursor))
            return to_plain(result)
        if method == "resources/read":
            uri = arguments.get("uri")
            if not isinstance(uri, str) or not uri:
                raise TransportConfigError("resources/read requires a uri")
            return to_plain(await session.read_resource(uri))
        if method == "prompts/list":
            cursor = arguments.get("cursor")
            result = await session.list_prompts(params=_pagination(cursor))
            return to_plain(result)
        if method == "prompts/get":
            name = arguments.get("name")
            if not isinstance(name, str) or not name:
                raise TransportConfigError("prompts/get requires a prompt name")
            prompt_arguments = arguments.get("arguments")
            return to_plain(
                await session.get_prompt(name, dict(prompt_arguments or {})),
            )
        raise TransportConfigError(f"unsupported MCP method {method!r}")

    async def _list_tools(self, session: Any) -> dict[str, Any]:
        tools: list[Any] = []
        cursor: str | None = None
        for _page in range(16):
            result = await session.list_tools(params=_pagination(cursor))
            payload = to_plain(result)
            listed = payload.get("tools") if isinstance(payload, Mapping) else None
            if isinstance(listed, Sequence):
                tools.extend(listed)
            next_cursor = payload.get("nextCursor") if isinstance(payload, Mapping) else None
            if not next_cursor:
                break
            cursor = str(next_cursor)
        return {"tools": tools}


def _streams_pair(streams: Any) -> tuple[Any, Any]:
    """Extract ``(read, write)`` from the SDK's two-tuple transport streams."""
    if isinstance(streams, tuple) and len(streams) >= 2:
        return streams[0], streams[1]
    read_stream = getattr(streams, "read_stream", None)
    write_stream = getattr(streams, "write_stream", None)
    if read_stream is not None and write_stream is not None:
        return read_stream, write_stream
    raise TransportConfigError("MCP SDK returned an unrecognized transport stream pair")


def _pagination(cursor: Any) -> Any:
    if cursor is None:
        return None
    from mcp import types as mcp_types

    return mcp_types.PaginatedRequestParams(cursor=str(cursor))


class StdioTransport(_SdkSessionTransport):
    """Stdio MCP server adapter; the subprocess starts in :meth:`start`."""

    transport_name = "stdio"

    def __init__(
        self,
        command: str,
        args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        *,
        errlog: Any | None = None,
    ) -> None:
        super().__init__()
        if not isinstance(command, str) or not command.strip():
            raise TransportConfigError("stdio transport requires a command")
        self.command = command
        self.args = tuple(str(argument) for argument in args)
        self.env = dict(env or {})
        self.cwd = cwd
        self._errlog = errlog

    def _open_wire(self) -> AbstractAsyncContextManager[Any]:
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        @asynccontextmanager
        async def wire() -> AsyncIterator[Any]:
            errlog = self._errlog
            owned = None
            if errlog is None:
                owned = tempfile.TemporaryFile(mode="w+b")
                errlog = owned
            try:
                parameters = StdioServerParameters(
                    command=self.command,
                    args=self.args,
                    env=self.env,
                    cwd=self.cwd,
                )
                async with stdio_client(parameters, errlog=errlog) as streams:
                    yield streams
            finally:
                if owned is not None:
                    owned.close()

        return wire()


class StreamableHttpTransport(_SdkSessionTransport):
    """Streamable HTTP adapter.

    ``auth`` is passed to the SDK's httpx client factory; the OAuth manager
    builds an httpx auth object whose flow adds the bearer header and retries
    once after a 401.
    """

    transport_name = "streamable_http"

    def __init__(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        *,
        auth: Any | None = None,
    ) -> None:
        super().__init__()
        _require_http_url(url, "streamable HTTP")
        self.url = url
        self.headers = dict(headers or {})
        self.auth = auth

    def _open_wire(self) -> AbstractAsyncContextManager[Any]:
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        @asynccontextmanager
        async def wire() -> AsyncIterator[Any]:
            async with create_mcp_http_client(
                headers=self.headers or None,
                auth=self.auth,
            ) as client:
                async with streamable_http_client(self.url, http_client=client) as streams:
                    yield streams

        return wire()


class SseTransport(_SdkSessionTransport):
    """Server-Sent-Events adapter (legacy MCP HTTP transport)."""

    transport_name = "sse"

    def __init__(
        self,
        url: str,
        headers: Mapping[str, str] | None = None,
        *,
        auth: Any | None = None,
    ) -> None:
        super().__init__()
        _require_http_url(url, "SSE")
        self.url = url
        self.headers = dict(headers or {})
        self.auth = auth

    def _open_wire(self) -> AbstractAsyncContextManager[Any]:
        from mcp.client.sse import sse_client

        @asynccontextmanager
        async def wire() -> AsyncIterator[Any]:
            async with sse_client(
                self.url,
                headers=self.headers or None,
                auth=self.auth,
            ) as streams:
                yield streams

        return wire()


def _require_http_url(url: Any, label: str) -> None:
    from urllib.parse import urlsplit

    if not isinstance(url, str) or not url.strip():
        raise TransportConfigError(f"{label} transport requires a URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise TransportConfigError(f"{label} transport URL must be absolute http(s)")


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def _value(spec: Any, name: str, default: Any = None) -> Any:
    """Read a config field from either a mapping or a duck-typed object."""
    if isinstance(spec, Mapping):
        return spec.get(name, default)
    return getattr(spec, name, default)


def build_transport(
    spec: Any,
    *,
    headers: Mapping[str, str] | None = None,
    auth: Any | None = None,
    errlog: Any | None = None,
) -> Transport:
    """Build an unopened transport for one server specification.

    ``spec`` may be an :class:`atlas.mcp.client.MCPServerSpec`, a mapping, or
    the existing :class:`atlas.tools.mcp_client.MCPServerConfig` instance: the
    fields are read duck-typed so the two modules stay import-independent.
    """
    transport = str(_value(spec, "transport", "stdio") or "stdio").strip().lower()
    merged = dict(_value(spec, "headers", {}) or {})
    merged.update(dict(headers or {}))
    if transport == "stdio":
        if merged:
            log.warning(
                "mcp.stdio_headers_ignored",
                server=str(_value(spec, "name", "") or ""),
                header_count=len(merged),
            )
        return StdioTransport(
            str(_value(spec, "command", "") or ""),
            tuple(_value(spec, "args", ()) or ()),
            dict(_value(spec, "env", {}) or {}),
            _value(spec, "cwd"),
            errlog=errlog,
        )
    if transport == "sse":
        return SseTransport(str(_value(spec, "url", "") or ""), merged, auth=auth)
    if transport in {"streamable_http", "streamable-http", "http"}:
        return StreamableHttpTransport(str(_value(spec, "url", "") or ""), merged, auth=auth)
    raise TransportConfigError(f"unknown MCP transport {transport!r}")


def make_transport_factory(
    spec: Any,
    *,
    auth: Any | None = None,
    errlog: Any | None = None,
) -> TransportFactory:
    """Return a factory suitable for :class:`atlas.mcp.client.MCPClient`."""

    def factory(headers: Mapping[str, str]) -> Transport:
        return build_transport(spec, headers=headers, auth=auth, errlog=errlog)

    return factory
