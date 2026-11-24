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
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from pathlib import Path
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
    "stdio_child_env",
    "to_plain",
]

#: Credential-shaped environment names never inherited by an MCP child. This is
#: the same heuristic DSH's ``scrubbedParentEnv`` uses: the host's provider /
#: gateway keys, bot tokens and client secrets must not leak into a third-party
#: server implicitly. The configured ``[tools.servers.*].env`` layer is applied
#: *after* the scrub, so an operator can still pass a key a server requires.
_SENSITIVE_CHILD_ENV = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.IGNORECASE,
)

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
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError):  # noqa: BLE001 - fall through to the generic paths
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


# ---------------------------------------------------------------------------
# SSRF-guarded HTTP client (MCP SDK imports httpx2, so guard that client)
# ---------------------------------------------------------------------------


class _GuardedAsyncBackend:
    """Connect-time DNS validation over the MCP SDK's ``httpcore2`` backend.

    The policy (public addresses only, plus an explicit loopback exception for
    local MCP servers) is the same one :mod:`atlas.tools.ssrf_transport` applies
    to Atlas' own httpx clients. The MCP SDK vendors a different httpx major
    (``httpx2``), so this adapter wraps its backend rather than reusing the
    httpx-specific helper; the decision itself is imported, not re-implemented.
    """

    def __init__(self, backend: Any, allow_local: bool) -> None:
        self._backend = backend
        self._allow_local = bool(allow_local)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        from atlas.tools.ssrf_transport import SSRFConnectionBlocked, _resolved_connect_ips

        last_error: BaseException | None = None
        for address in await asyncio.to_thread(
            _resolved_connect_ips, host, port, self._allow_local,
        ):
            try:
                # Keep the original hostname on the request so Host/TLS SNI stay right.
                return await self._backend.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:  # noqa: BLE001 - narrowed to connect errors below
                import httpcore2

                if not isinstance(exc, (httpcore2.ConnectError, httpcore2.ConnectTimeout)):
                    raise
                last_error = exc
        if last_error is not None:
            raise last_error
        raise SSRFConnectionBlocked("DNS returned no usable IP addresses")

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        from atlas.tools.ssrf_transport import SSRFConnectionBlocked

        raise SSRFConnectionBlocked("Unix sockets are not allowed for MCP HTTP servers")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


def _guard_http_client(client: Any, *, allow_local: bool) -> Any:
    """Install the SSRF guard on an httpx2 client's default + proxy transports."""
    from atlas.tools.ssrf_transport import SSRFConnectionBlocked

    transports: list[Any] = []
    default = getattr(client, "__dict__", {}).get("_transport")
    if default is not None:
        transports.append(default)
    mounts = getattr(client, "__dict__", {}).get("_mounts")
    for mount in getattr(mounts, "_mounts", {}).values():
        if mount is not None:
            transports.append(mount)
    for transport in transports:
        state = getattr(transport, "__dict__", {})
        if state.get("_atlas_ssrf_guarded", False):
            continue
        pool = state.get("_pool")
        if pool is None or not hasattr(pool, "_network_backend"):
            # Not an httpx2 default transport (custom/proxy shim); refuse rather
            # than silently downgrade the guard.
            raise SSRFConnectionBlocked("Unsupported MCP HTTP transport cannot be made SSRF-safe")
        pool._network_backend = _GuardedAsyncBackend(pool._network_backend, allow_local)
        transport._atlas_ssrf_guarded = True
    return client


def _ssrf_safe_http_client_factory(
    *, allow_local: bool = True,
) -> Callable[..., Any]:
    """Return an ``httpx_client_factory`` the MCP SDK's HTTP transports accept.

    ``allow_local`` keeps loopback MCP servers (``http://localhost:...``) working;
    LAN/metadata/private targets are still refused at connect time.
    """

    def factory(*, headers: Any = None, timeout: Any = None, auth: Any = None) -> Any:
        from mcp.client.streamable_http import create_mcp_http_client

        # Build with the SDK's own defaults (redirects + SSE-friendly timeouts)
        # and guard the resulting transports, so only the SSRF policy changes.
        client = create_mcp_http_client(headers=headers, timeout=timeout, auth=auth)
        return _guard_http_client(client, allow_local=allow_local)

    return factory


def stdio_child_env(explicit: Mapping[str, object] | None = None) -> dict[str, str]:
    """Environment for an MCP stdio child: inherited, scrubbed, then explicit.

    The host environment is inherited (PATH/HOME/locale/proxy keep executable
    launchers working), but every credential-shaped name is removed before the
    spawn: ``*_API_KEY``, ``*_TOKEN``, ``*_SECRET``, ``*_PASSWORD``,
    ``*_CREDENTIAL`` and ``*_AUTH*``. The host's gateway/provider keys must not
    reach a third-party MCP server by accident.

    The configured ``[tools.servers.*].env`` layer is applied *after* the
    scrub: a server that genuinely needs ``BRAVE_API_KEY`` gets exactly the
    configured (or ``${VAR}`` resolved) value, never an implicitly inherited
    one. A ``None`` value removes the inherited name.

    This is the single scrub definition shared by the manager transport and the
    legacy multi-server facade (``atlas.mcp.legacy_client``).
    """
    from atlas.engine.tools.child_process_env import mcp_child_process_env

    env = mcp_child_process_env()
    for name in [key for key in env if _SENSITIVE_CHILD_ENV.search(key)]:
        env.pop(name, None)
    for raw_key, raw_value in (explicit or {}).items():
        key = str(raw_key)
        existing = next(
            (item for item in env if item.casefold() == key.casefold()), key,
        )
        if raw_value is None:
            env.pop(existing, None)
        else:
            env[existing] = str(raw_value)
    return env


