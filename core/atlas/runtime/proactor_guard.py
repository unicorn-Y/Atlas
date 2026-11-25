"""Keep a Windows proactor listener alive when a peer resets before it is accepted.

CPython's proactor ``_start_serving`` closes the listening socket on any
``OSError`` raised while an accept is in flight. On Windows a client that resets
while it waits in the listen queue fails the next accept with ``WinError 64``
(``ERROR_NETNAME_DELETED``), and ``getpeername()`` after ``AcceptEx`` can fail
with ``WinError 10014`` (``WSAEFAULT``). Either one kills the API port while the
process keeps running, so every later dial is refused until a restart.

The guard wraps the proactor's ``accept`` rather than ``_start_serving``: a
CPython that already handles the reset keeps its own serving loop, and any
other accept failure still reaches it unchanged. Descriptor ownership stays
with the existing serving loop, so this module never touches sockets itself
except to close a connection that arrived after shutdown won the race.
"""

from __future__ import annotations

import asyncio
import logging
from asyncio.proactor_events import BaseProactorEventLoop
from collections.abc import Callable
from contextlib import suppress
from typing import Any

logger = logging.getLogger(__name__)

#: ERROR_NETNAME_DELETED, WSAECONNRESET, and WSAEFAULT after a failed getpeername.
_DROPPED_PEER_WINERRORS = frozenset({64, 10054, 10014})


def dropped_peer(exc: BaseException) -> bool:
    """True when an accept failed because its client went away, not the listener."""
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
        return True
    return getattr(exc, "winerror", None) in _DROPPED_PEER_WINERRORS


class GuardedAccept:
    """A proactor ``accept(listener)`` that outlives peers resetting mid-accept.

    The returned future completes with the same ``(connection, address)`` pair
    the wrapped accept produces. A dropped peer at completion time is logged
    and the accept is re-armed; any other error, and cancellation, pass through
    unchanged. If the caller's future was already cancelled or completed (the
    server is shutting down), a connection delivered late is closed instead of
    leaked.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, accept: Callable[[Any], Any]) -> None:
        self._loop = loop
        self._accept = accept

    def _issue_accept(self, listener: Any) -> Any:
        try:
            return self._accept(listener)
        except OSError as exc:
            # AcceptEx can report a peer reset before it returns a future. Only
            # a completion-time WSAEFAULT can come from getpeername, so a
            # submission-time 10014 means the listener itself is unusable and
            # must reach the serving loop.
            if not dropped_peer(exc) or getattr(exc, "winerror", None) == 10014:
                raise
            failed = self._loop.create_future()
            # The accept frame holds its unused socket; a retry needs only the error.
            failed.set_exception(exc.with_traceback(None))
            return failed

    def __call__(self, listener: Any) -> asyncio.Future[Any]:
        outer: asyncio.Future[Any] = self._loop.create_future()
        pending = self._issue_accept(listener)

        def settle(inner: asyncio.Future[Any]) -> None:
            nonlocal pending
            if outer.done():
                # Shutdown won the race: nobody will take ownership of this connection.
                if not inner.cancelled() and inner.exception() is None:
                    result = inner.result()
                    connection = result[0] if isinstance(result, tuple) else result
                    _close_quietly(connection)
                return
            if inner.cancelled():
                outer.cancel()
                return
            exc = inner.exception()
            if exc is None:
                outer.set_result(inner.result())
                return
            if not dropped_peer(exc):
                outer.set_exception(exc)
                return
            logger.warning(
                "A client went away before the listener accepted it (%s); still listening", exc,
            )
            try:
                pending = self._issue_accept(listener)
            except OSError as rearm_exc:
                outer.set_exception(rearm_exc)
                return
            pending.add_done_callback(settle)

        def cancel_pending(done: asyncio.Future[Any]) -> None:
            if done.cancelled() and not pending.done():
                pending.cancel()

        pending.add_done_callback(settle)
        outer.add_done_callback(cancel_pending)
        return outer


def _close_quietly(connection: Any) -> None:
    """Close a late-arriving connection without letting a broken socket escape."""
    with suppress(Exception):
        close = getattr(connection, "close", None)
        if callable(close):
            close()


def install_proactor_accept_guard(loop: asyncio.AbstractEventLoop | None = None) -> bool:
    """Install the accept guard on a proactor loop; True when it is in place.

    ``loop`` defaults to the running loop. Selector loops, fake loops, loops
    without a proactor, and a missing running loop all return ``False``; the
    helper never raises out of a startup path. Installing twice is a no-op.
    """
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
    try:
        if not isinstance(loop, BaseProactorEventLoop):
            return False
        proactor = getattr(loop, "_proactor", None)
        if proactor is None:
            return False
        accept = getattr(proactor, "accept", None)
        if not callable(accept):
            return False
        if isinstance(accept, GuardedAccept):
            return True
        proactor.accept = GuardedAccept(loop, accept)
        return True
    except Exception:  # noqa: BLE001 - a startup guard must never abort the server
        logger.warning("proactor accept guard could not be installed", exc_info=True)
        return False
