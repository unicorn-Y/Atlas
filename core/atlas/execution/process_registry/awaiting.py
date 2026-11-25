"""Detect a background process that is blocked on an interactive prompt.

A process that printed ``Password:``, ``[y/N]``, ``Continue?``, ``>>> `` and then
stopped writing is waiting for stdin, not busy.  The detector scans the last
window of each stream after removing ANSI escape sequences and C0 controls, and
reports the prompt text when a known form appears at the end of the output.

Detection is fed live by the registry's pipe readers and can also rescan a log
tail after a checkpoint restore, so the same rules decide fresh and adopted
processes.
"""

from __future__ import annotations

import re

__all__ = [
    "AnsiScrubber",
    "AwaitingInputDetector",
    "PROMPT_PATTERNS",
    "PROMPT_TAIL_CHARS",
    "strip_ansi",
]

PROMPT_TAIL_CHARS = 4096

#: Real prompt shapes seen in shells, installers and REPLs.
PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[[yY]/[nN]\]"),
    re.compile(r"\((?:yes/no|y/n)\)", re.IGNORECASE),
    re.compile(r"\bpassword\s*:", re.IGNORECASE),
    re.compile(r"\bpress any key(?:\s+to\s+continue)?\.{0,3}", re.IGNORECASE),
    re.compile(r"\bcontinue\?", re.IGNORECASE),
    re.compile(r">>>\s"),
    re.compile(r"\bselect an option\b", re.IGNORECASE),
    re.compile(r"\[[yY]/[nN]/[aA]\]"),
)

_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESCAPE_RE = re.compile(r"\x1b[@-Z\\\-_]")
_C0_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")

_MAX_PENDING_ESCAPE = 256


def strip_ansi(text: str) -> str:
    """Remove ECMA-48 CSI/OSC escapes and C0 controls that are not whitespace."""
    if not text:
        return text
    return _C0_RE.sub("", _ESCAPE_RE.sub("", _OSC_RE.sub("", _CSI_RE.sub("", text))))


def _incomplete_escape_start(text: str) -> int | None:
    """Index where a trailing unfinished escape sequence begins, or ``None``."""
    index = text.rfind("\x1b")
    if index < 0:
        return None
    tail = text[index:]
    if len(tail) == 1:
        return index
    introducer = tail[1]
    if introducer == "[":
        return None if re.search(r"[@-~]", tail[2:]) else index
    if introducer == "]":
        return None if ("\x07" in tail[2:] or "\x1b\\" in tail[2:]) else index
    # Two-character escapes complete as soon as the second byte arrives.
    return None


class AnsiScrubber:
    """Incremental ANSI stripper that holds a split escape sequence back."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, text: str) -> str:
        buffer = self._pending + text
        self._pending = ""
        if "\x1b" in buffer:
            cut = _incomplete_escape_start(buffer)
            if cut is not None:
                self._pending = buffer[cut:]
                buffer = buffer[:cut]
                if len(self._pending) > _MAX_PENDING_ESCAPE:
                    # A malformed sequence that never completes: stop holding it.
                    buffer += self._pending
                    self._pending = ""
        return strip_ansi(buffer)

    def flush(self) -> str:
        tail, self._pending = self._pending, ""
        return strip_ansi(tail)


class AwaitingInputDetector:
    """Rolling tail window plus prompt matching for one process record."""

    def __init__(self, window_chars: int = PROMPT_TAIL_CHARS) -> None:
        self.window_chars = max(256, int(window_chars))
        self._scrubber = AnsiScrubber()
        self._tail = ""

    @property
    def tail(self) -> str:
        return self._tail

    def feed(self, data: str | bytes) -> str | None:
        """Feed new output; return the prompt text when the tail ends on one."""
        text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        cleaned = self._scrubber.feed(text)
        if cleaned:
            self._tail = (self._tail + cleaned)[-self.window_chars:]
        return self.match_tail()

    def scan_tail(self, text: str) -> str | None:
        """Replace the window with ``text`` (checkpoint restore / detached probe)."""
        self._tail = strip_ansi(text)[-self.window_chars:]
        return self.match_tail()

    def match_tail(self) -> str | None:
        """The last prompt-shaped span at the END of the window, else ``None``.

        A prompt followed by more output is a prompt the program already moved
        past; only trailing whitespace may remain after the match.
        """
        best: tuple[int, int, str] | None = None
        for pattern in PROMPT_PATTERNS:
            for match in pattern.finditer(self._tail):
                if best is None or match.end() > best[1]:
                    best = (match.start(), match.end(), match.group(0))
        if best is None or self._tail[best[1]:].strip():
            return None
        snippet = self._tail[max(0, best[0] - 24):best[1]].strip()
        return snippet or best[2]
