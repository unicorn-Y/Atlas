"""POSIX fd-readiness waiting without the ``FD_SETSIZE`` ceiling.

Source: upstream agent@1bddac5b8c (MIT).

``select.select()`` raises ``ValueError: filedescriptor out of range`` once an fd
reaches ``FD_SETSIZE`` (1024 on most builds). A long-lived gateway/desktop process
holds that many open fds (browser sessions, MCP pipes, file handles), and the stdout
drain used to swallow that ValueError as "fd already closed" — silently discarding
the rest of a command's output with no warning.

``selectors.DefaultSelector`` (epoll on Linux, kqueue on macOS) has no ``FD_SETSIZE``
ceiling, so readiness is awaited through it. Two fallbacks matter:

* ``select.poll`` needs no extra fd of its own, so it is used when the selector
  itself cannot be created (``EMFILE``: the process is at its fd limit) but the
  target fd is still live. On macOS ``poll()`` does not support device fds and
  reports a PTY master as ``POLLNVAL`` (i.e. "ready" at once) — that must never be
  mistaken for readability, so it maps to the invalid state.
* A truly invalid fd (negative / out of range) is reported as ``WAIT_INVALID``,
  which the drain distinguishes from EOF: EOF means "all writers closed", invalid
  means "this wait cannot observe the stream" and is logged, not silently dropped.
"""

from __future__ import annotations

import errno
import os
import select
import selectors
import stat
import sys

#: ``wait()`` result: the timeout elapsed with no readiness event.
WAIT_TIMEOUT = 0
#: ``wait()`` result: the fd is readable (EOF and hangup count as readable).
WAIT_READY = 1
#: ``wait()`` result: the fd cannot be waited on — NOT EOF and NOT a timeout.
WAIT_INVALID = -1

_HAS_POLL = hasattr(select, "poll")
# ``selectors.PollSelector`` is absent on Windows (no select.poll); look it up safely.
_POLL_SELECTOR_CLS = getattr(selectors, "PollSelector", None)


class FdWaiter:
    """Readability wait on one fd.

    A selector owns an fd of its own (epoll/kqueue), so create one per reader
    lifetime and ``close()`` it when the reader is done. Passing
    ``selector_cls=selectors.PollSelector`` switches to the fd-free ``poll`` engine
    (with explicit ``POLLNVAL`` detection).
    """

    def __init__(self, fd: int, selector_cls=None, *, invalid: bool = False):
        self.fd = fd
        self.invalid = invalid
        self._selector = None
        self._poller = None
        if invalid:
            return
        if not isinstance(fd, int) or fd < 0:
            self.invalid = True
            return
        if selector_cls is None:
            selector_cls = selectors.DefaultSelector
        if _POLL_SELECTOR_CLS is not None and selector_cls is _POLL_SELECTOR_CLS:
            if not _HAS_POLL:  # Windows has no select.poll
                self.invalid = True
                return
            self._poller = select.poll()
            self._poller.register(fd, select.POLLIN | select.POLLPRI)
            return
        selector = selector_cls()
        try:
            selector.register(fd, selectors.EVENT_READ)
        except BaseException:
            selector.close()
            raise
        self._selector = selector

    @classmethod
    def invalid_waiter(cls, fd: int) -> FdWaiter:
        """An inert waiter whose every ``wait()`` returns :data:`WAIT_INVALID`."""
        return cls(fd, invalid=True)

    def wait(self, timeout_s: float) -> int:
        """One bounded readiness check.

        Returns :data:`WAIT_READY` as soon as the fd is readable (EOF and hangup
        included), :data:`WAIT_TIMEOUT` when *timeout_s* elapses idle, and
        :data:`WAIT_INVALID` when the wait itself cannot observe the fd.
        """
        if self.invalid:
            return WAIT_INVALID
        if self._poller is not None:
            try:
                events = self._poller.poll(max(0, int(max(timeout_s, 0.0) * 1000)))
            except (OSError, ValueError):
                return WAIT_INVALID
            if not events:
                return WAIT_TIMEOUT
            mask = events[0][1]
            if mask & select.POLLNVAL:
                # macOS reports a PTY master this way; it is not readability.
                return WAIT_INVALID
            if mask & (select.POLLIN | select.POLLPRI | select.POLLHUP | select.POLLERR):
                return WAIT_READY
            return WAIT_TIMEOUT
        try:
            return WAIT_READY if self._selector.select(max(timeout_s, 0.0)) else WAIT_TIMEOUT
        except (ValueError, OSError):
            return WAIT_INVALID

    def close(self) -> None:
        if self._selector is not None:
            self._selector.close()
            self._selector = None
        self._poller = None


def open_fd_waiter(fd: int, *, selector_cls=None) -> FdWaiter | None:
    """Return a waiter for *fd*, or ``None`` only when the fd is genuinely closed.

    ``None`` means ``EBADF`` — the caller may treat that as EOF because there is
    nothing left to drain. Every other failure is distinguished: a negative or
    out-of-range fd yields a waiter whose ``invalid`` flag is set and whose
    ``wait()`` returns :data:`WAIT_INVALID` (never EOF), and a selector that cannot
    be created (``EMFILE``) falls back to the fd-free ``poll`` engine so live output
    is never reported as closed. The macOS PTY case raises because ``poll`` is no
    wait at all there.
    """
    if not isinstance(fd, int) or fd < 0:
        return FdWaiter.invalid_waiter(fd)
    if os.name != "nt":
        # Decide EBADF before the selector allocates its own descriptor: a closed fd's
        # number can otherwise be handed to the selector and register a different object.
        try:
            os.fstat(fd)
        except OSError as exc:
            if exc.errno == errno.EBADF:
                return None  # genuinely closed: the only case the caller may treat as EOF
    if selector_cls is None:
        selector_cls = selectors.DefaultSelector
    try:
        return FdWaiter(fd, selector_cls)
    except ValueError:
        # Out of range for this selector implementation: invalid, not EOF.
        return FdWaiter.invalid_waiter(fd)
    except OSError as exc:
        if exc.errno == errno.EBADF:
            return None
        if sys.platform == "darwin":
            try:
                is_device = stat.S_ISCHR(os.fstat(fd).st_mode)
            except OSError:
                is_device = False
            if is_device:
                raise  # poll() is no wait at all for a macOS PTY: never spin on it
        if selector_cls is _POLL_SELECTOR_CLS or not _HAS_POLL:
            return FdWaiter.invalid_waiter(fd)
        # EMFILE: the selector could not be created but the fd is still live.
        return FdWaiter(fd, _POLL_SELECTOR_CLS)