def _stdio_environment(explicit: Mapping[str, str] | None) -> dict[str, str]:
    """Backward-compatible private alias for :func:`stdio_child_env`."""
    return stdio_child_env(explicit)


def _with_bundled_node(command: str, env: dict[str, str]) -> dict[str, str]:
    """Prefer Atlas' bundled Node for node/npm/npx stdio launchers."""
    basename = Path(str(command or "")).name.lower()
    for suffix in (".cmd", ".exe", ".bat"):
        basename = basename.removesuffix(suffix)
    if basename not in {"node", "npm", "npx"}:
        return env
    try:
        from atlas.tools.node_runtime import resolve_node_runtime

        runtime = resolve_node_runtime()
    except (ImportError, OSError, ValueError, TypeError, RuntimeError, AttributeError):  # noqa: BLE001 - runtime probing must never block a connection
        log.warning("mcp.node_runtime_probe_failed", command=str(command))
        return env
    if not (runtime.bundled and runtime.executable):
        return env
    node_directory = str(runtime.executable.parent)
    env["PATH"] = os.pathsep.join(
        value for value in (node_directory, env.get("PATH", "")) if value
    )
    return env


class StdioTransport(_SdkSessionTransport):
    """Stdio MCP server adapter; the subprocess starts in :meth:`start`.

    A missing launcher is a *configuration* failure: the old path was deleted,
    the module is not installed, or the command is not on PATH. Retrying such a
    spawn six times only delays the inevitable and blocks every healthy server
    behind it, so :meth:`start` preflights the command and turns the SDK's
    generic failure into :class:`TransportConfigError` (``permanent = True``).
    """

    transport_name = "stdio"

    #: stderr markers that mean the launcher itself cannot ever start.
    _PERMANENT_STDERR_MARKERS = (
        "enoent",
        "cannot find module",
        "err_module_not_found",
        "module_not_found",
        "no such file or directory",
        "command not found",
        "is not recognized as an internal or external command",
        "not a valid win32 application",
        "permission denied",
        "eacces",
    )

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
        self._owned_errlog: Any | None = None

    def _effective_env(self) -> dict[str, str]:
        return _with_bundled_node(self.command, _stdio_environment(self.env))

    def _preflight_command(self) -> None:
        """Reject a launcher that cannot possibly be executed.

        ``shutil.which`` follows the same PATH/PATHEXT rules the OS uses, and a
        path-shaped command is checked relative to the configured ``cwd`` so a
        repo-relative script is validated without spawning anything.
        """
        env = self._effective_env()
        command = self.command
        base = Path(self.cwd) if self.cwd else None
        looks_like_path = os.path.dirname(command) != "" or base is not None
        candidate: Path | None = None
        if looks_like_path:
            candidate = Path(command).expanduser()
            if not candidate.is_absolute() and base is not None:
                candidate = base / candidate
            if candidate.exists():
                if candidate.is_dir():
                    raise TransportConfigError(
                        f"stdio command is a directory, not an executable: {command}"
                    )
                return
            if os.path.dirname(command):
                raise TransportConfigError(f"stdio command not found: {command}")
        path_value = env.get("PATH")
        if shutil.which(command, path=path_value) is None:
            raise TransportConfigError(f"stdio command not found on PATH: {command}")

    def _stderr_excerpt(self, limit: int = 4096) -> str:
        """Read the tail of the child's stderr without keeping the handle open."""
        file = self._owned_errlog
        if file is None:
            return ""
        try:
            file.flush()
            file.seek(0)
            data = file.read(limit)
        except (OSError, ValueError):
            return ""
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data or "")

    def _permanent_stderr_reason(self) -> str | None:
        excerpt = self._stderr_excerpt().lower()
        if not excerpt:
            return None
        for marker in self._PERMANENT_STDERR_MARKERS:
            if marker in excerpt:
                return marker
        return None

    async def start(self) -> None:
        self._preflight_command()
        try:
            await super().start()
        except TransportError:
            raise
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError) as exc:
            raise TransportConfigError(
                f"stdio launcher could not be started ({type(exc).__name__}): {self.command}",
                cause=exc,
            ) from exc
        except Exception as exc:
            marker = self._permanent_stderr_reason()
            if marker is not None:
                raise TransportConfigError(
                    "stdio launcher exited permanently "
                    f"(stderr matched {marker!r}): {self.command}",
                    cause=exc,
                ) from exc
            raise

    async def close(self) -> None:
        await super().close()
        owned, self._owned_errlog = self._owned_errlog, None
        if owned is not None:
            owned.close()

    def _open_wire(self) -> AbstractAsyncContextManager[Any]:
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        @asynccontextmanager
        async def wire() -> AsyncIterator[Any]:
            errlog = self._errlog
            if errlog is None:
                if self._owned_errlog is None:
                    self._owned_errlog = tempfile.TemporaryFile(mode="w+b")
                else:
                    # A reconnect must not let old stderr taint the classification
                    # of the new attempt.
                    self._owned_errlog.seek(0)
                    self._owned_errlog.truncate()
                errlog = self._owned_errlog
            parameters = StdioServerParameters(
                command=self.command,
                args=self.args,
                env=self._effective_env(),
                cwd=self.cwd,
            )
            async with stdio_client(parameters, errlog=errlog) as streams:
                yield streams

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
        from mcp.client.streamable_http import streamable_http_client

        @asynccontextmanager
        async def wire() -> AsyncIterator[Any]:
            async with _ssrf_safe_http_client_factory()(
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
                httpx_client_factory=_ssrf_safe_http_client_factory(),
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
    the existing :class:`atlas.mcp.legacy_client.MCPServerConfig` instance: the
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
