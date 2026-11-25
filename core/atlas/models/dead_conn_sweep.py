"""Cheap pre-request sweep of dead keep-alive sockets in an httpx client pool.

A long-lived pool can hold a socket that the peer already closed (NAT/VPN idle timeout,
server restart). The next request then spends a full round trip, sometimes a billable
retry, to discover it. A non-blocking ``MSG_PEEK`` costs nothing and detects EOF or a
reset before the request is built.

``sweep_client_pool`` walks httpcore's private pool defensively: attribute names changed
across releases, so every step is guarded and an unreadable shape simply sweeps nothing.
The router calls :func:`pre_sweep` from ``_PooledClient.__enter__``.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import ssl
from collections.abc import Iterator
from typing import Any

logger = logging.getLogger(__name__)

_SOCKET_ATTRIBUTES = ("_sock", "_connection", "_network_stream", "stream", "_stream")


def _is_raw_socket(candidate: Any) -> bool:
    return isinstance(candidate, socket.socket) or (
        hasattr(candidate, "recv")
        and hasattr(candidate, "shutdown")
        and hasattr(candidate, "fileno")
    )


def _socket_of(candidate: Any, depth: int = 0):
    """Resolve the raw socket under an httpcore connection/stream wrapper."""
    if candidate is None or depth > 6:
        return None
    if _is_raw_socket(candidate):
        return candidate
    for attribute in _SOCKET_ATTRIBUTES:
        child = getattr(candidate, attribute, None)
        if child is None:
            continue
        found = _socket_of(child, depth + 1)
        if found is not None:
            return found
    getter = getattr(candidate, "get_extra_info", None)
    if callable(getter):
        with contextlib.suppress(Exception):
            info = getter("socket")
        if info is not None:
            return _socket_of(info, depth + 1)
    return None


def socket_is_dead(sock: Any) -> bool:
    """Probe socket health with a non-blocking peek; never blocks and restores the timeout.

    ``BlockingIOError`` (and TLS ``want read/write``) means no data is pending, which is a
    healthy idle keep-alive socket. ``b""`` is EOF, and any other socket error (reset,
    aborted, invalid FD) is dead.
    """
    if sock is None:
        return False
    previous = None
    with contextlib.suppress(OSError, ValueError):
        previous = sock.gettimeout()
    try:
        sock.setblocking(False)
    except (OSError, ValueError):
        return True
    try:
        try:
            flags = socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0)
            data = sock.recv(1, flags)
        except (BlockingIOError, InterruptedError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return False
        except ssl.SSLZeroReturnError:
            return True
        except OSError:
            return True
        except ValueError:
            return True
        return data == b""
    finally:
        with contextlib.suppress(OSError, ValueError):
            if previous is None:
                sock.setblocking(True)
            else:
                sock.settimeout(previous)


def _pool_objects(client: Any) -> list[Any]:
    transport = getattr(client, "_transport", None)
    pools: list[Any] = []
    pool = getattr(transport, "_pool", None)
    if pool is not None:
        pools.append(pool)
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict):
        transports = list(mounts.values())
    elif isinstance(mounts, (list, tuple)):
        transports = list(mounts)
    else:
        transports = []
    for mounted in transports:
        mounted_pool = getattr(mounted, "_pool", None)
        if mounted_pool is not None and mounted_pool not in pools:
            pools.append(mounted_pool)
    return pools


def iter_pool_connections(client: Any) -> Iterator[Any]:
    """Yield idle pooled connections; swallows private-attribute changes."""
    for pool in _pool_objects(client):
        try:
            connections = list(getattr(pool, "connections", None) or ())
        except Exception:  # noqa: BLE001, S112 - private pool internals are best-effort
            continue
        yield from connections


def _evict(connection: Any, sock: Any) -> None:
    closer = getattr(connection, "close", None)
    if callable(closer):
        try:
            closer()
            return
        except Exception:  # noqa: BLE001, S110 - fall back to the raw socket
            pass
    with contextlib.suppress(OSError, ValueError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def _already_closed(connection: Any) -> bool:
    """True when a resolved connection (or its socket) was already evicted."""
    checker = getattr(connection, "is_closed", None)
    if callable(checker):
        with contextlib.suppress(Exception):
            if checker():
                return True
    return False


def sweep_client_pool(client: Any) -> int:
    """Close dead keep-alive sockets in ``client``'s pool; return how many were evicted."""
    if client is None:
        return 0
    evicted = 0
    try:
        connections = list(iter_pool_connections(client))
    except Exception:  # noqa: BLE001 - a changed pool shape must not break a request
        return 0
    for connection in connections:
        try:
            if _already_closed(connection):
                continue
            sock = _socket_of(connection)
            if sock is None or not socket_is_dead(sock):
                continue
            _evict(connection, sock)
            evicted += 1
        except Exception:  # noqa: BLE001, S112 - one bad connection must not stop the sweep
            continue
    if evicted:
        logger.debug("Dead-connection pre-sweep evicted %d pooled socket(s)", evicted)
    return evicted


class PoolView:
    """Read-only view of a client pool the router can call around a request."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def connections(self) -> int:
        try:
            return len(list(iter_pool_connections(self.client)))
        except Exception:  # noqa: BLE001
            return 0

    def dead(self) -> int:
        count = 0
        for connection in iter_pool_connections(self.client):
            try:
                if _already_closed(connection):
                    continue
                sock = _socket_of(connection)
                if sock is not None and socket_is_dead(sock):
                    count += 1
            except Exception:  # noqa: BLE001, S112
                continue
        return count

    def sweep(self) -> int:
        return sweep_client_pool(self.client)


def pre_sweep(client: Any) -> int:
    """Alias for the router's ``_PooledClient.__enter__`` seam."""
    return sweep_client_pool(client)
