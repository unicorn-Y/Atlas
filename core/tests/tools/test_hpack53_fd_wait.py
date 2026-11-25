"""HPACK-53: fd readiness without the FD_SETSIZE ceiling (real fds, real pipes)."""

import os
import select
import selectors
import socket

import pytest

from atlas.engine.tools.fd_wait import (
    WAIT_INVALID,
    WAIT_READY,
    WAIT_TIMEOUT,
    FdWaiter,
    open_fd_waiter,
)


@pytest.mark.unit
def test_waiter_reports_real_socketpair_readiness() -> None:
    """DefaultSelector over a real socket fd: idle -> timeout, data -> ready."""
    left, right = socket.socketpair()
    try:
        waiter = open_fd_waiter(left.fileno())
        assert waiter is not None and waiter.invalid is False
        assert waiter.wait(0.05) == WAIT_TIMEOUT
        right.sendall(b"x")
        assert waiter.wait(2.0) == WAIT_READY
        assert left.recv(1) == b"x"
        waiter.close()
    finally:
        left.close()
        right.close()


@pytest.mark.unit
def test_negative_or_out_of_range_fd_is_invalid_not_eof() -> None:
    """An unusable fd yields the invalid state, never the closed/EOF answer."""
    waiter = open_fd_waiter(-1)
    assert waiter is not None
    assert waiter.invalid is True
    assert waiter.wait(0.1) == WAIT_INVALID
    waiter.close()


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="Windows SOCKET handles are not CRT fds (no fstat)")
def test_genuinely_closed_fd_is_reported_as_none() -> None:
    """Only EBADF maps to the EOF-equivalent None; a real pipe fd is open first."""
    read_fd, write_fd = os.pipe()
    try:
        waiter = open_fd_waiter(read_fd)
        assert waiter is not None and waiter.invalid is False
        waiter.close()
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert open_fd_waiter(read_fd) is None


@pytest.mark.unit
def test_eof_is_readable_and_distinct_from_invalid() -> None:
    """EOF is a readiness event (read returns b''); invalid never masquerades as it."""
    left, right = socket.socketpair()
    try:
        waiter = open_fd_waiter(left.fileno())
        assert waiter is not None and waiter.invalid is False
        right.close()
        assert waiter.wait(2.0) == WAIT_READY
        assert left.recv(1) == b""
        assert waiter.wait(2.0) == WAIT_READY  # EOF keeps the fd readable
        waiter.close()
        invalid = open_fd_waiter(-1)
        assert invalid.wait(0.05) == WAIT_INVALID
        invalid.close()
    finally:
        left.close()
        try:
            right.close()
        except OSError:
            pass


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="FD_SETSIZE ceiling and RLIMIT_NOFILE are POSIX")
def test_fd_above_fd_setsize_is_waited_without_valueerror() -> None:
    """The reported bug: fd>=1024 makes select.select raise and output gets dropped.

    Open 1200 real fds first, then create a pipe so its fd is above FD_SETSIZE, prove
    ``select.select`` raises ValueError on it, and prove FdWaiter still sees readiness.
    """
    resource = pytest.importorskip("resource")
    target = 1200
    headroom = 256  # room for the fds the process already holds, the pipe and the selector
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = min(target + headroom, hard)
    if soft < wanted:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ValueError, OSError):
            pytest.skip("RLIMIT_NOFILE cannot be raised above FD_SETSIZE on this host")
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < wanted:
        pytest.skip("RLIMIT_NOFILE is too low to open 1200 fds on this host")

    opened: list[int] = []
    try:
        for _ in range(target):
            opened.append(os.open(os.devnull, os.O_RDONLY))
        read_fd, write_fd = os.pipe()
        try:
            if read_fd < 1024:
                pytest.skip("could not obtain an fd at or above FD_SETSIZE")
            with pytest.raises(ValueError):
                select.select([read_fd], [], [], 0)
            waiter = open_fd_waiter(read_fd)
            assert waiter is not None and waiter.invalid is False
            os.write(write_fd, b"payload")
            assert waiter.wait(2.0) == WAIT_READY
            assert os.read(read_fd, 64) == b"payload"
            waiter.close()
        finally:
            os.close(read_fd)
            os.close(write_fd)
    finally:
        for descriptor in opened:
            try:
                os.close(descriptor)
            except OSError:
                pass


@pytest.mark.unit
@pytest.mark.skipif(os.name == "nt", reason="select.poll is POSIX-only")
def test_poll_engine_waits_on_a_real_pipe() -> None:
    """The fd-free poll fallback is a real wait engine, not just an import."""
    read_fd, write_fd = os.pipe()
    try:
        waiter = FdWaiter(read_fd, selectors.PollSelector)
        assert waiter.invalid is False
        assert waiter.wait(0.05) == WAIT_TIMEOUT
        os.write(write_fd, b"data")
        assert waiter.wait(2.0) == WAIT_READY
        assert os.read(read_fd, 64) == b"data"
        waiter.close()
    finally:
        os.close(read_fd)
        os.close(write_fd)
