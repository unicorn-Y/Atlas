"""ANSI-aware output helper for the native Atlas TUI.

The TUI never imports Rich: this module is the only place that knows escape
codes.  Colour is enabled only for a real terminal, so piped output, logs and
tests stay plain text.
"""

from __future__ import annotations

from typing import TextIO

__all__ = ["StreamWriter", "Styles", "is_tty"]

Styles = dict[str, str]

_STYLE_CODES: dict[str, str] = {
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "cyan": "\x1b[36m",
}
_RESET = "\x1b[0m"


def is_tty(stream: object) -> bool:
    """Whether ``stream`` is an interactive terminal (never raises)."""
    checker = getattr(stream, "isatty", None)
    if checker is None or not callable(checker):
        return False
    try:
        return bool(checker())
    except (OSError, ValueError):
        return False


class StreamWriter:
    """Minimal line writer with optional ANSI styling."""

    def __init__(self, stream: TextIO, *, color: bool | None = None) -> None:
        self.stream = stream
        self.color = is_tty(stream) if color is None else color
        self._line_open = False

    @property
    def line_open(self) -> bool:
        """Whether the last write left an unfinished line."""
        return self._line_open

    def write(self, text: str) -> None:
        """Write ``text`` without adding a newline and flush immediately."""
        if not text:
            return
        self.stream.write(text)
        flush = getattr(self.stream, "flush", None)
        if callable(flush):
            flush()
        tail = text.rsplit("\n", 1)[-1]
        self._line_open = bool(tail)

    def line(self, text: str = "") -> None:
        """Write ``text`` followed by a newline."""
        self.write(text + "\n")

    def ensure_newline(self) -> None:
        """Close an unfinished line, if any."""
        if self._line_open:
            self.line()

    def style(self, text: str, style: str) -> str:
        """Wrap ``text`` in ANSI styling when colour is enabled."""
        code = _STYLE_CODES.get(style)
        if not self.color or not code:
            return text
        return f"{code}{text}{_RESET}"

    def dim(self, text: str) -> str:
        """Dim styling shortcut."""
        return self.style(text, "dim")

    def bold(self, text: str) -> str:
        """Bold styling shortcut."""
        return self.style(text, "bold")

    def card(self, title: str, detail: str = "") -> str:
        """Format a compact single-line status card for queue/workflow state."""
        body = f" {title} " + (f"· {detail} " if detail else "")
        return self.dim(f"[{body.strip()}]")
