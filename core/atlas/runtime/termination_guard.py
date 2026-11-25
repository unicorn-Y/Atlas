"""Turn termination signals into an exception for the duration of a block.

A ``finally`` block or an ``ExitStack`` never runs when the process dies from the default
SIGTERM disposition, so the cleanup those blocks perform (unlink a hidden ``.partial``,
remove a staging directory) silently does not happen. Installing
:func:`unwind_on_termination` around the region that owns the temporary artifact makes a
termination signal raise ``SystemExit(128 + signum)`` in the main thread, so ordinary
unwinding runs and the process still reports a signal-style exit status to its parent.

Covered signals: SIGTERM everywhere, SIGHUP on POSIX, and SIGBREAK on Windows (the
console control event that can actually be delivered to a Python process there). SIGINT
is deliberately excluded: CPython already raises ``KeyboardInterrupt`` for it, which
unwinds without help.

The previous handler is restored on exit. Custom handlers and ignored signals keep
their existing semantics, and worker threads leave process-wide handlers alone.
Uncatchable exits (SIGKILL, a hard console close) still require the caller's
abandoned-staging recovery protocol.
"""

from __future__ import annotations

import logging
import signal
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)


def _termination_signals() -> tuple[int, ...]:
    seen: list[int] = []
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if isinstance(signum, int) and signum not in seen:
            seen.append(signum)
    return tuple(seen)


TERMINATION_SIGNALS: tuple[int, ...] = _termination_signals()


def _exit_on_signal(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


@contextmanager
def unwind_on_termination() -> Generator[None, None, None]:
    """Unwind the enclosing ``with``/``finally`` blocks when a termination signal arrives."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    installed: list[tuple[int, Any]] = []
    for signum in TERMINATION_SIGNALS:
        try:
            previous = signal.getsignal(signum)
            # Embedded callers retain their own shutdown contract. A nested guard already
            # has the outer handler installed, so it needs no second installation.
            if previous != signal.SIG_DFL:
                continue
            signal.signal(signum, _exit_on_signal)
        except (OSError, ValueError, RuntimeError) as exc:
            # A platform that refuses one signal must not disable the guard entirely.
            logger.debug("could not install termination handler for %s: %s", signum, exc)
            continue
        installed.append((signum, previous))
    try:
        yield
    finally:
        for signum, previous in reversed(installed):
            try:
                signal.signal(signum, previous)
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("could not restore handler for %s: %s", signum, exc)


__all__ = ["TERMINATION_SIGNALS", "unwind_on_termination"]
