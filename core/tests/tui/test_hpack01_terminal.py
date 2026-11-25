"""Terminal mode guard tests: non-TTY no-op, idempotency, exception restore."""

from __future__ import annotations

import io

import pytest

from atlas.tui.render import StreamWriter, is_tty
from atlas.tui.terminal import (
    NullConsoleBackend,
    RecordingConsoleBackend,
    TerminalModeGuard,
    default_backend,
    terminal_mode_guard,
)

pytestmark = pytest.mark.unit


def test_string_streams_are_not_ttys() -> None:
    assert is_tty(io.StringIO()) is False
    assert is_tty(io.BytesIO()) is False
    assert is_tty(object()) is False


def test_non_tty_guard_is_a_noop() -> None:
    stdin = io.StringIO()
    stdout = io.StringIO()
    guard = TerminalModeGuard(stdin=stdin, stdout=stdout, alternate_screen=True)
    assert isinstance(guard.backend, NullConsoleBackend)
    assert guard.entered is False

    guard.enter()
    assert guard.entered is True
    assert stdout.getvalue() == ""
    guard.restore()
    assert guard.entered is False
    assert stdout.getvalue() == ""


def test_guard_enter_and_restore_are_idempotent() -> None:
    backend = RecordingConsoleBackend()
    guard = TerminalModeGuard(backend=backend, stdout=io.StringIO())
    guard.enter()
    token = backend.tokens[0]
    guard.enter()
    assert backend.enabled == 1

    guard.restore()
    guard.restore()
    assert backend.restored == [token]
    assert guard.entered is False


def test_restore_runs_when_body_raises() -> None:
    backend = RecordingConsoleBackend()
    guard = TerminalModeGuard(backend=backend, stdout=io.StringIO())
    with pytest.raises(RuntimeError):
        with guard:
            raise RuntimeError("app crashed")
    assert backend.enabled == 1
    assert backend.restored == [backend.tokens[0]]
    assert guard.entered is False


def test_alternate_screen_sequences_wrap_active_terminal() -> None:
    backend = RecordingConsoleBackend()
    stdout = io.StringIO()
    guard = TerminalModeGuard(
        backend=backend,
        stdout=stdout,
        alternate_screen=True,
        writer=StreamWriter(stdout, color=False),
    )
    with guard:
        assert "\x1b[?1049h" in stdout.getvalue()
    output = stdout.getvalue()
    assert output.count("\x1b[?1049h") == 1
    assert output.count("\x1b[?1049l") == 1
    assert output.index("\x1b[?1049h") < output.index("\x1b[?1049l")


def test_default_backend_is_null_for_non_tty() -> None:
    assert isinstance(default_backend(io.StringIO()), NullConsoleBackend)
    assert isinstance(default_backend(None), NullConsoleBackend)


def test_contextmanager_restores_on_exception() -> None:
    backend = RecordingConsoleBackend()
    with pytest.raises(ValueError):
        with terminal_mode_guard(backend=backend, stdout=io.StringIO()):
            raise ValueError("boom")
    assert backend.enabled == 1
    assert len(backend.restored) == 1


class BrokenConsoleBackend:
    """Backend whose console calls fail, to prove the guard never propagates."""

    active = True

    def enable(self) -> object:
        raise OSError("console disappeared")

    def restore(self, token: object) -> None:
        raise OSError(f"cannot restore {token!r}")


def test_guard_survives_backend_failures() -> None:
    stdout = io.StringIO()
    guard = TerminalModeGuard(backend=BrokenConsoleBackend(), stdout=stdout, alternate_screen=True)
    guard.enter()
    assert guard.entered is True
    assert guard.enable_error is not None
    assert stdout.getvalue() == ""
    guard.restore()
    assert guard.entered is False


def test_restore_failure_is_recorded_not_raised() -> None:
    class RestoreFailing(RecordingConsoleBackend):
        def restore(self, token: object) -> None:
            raise OSError("closed")

    guard = TerminalModeGuard(backend=RestoreFailing(), stdout=io.StringIO())
    guard.enter()
    guard.restore()
    assert guard.restore_error is not None
