"""Terminal mode guard for the native Atlas TUI.

The guard captures the console mode, switches stdin to character-at-a-time
input without echo, and restores the captured mode in ``finally``.  POSIX uses
``termios``; Windows uses ``GetConsoleMode`` / ``SetConsoleMode`` through
``ctypes``.  On a non-TTY stream the guard is a pure no-op, which keeps piped
runs and tests safe.  Every operation is idempotent, and restoring twice never
touches the console again.
"""

from __future__ import annotations

import contextlib
import os
import sys
from types import TracebackType
from typing import Any, Protocol, TextIO

from atlas.tui.render import StreamWriter, is_tty

__all__ = [
    "ConsoleModeBackend",
    "NullConsoleBackend",
    "PosixConsoleBackend",
    "RecordingConsoleBackend",
    "TerminalModeGuard",
    "WindowsConsoleBackend",
    "default_backend",
    "terminal_mode_guard",
]


class ConsoleModeBackend(Protocol):
    """Platform hook: enter character mode and later restore the old mode."""

    @property
    def active(self) -> bool:
        """Whether this backend can change a real console."""

    def enable(self) -> Any:
        """Switch the console to interactive mode; return a restore token."""

    def restore(self, token: Any) -> None:
        """Restore the mode captured by :meth:`enable`."""


class NullConsoleBackend:
    """No-op backend for non-TTY streams."""

    active = False

    def enable(self) -> None:
        """Nothing to change."""
        return None

    def restore(self, token: Any) -> None:
        """Nothing to restore."""
        return None


class RecordingConsoleBackend:
    """In-process backend that records enable/restore calls.

    Used by tests and diagnostics instead of touching a console.  It is a real
    implementation of the protocol, not a mock.
    """

    active = True

    def __init__(self) -> None:
        self.enabled = 0
        self.tokens: list[Any] = []
        self.restored: list[Any] = []
        self._sequence = 0

    def enable(self) -> Any:
        self.enabled += 1
        self._sequence += 1
        token = ("recording-mode", self._sequence)
        self.tokens.append(token)
        return token

    def restore(self, token: Any) -> None:
        self.restored.append(token)


class PosixConsoleBackend:
    """``termios`` backend: disable canonical mode and echo on stdin."""

    active = True

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def enable(self) -> Any:
        import termios

        original = termios.tcgetattr(self._fd)
        raw = [list(item) if isinstance(item, list) else item for item in original]
        raw[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN | termios.ISIG)
        raw[0] &= ~getattr(termios, "IXON", 0)
        raw[6][termios.VMIN] = 1
        raw[6][termios.VTIME] = 0
        termios.tcsetattr(self._fd, termios.TCSAFLUSH, raw)
        return original

    def restore(self, token: Any) -> None:
        if token is None:
            return
        import termios

        termios.tcsetattr(self._fd, termios.TCSAFLUSH, token)


class WindowsConsoleBackend:
    """Console mode backend using ``GetConsoleMode``/``SetConsoleMode``."""

    active = True

    _ENABLE_PROCESSED_INPUT = 0x0001
    _ENABLE_LINE_INPUT = 0x0002
    _ENABLE_ECHO_INPUT = 0x0004
    _ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
    _ENABLE_EXTENDED_FLAGS = 0x0080

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def _kernel32(self) -> Any:
        import ctypes

        return ctypes.windll.kernel32

    def _handle(self) -> Any:
        import msvcrt

        return msvcrt.get_osfhandle(self._fd)

    def enable(self) -> Any:
        kernel32 = self._kernel32()
        handle = self._handle()
        mode = _dword()
        if not kernel32.GetConsoleMode(handle, _byref(mode)):
            return None
        original = mode.value
        desired = original | self._ENABLE_VIRTUAL_TERMINAL_INPUT | self._ENABLE_EXTENDED_FLAGS
        desired &= ~(
            self._ENABLE_LINE_INPUT | self._ENABLE_ECHO_INPUT | self._ENABLE_PROCESSED_INPUT
        )
        kernel32.SetConsoleMode(handle, desired)
        return original

    def restore(self, token: Any) -> None:
        if token is None:
            return
        kernel32 = self._kernel32()
        kernel32.SetConsoleMode(self._handle(), int(token))


