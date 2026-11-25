"""Unit tests for request-before dead-connection sweeping (HPACK-51 workstation 1)."""

from __future__ import annotations

import json
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.models import dead_conn_sweep as sweep

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# socket_is_dead
# ---------------------------------------------------------------------------


def test_socketpair_peer_closed_is_dead():
    local, peer = socket.socketpair()
    try:
        assert sweep.socket_is_dead(local) is False  # no data pending: healthy
        peer.close()
        assert sweep.socket_is_dead(local) is True
    finally:
        local.close()


def test_socketpair_peer_half_close_is_dead():
    local, peer = socket.socketpair()
    try:
        peer.shutdown(socket.SHUT_WR)
        assert sweep.socket_is_dead(local) is True
    finally:
        local.close()
        peer.close()


def test_socket_is_dead_restores_timeout_and_never_blocks():
    local, peer = socket.socketpair()
    try:
        local.settimeout(7.5)
        assert sweep.socket_is_dead(local) is False
        assert local.gettimeout() == 7.5
        peer.close()
        assert sweep.socket_is_dead(local) is True
        assert local.gettimeout() == 7.5
    finally:
        local.close()


def test_socket_is_dead_none_and_bad_socket():
    assert sweep.socket_is_dead(None) is False
    closed = socket.socket()
    closed.close()
    assert sweep.socket_is_dead(closed) is True


# ---------------------------------------------------------------------------
# Defensive pool walking
# ---------------------------------------------------------------------------


def test_sweep_tolerates_unknown_client_shapes():
    assert sweep.sweep_client_pool(object()) == 0
    assert sweep.sweep_client_pool(None) == 0
    assert sweep.PoolView(object()).connections() == 0
    assert sweep.PoolView(object()).dead() == 0
    assert sweep.PoolView(object()).sweep() == 0


def test_pool_view_reports_connection_count():
    client = httpx.Client(trust_env=False)
    try:
        view = sweep.PoolView(client)
        assert view.connections() >= 0
        assert view.dead() == 0
        assert view.sweep() == 0
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Real loopback acceptance: server closes a keep-alive socket, next request works
# ---------------------------------------------------------------------------


class _KeepAliveThenCloseHandler(BaseHTTPRequestHandler):
    """Keeps the connection open (normal keep-alive), records it, and lets the test close it.

    The close must happen AFTER httpx returns the connection to its pool: httpcore
    prunes a socket that is already readable when the response closes, but a peer that
    dies while the connection sits idle stays pooled until the next request.
    """

    protocol_version = "HTTP/1.1"
    response_sent = threading.Event()
    connections: list = []

    def do_GET(self):  # noqa: N802 - stdlib handler contract
        type(self).connections.append(self.connection)
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        type(self).response_sent.set()

    def log_message(self, *args):
        return


def _reset_handler() -> None:
    _KeepAliveThenCloseHandler.response_sent = threading.Event()
    _KeepAliveThenCloseHandler.connections = []


def _serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveThenCloseHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _close_server_side(connection) -> None:
    """Simulate a peer that dies while the connection sits idle in the client pool."""
    try:
        connection.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    try:
        connection.close()
    except OSError:
        pass


def test_loopback_dead_keep_alive_evicted_and_next_request_succeeds():
    _reset_handler()
    server, thread = _serve()
    client = httpx.Client(
        trust_env=False,
        timeout=5.0,
        limits=httpx.Limits(max_keepalive_connections=5, keepalive_expiry=60.0),
    )
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/health"
        first = client.get(url)
        assert first.status_code == 200
        assert first.json()["ok"] is True
        assert _KeepAliveThenCloseHandler.response_sent.wait(2.0)

        assert sweep.PoolView(client).connections() == 1
        pooled_socket = next(
            sock
            for conn in sweep.iter_pool_connections(client)
            if (sock := sweep._socket_of(conn)) is not None
        )
        assert not sweep.socket_is_dead(pooled_socket)
        assert sweep.PoolView(client).dead() == 0

        _close_server_side(_KeepAliveThenCloseHandler.connections[0])
        readable, _, _ = select.select([pooled_socket], [], [], 2.0)
        assert readable, "peer FIN never became readable on the pooled socket"

        assert sweep.PoolView(client).dead() >= 1
        evicted = sweep.sweep_client_pool(client)
        assert evicted >= 1
        assert sweep.sweep_client_pool(client) == 0  # idempotent: nothing left to evict

        second = client.get(url)
        assert second.status_code == 200
        assert second.json()["ok"] is True
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_pre_sweep_alias_works_on_real_client():
    _reset_handler()
    server, thread = _serve()
    client = httpx.Client(trust_env=False, timeout=5.0)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/health"
        assert client.get(url).status_code == 200
        assert _KeepAliveThenCloseHandler.response_sent.wait(2.0)
        _close_server_side(_KeepAliveThenCloseHandler.connections[0])
        pooled_socket = next(
            sock
            for conn in sweep.iter_pool_connections(client)
            if (sock := sweep._socket_of(conn)) is not None
        )
        readable, _, _ = select.select([pooled_socket], [], [], 2.0)
        assert readable
        assert sweep.pre_sweep(client) == 1
        assert client.get(url).status_code == 200
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
