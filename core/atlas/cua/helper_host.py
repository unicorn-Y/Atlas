"""Lifecycle-gated host for the CUA helper broker transport.

The transport itself (:mod:`atlas.cua.peer_transport`) refuses to fabricate
peer identity; this module adds the missing *host* half:

* a broker server is only started when the lifecycle reports an installed,
  signature-verified, running and healthy helper;
* the launcher identity/passphrase comes from the lifecycle's verified
  executable identity, never from the request;
* the handler can be injected so tests (and a future signed helper driver)
  share the exact same gate without opening a real socket/pipe;
* on Windows the host uses :class:`BrokerPipeServer` (named pipe +
  ``GetNamedPipeClientProcessId``); on macOS/Linux it uses the AF_UNIX socket
  server.  The pipe transport can be injected for tests or an Electron-owned
  implementation, but peer validation always remains kernel-backed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .broker import BrokerPeer
from .errors import CUA_BROKER_UNAVAILABLE, CuaError
from .peer_transport import (
    BrokerPipeServer,
    BrokerSocketServer,
    PeerTransportError,
    named_pipe_supported,
    peer_transport_capabilities,
)

BrokerHandler = Callable[[dict[str, Any], BrokerPeer], Mapping[str, Any]]


class HelperBrokerHost:
    """Owns at most one lifecycle-gated helper broker server per process."""

    def __init__(
        self,
        lifecycle: Any,
        *,
        handler: BrokerHandler | None = None,
        socket_path: str | Path | None = None,
        pipe_name: str | None = None,
        transport: str | None = None,
        pipe_transport_factory: Callable[[], Any] | None = None,
        client_pid_of: Callable[[Any], int | None] | None = None,
        server_factory: Callable[[BrokerHandler], Any] | None = None,
        parent_of: Mapping[int, int] | Callable[[int], int | None] | None = None,
    ) -> None:
        self.lifecycle = lifecycle
        self.handler = handler or (
            lambda request, peer: {"ok": True, "helper_id": peer.helper_id}
        )
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.pipe_name = pipe_name
        requested = str(transport or "").strip().lower()
        if requested not in {"", "auto", "named-pipe", "named_pipe", "pipe", "socket", "af-unix"}:
            requested = ""
        self.transport = requested or ("named-pipe" if named_pipe_supported() else "socket")
        self.pipe_transport_factory = pipe_transport_factory
        self.client_pid_of = client_pid_of
        self.server_factory = server_factory
        self.parent_of = parent_of
        self._server: Any | None = None

    # -- gates ----------------------------------------------------------
    def gate(self) -> dict[str, Any]:
        """Current lifecycle evidence; every field comes from the lifecycle."""
        status = self.lifecycle.status()
        verified = bool(status.get("verified"))
        running = bool(status.get("running"))
        healthy = bool(status.get("healthy"))
        return {
            "installed": bool(status.get("installed")),
            "verified": verified,
            "running": running,
            "healthy": healthy,
            "helper_id": str(status.get("helper_id") or getattr(self.lifecycle, "helper_id", "")),
            "version": status.get("version"),
            "launcher_identity": getattr(self.lifecycle, "launcher_identity", None),
            "available": bool(status.get("installed")) and verified and running and healthy,
        }

    def _refusal(self) -> CuaError:
        gate = self.gate()
        return CuaError(
            CUA_BROKER_UNAVAILABLE,
            "The CUA helper broker cannot start until the helper is installed, "
            "signature-verified, running and healthy.",
            details={"gate": gate},
        )

    # -- lifecycle ------------------------------------------------------
    def start(self) -> dict[str, Any]:
        gate = self.gate()
        if not gate["available"]:
            raise self._refusal()
        if self._server is not None:
            return self.status()
        if self.server_factory is not None:
            server = self.server_factory(self.handler)
        elif self.transport in {"named-pipe", "pipe"}:
            try:
                server = BrokerPipeServer(
                    self.lifecycle.broker,
                    helper_id=self.lifecycle.helper_id,
                    launcher_pid=self.lifecycle.launcher_pid,
                    launcher_identity=str(self.lifecycle.launcher_identity or ""),
                    launcher_verified=True,
                    pipe_name=self.pipe_name,
                    transport_factory=self.pipe_transport_factory,
                    client_pid_of=self.client_pid_of,
                    handler=self.handler,
                    parent_of=self.parent_of,
                )
            except PeerTransportError as exc:
                raise CuaError(exc.code, exc.message, details=exc.details) from exc
        else:
            try:
                server = BrokerSocketServer(
                    self.lifecycle.broker,
                    helper_id=self.lifecycle.helper_id,
                    launcher_pid=self.lifecycle.launcher_pid,
                    launcher_identity=str(self.lifecycle.launcher_identity or ""),
                    launcher_verified=True,
                    socket_path=self.socket_path,
                    handler=self.handler,
                    parent_of=self.parent_of,
                )
            except PeerTransportError as exc:
                raise CuaError(exc.code, exc.message, details=exc.details) from exc
        try:
            server.start()
        except PeerTransportError as exc:
            raise CuaError(exc.code, exc.message, details=exc.details) from exc
        self._server = server
        return self.status()

    def stop(self) -> dict[str, Any]:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.stop()
            except (OSError, RuntimeError, ValueError):
                pass
        return self.status()

    def status(self) -> dict[str, Any]:
        gate = self.gate()
        server = self._server
        running = bool(getattr(server, "running", False)) if server is not None else False
        transport = peer_transport_capabilities()
        if server is not None and hasattr(server, "status"):
            try:
                transport = {**transport, **dict(server.status())}
            except (OSError, RuntimeError, ValueError, TypeError):
                pass
        return {
            "ok": gate["available"],
            "running": running,
            "gate": gate,
            "transport_preference": "named-pipe" if self.transport in {"named-pipe", "pipe"} else "af-unix",
            "transport": transport,
        }


__all__ = ["BrokerHandler", "HelperBrokerHost"]