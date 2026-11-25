"""HPACK-56: Windows proactor accept guard keeps a listener alive across peer resets.

The server scenario uses a real ``asyncio.ProactorEventLoop``, a real listening
socket and real TCP clients; only the first accept attempt is made to fail with
a dropped-peer error, which is exactly the production race.
"""

from __future__ import annotations

import asyncio
import socket
import sys

import pytest

from atlas.runtime.proactor_guard import (
    _DROPPED_PEER_WINERRORS,
    GuardedAccept,
    dropped_peer,
    install_proactor_accept_guard,
)

pytestmark = pytest.mark.unit

WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32", reason="proactor event loops exist on Windows only",
)


def test_dropped_peer_winerror_set_and_exception_types() -> None:
    assert _DROPPED_PEER_WINERRORS == frozenset({64, 10054, 10014})
    assert dropped_peer(ConnectionResetError(10054, "reset"))
    assert dropped_peer(ConnectionAbortedError(10053, "aborted"))
    assert dropped_peer(OSError(0, "netname deleted", None, 64))
    assert dropped_peer(OSError(0, "bad address", None, 10014))
    assert not dropped_peer(OSError(0, "access denied", None, 5))
    assert not dropped_peer(RuntimeError("not a peer error"))


def test_install_rejects_non_proactor_and_never_raises() -> None:
    # No running loop: install must answer False, not raise.
    assert install_proactor_accept_guard() is False
    # A selector loop is a legitimate loop with a different accept path.
    selector = asyncio.SelectorEventLoop()
    try:
        assert install_proactor_accept_guard(selector) is False
        assert not isinstance(selector._selector, GuardedAccept)
    finally:
        selector.close()
    # Fake/duck-typed loops are refused without touching their attributes.
    assert install_proactor_accept_guard(object()) is False


@WINDOWS_ONLY
def test_install_on_real_proactor_is_idempotent() -> None:
    loop = asyncio.ProactorEventLoop()
    try:
        assert install_proactor_accept_guard(loop) is True
        installed = loop._proactor.accept
        assert isinstance(installed, GuardedAccept)
        assert install_proactor_accept_guard(loop) is True
        assert loop._proactor.accept is installed
    finally:
        loop.close()


@WINDOWS_ONLY
def test_listener_survives_first_accept_peer_reset() -> None:
    loop = asyncio.ProactorEventLoop()
    try:
        loop.run_until_complete(_serve_across_reset(loop))
    finally:
        loop.close()


class _EchoProtocol(asyncio.Protocol):
    def __init__(self, accepted: list[str]) -> None:
        self._accepted = accepted

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._accepted.append("connected")


async def _serve_across_reset(loop: asyncio.ProactorEventLoop) -> None:
    real_accept = loop._proactor.accept
    attempts = {"count": 0}

    def reset_once_then_delegate(listener: socket.socket):
        attempts["count"] += 1
        if attempts["count"] == 1:
            # WinError 64: the peer disappeared while waiting in the listen queue.
            raise OSError(0, "netname deleted", None, 64)
        return real_accept(listener)

    loop._proactor.accept = GuardedAccept(loop, reset_once_then_delegate)
    accepted: list[str] = []
    server = await loop.create_server(
        lambda: _EchoProtocol(accepted), "127.0.0.1", 0,
    )
    try:
        host, port = server.sockets[0].getsockname()[:2]
        assert server.is_serving()

        _reader, first_writer = await asyncio.open_connection(host, port)
        assert attempts["count"] >= 2  # the reset was retried, not fatal
        assert server.is_serving()
        first_writer.close()
        await first_writer.wait_closed()

        # A second, independent client also reaches the same still-open listener.
        _reader2, second_writer = await asyncio.open_connection(host, port)
        try:
            assert accepted == ["connected", "connected"]
            assert server.is_serving()
        finally:
            second_writer.close()
            await second_writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


@WINDOWS_ONLY
def test_non_dropped_accept_error_passes_through() -> None:
    loop = asyncio.ProactorEventLoop()
    try:
        loop.run_until_complete(_non_dropped_raises(loop))
    finally:
        loop.close()


async def _non_dropped_raises(loop: asyncio.ProactorEventLoop) -> None:
    def denied(listener: object):
        failed = loop.create_future()
        failed.set_exception(OSError(0, "access denied", None, 5))
        return failed

    future = GuardedAccept(loop, denied)(object())
    with pytest.raises(OSError) as caught:
        await future
    assert caught.value.winerror == 5


@WINDOWS_ONLY
def test_submission_time_getpeername_failure_is_not_swallowed() -> None:
    loop = asyncio.ProactorEventLoop()
    try:
        def bad_getpeername(listener: object):
            raise OSError(0, "bad address", None, 10014)

        with pytest.raises(OSError) as caught:
            GuardedAccept(loop, bad_getpeername)(object())
        assert caught.value.winerror == 10014
    finally:
        loop.close()


@WINDOWS_ONLY
def test_late_connection_is_closed_when_outer_future_already_cancelled() -> None:
    loop = asyncio.ProactorEventLoop()
    try:
        loop.run_until_complete(_cancel_race_closes(loop))
    finally:
        loop.close()


class _FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def _cancel_race_closes(loop: asyncio.ProactorEventLoop) -> None:
    first: asyncio.Future = loop.create_future()
    first.set_exception(OSError(0, "reset", None, 10054))
    second: asyncio.Future = loop.create_future()
    issued = [first, second]

    def accept(listener: object):
        return issued.pop(0)

    connection = _FakeConnection()
    guarded = GuardedAccept(loop, accept)
    outer = guarded(object())
    # Let the failed submission re-arm the accept (pending <- second).
    await asyncio.sleep(0)
    assert not outer.done()
    # Shutdown cancels the caller's future, then the accept completes anyway.
    outer.cancel()
    second.set_result((connection, ("127.0.0.1", 1)))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert outer.cancelled()
    assert connection.closed is True