def _dword() -> Any:
    import ctypes

    return ctypes.c_ulong(0)


def _byref(value: Any) -> Any:
    import ctypes

    return ctypes.byref(value)


def default_backend(stream: TextIO | None) -> ConsoleModeBackend:
    """Pick a backend for ``stream``; non-TTY streams get the no-op backend."""
    stdin = stream if stream is not None else sys.stdin
    if not is_tty(stdin):
        return NullConsoleBackend()
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return NullConsoleBackend()
    try:
        if os.name == "nt":
            return WindowsConsoleBackend(fd)
        return PosixConsoleBackend(fd)
    except (ImportError, OSError):
        return NullConsoleBackend()


class TerminalModeGuard:
    """Context manager that puts the console in character mode and restores it.

    Safe on non-TTY streams (no-op), idempotent, and restore is guaranteed by
    the context manager's ``finally`` as long as it is used as ``with``.
    """

    def __init__(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
        backend: ConsoleModeBackend | None = None,
        alternate_screen: bool = False,
        writer: StreamWriter | None = None,
    ) -> None:
        self._stdin = stdin if stdin is not None else sys.stdin
        self._stdout = stdout if stdout is not None else sys.stdout
        self._backend = backend if backend is not None else default_backend(self._stdin)
        self._alternate_screen = alternate_screen
        self._writer = writer or StreamWriter(self._stdout, color=False)
        self._token: Any = None
        self._entered = False
        self._arch = self._backend.active
        self._enable_error: str | None = None
        self._restore_error: str | None = None

    @property
    def backend(self) -> ConsoleModeBackend:
        """Backend selected for this guard."""
        return self._backend

    @property
    def entered(self) -> bool:
        """Whether the guard currently owns the console mode."""
        return self._entered

    @property
    def enable_error(self) -> str | None:
        """Last failure while entering character mode, if any."""
        return self._enable_error

    @property
    def restore_error(self) -> str | None:
        """Last failure while restoring the console mode, if any."""
        return self._restore_error

    def enter(self) -> TerminalModeGuard:
        """Enter character mode; repeated calls are no-ops."""
        if self._entered:
            return self
        self._entered = True
        if not self._arch:
            return self
        try:
            self._token = self._backend.enable()
        except Exception as exc:  # noqa: BLE001 - a console race must never kill chat
            self._enable_error = f"{type(exc).__name__}: {exc}"
            self._arch = False
            self._token = None
            return self
        if self._token is not None and self._alternate_screen:
            self._writer.write("\x1b[?1049h")
        return self

    def restore(self) -> None:
        """Restore the console mode; repeated calls are no-ops."""
        if not self._entered:
            return
        self._entered = False
        if not self._arch:
            return
        token, self._token = self._token, None
        if token is not None and self._alternate_screen:
            self._writer.write("\x1b[?1049l")
        try:
            self._backend.restore(token)
        except Exception as exc:  # noqa: BLE001 - restoration is best effort
            self._restore_error = f"{type(exc).__name__}: {exc}"

    def __enter__(self) -> TerminalModeGuard:
        return self.enter()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self.restore()
        return False


@contextlib.contextmanager
def terminal_mode_guard(
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    backend: ConsoleModeBackend | None = None,
    alternate_screen: bool = False,
    writer: StreamWriter | None = None,
):
    """Context-manager form of :class:`TerminalModeGuard`."""
    guard = TerminalModeGuard(
        stdin=stdin,
        stdout=stdout,
        backend=backend,
        alternate_screen=alternate_screen,
        writer=writer,
    )
    with guard:
        yield guard
