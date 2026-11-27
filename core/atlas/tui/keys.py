"""Terminal key decoding for the native Atlas TUI.

The decoder turns raw terminal input (``str`` or UTF-8 ``bytes``) into a stream
of :class:`KeyEvent` values.  It is a small state machine: escape sequences that
arrive split across reads are buffered until they are complete, so callers can
feed whatever ``read(1)`` or ``read(64)`` returned without tracking state
themselves.  Decoding is pure and side-effect free, which keeps it easy to test
by feeding literal byte strings.

Supported encodings: CSI arrow / Home / End / Delete / Page sequences, SS3
application-mode sequences, xterm modifier parameters (Shift/Ctrl/Alt arrows),
bracketed paste, ``CSI u`` modified keys, and the classic Ctrl letter keys.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    "KeyAction",
    "KeyDecoder",
    "KeyEvent",
    "decode_keys",
]


class KeyAction(StrEnum):
    """Semantic action produced by the decoder."""

    TEXT = "text"
    PASTE = "paste"
    ENTER = "enter"
    NEWLINE = "newline"
    TAB = "tab"
    SHIFT_TAB = "shift_tab"
    BACKSPACE = "backspace"
    DELETE = "delete"
    LEFT = "left"
    RIGHT = "right"
    UP = "up"
    DOWN = "down"
    HOME = "home"
    END = "end"
    SHIFT_LEFT = "shift_left"
    SHIFT_RIGHT = "shift_right"
    SHIFT_UP = "shift_up"
    SHIFT_DOWN = "shift_down"
    SHIFT_HOME = "shift_home"
    SHIFT_END = "shift_end"
    WORD_LEFT = "word_left"
    WORD_RIGHT = "word_right"
    DELETE_WORD_BACK = "delete_word_back"
    DELETE_WORD_FORWARD = "delete_word_forward"
    KILL_TO_END = "kill_to_end"
    KILL_TO_START = "kill_to_start"
    YANK = "yank"
    UNDO = "undo"
    REDO = "redo"
    SELECT_ALL = "select_all"
    PASTE_CLIPBOARD = "paste_clipboard"
    TOGGLE_TOOL_OUTPUTS = "toggle_tool_outputs"
    NEXT_TOOL_OUTPUT = "next_tool_output"
    PREVIOUS_TOOL_OUTPUT = "previous_tool_output"
    CANCEL = "cancel"
    EOF = "eof"
    ESCAPE = "escape"


@dataclass(frozen=True, slots=True)
class KeyEvent:
    """One decoded key press.

    ``text`` is only meaningful for :attr:`KeyAction.TEXT` and
    :attr:`KeyAction.PASTE`; for pasted content the original line endings are
    preserved so the editor can apply its own newline policy.
    """

    action: KeyAction
    text: str = ""

    @property
    def is_text(self) -> bool:
        """Whether this event carries printable content."""
        return self.action in (KeyAction.TEXT, KeyAction.PASTE)


# Control characters are not valid TEXT payloads.
_CONTROL_KEYS: dict[str, KeyAction] = {
    "\x01": KeyAction.HOME,
    "\x02": KeyAction.LEFT,
    "\x03": KeyAction.CANCEL,
    "\x04": KeyAction.EOF,
    "\x05": KeyAction.END,
    "\x06": KeyAction.RIGHT,
    "\x07": KeyAction.YANK,
    "\x08": KeyAction.BACKSPACE,
    "\x09": KeyAction.TAB,
    "\x0a": KeyAction.ENTER,
    "\x0b": KeyAction.KILL_TO_END,
    "\x0c": KeyAction.KILL_TO_END,
    "\x0d": KeyAction.ENTER,
    "\x0e": KeyAction.DOWN,
    "\x10": KeyAction.UP,
    "\x12": KeyAction.REDO,
    "\x15": KeyAction.KILL_TO_START,
    "\x16": KeyAction.PASTE_CLIPBOARD,
    "\x17": KeyAction.DELETE_WORD_BACK,
    "\x0f": KeyAction.TOGGLE_TOOL_OUTPUTS,
    "\x19": KeyAction.YANK,
    "\x1a": KeyAction.UNDO,
    "\x1f": KeyAction.UNDO,
    "\x7f": KeyAction.BACKSPACE,
}

# Escape + letter bindings, matching readline word motion where possible.
_ALT_KEYS: dict[str, KeyAction] = {
    "b": KeyAction.WORD_LEFT,
    "B": KeyAction.WORD_LEFT,
    "f": KeyAction.WORD_RIGHT,
    "F": KeyAction.WORD_RIGHT,
    "d": KeyAction.DELETE_WORD_FORWARD,
    "D": KeyAction.DELETE_WORD_FORWARD,
    "\x7f": KeyAction.DELETE_WORD_BACK,
    "\x08": KeyAction.DELETE_WORD_BACK,
    "\r": KeyAction.NEWLINE,
    "\n": KeyAction.NEWLINE,
    "o": KeyAction.TOGGLE_TOOL_OUTPUTS,
    "p": KeyAction.PREVIOUS_TOOL_OUTPUT,
    "n": KeyAction.NEXT_TOOL_OUTPUT,
}

_TILDE_KEYS: dict[str, KeyAction] = {
    "1": KeyAction.HOME,
    "2": KeyAction.TEXT,  # Insert: no dedicated action, ignored by the editor.
    "3": KeyAction.DELETE,
    "4": KeyAction.END,
    "5": KeyAction.UP,
    "6": KeyAction.DOWN,
    "7": KeyAction.HOME,
    "8": KeyAction.END,
}

_FINAL_LETTER_KEYS: dict[str, KeyAction] = {
    "A": KeyAction.UP,
    "B": KeyAction.DOWN,
    "C": KeyAction.RIGHT,
    "D": KeyAction.LEFT,
    "H": KeyAction.HOME,
    "F": KeyAction.END,
}

_SS3_KEYS: dict[str, KeyAction] = {
    "A": KeyAction.UP,
    "B": KeyAction.DOWN,
    "C": KeyAction.RIGHT,
    "D": KeyAction.LEFT,
    "H": KeyAction.HOME,
    "F": KeyAction.END,
}

_PASTE_START = "\x1b[200~"
_PASTE_END = "\x1b[201~"
_CSI_FINALS = frozenset(chr(code) for code in range(0x40, 0x7F))


def _is_control(char: str) -> bool:
    return char in _CONTROL_KEYS or char == "\x1b"


def _modifier_flags(value: str | None) -> tuple[bool, bool, bool]:
    """Return ``(shift, alt, ctrl)`` for an xterm modifier parameter."""
    try:
        modifier = int(value) if value else 1
    except ValueError:
        modifier = 1
    if modifier < 1:
        modifier = 1
    bits = modifier - 1
    return bool(bits & 1), bool(bits & 2), bool(bits & 4)


def _with_modifiers(action: KeyAction, shift: bool, alt: bool, ctrl: bool) -> KeyAction:
    """Fold xterm modifiers into shift/word variants for arrow-like keys."""
    motion = {
        KeyAction.LEFT: (KeyAction.SHIFT_LEFT, KeyAction.WORD_LEFT),
        KeyAction.RIGHT: (KeyAction.SHIFT_RIGHT, KeyAction.WORD_RIGHT),
        KeyAction.UP: (KeyAction.SHIFT_UP, KeyAction.UP),
        KeyAction.DOWN: (KeyAction.SHIFT_DOWN, KeyAction.DOWN),
        KeyAction.HOME: (KeyAction.SHIFT_HOME, KeyAction.HOME),
        KeyAction.END: (KeyAction.SHIFT_END, KeyAction.END),
    }
    shift_action, word_action = motion.get(action, (action, action))
    if alt or ctrl:
        return word_action
    if shift:
        return shift_action
    return action


class KeyDecoder:
    """Incremental decoder for terminal input.

    Feed arbitrary chunks with :meth:`feed`; call :meth:`flush` once the stream
    ends so a trailing lone ``ESC`` is not lost.
    """

    def __init__(self, *, paste_limit: int = 2_000_000) -> None:
        self._buffer = ""
        self._paste_limit = max(1, paste_limit)
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")

    def feed(self, data: str | bytes) -> list[KeyEvent]:
        """Decode ``data`` and return every event that is now complete."""
        if isinstance(data, bytes):
            self._buffer += self._utf8.decode(data)
        else:
            self._buffer += data
        return self._drain(force=False)

    def flush(self) -> list[KeyEvent]:
        """Flush the stream end: emit a pending escape and any partial text."""
        events = self._drain(force=True)
        pending = self._buffer
        self._buffer = ""
        while pending:
            if pending.startswith("\x1b"):
                events.append(KeyEvent(KeyAction.ESCAPE))
                pending = pending[1:]
                continue
            events.append(KeyEvent(KeyAction.TEXT, pending))
            pending = ""
        return events

    # -- internals ---------------------------------------------------------

    def _drain(self, *, force: bool) -> list[KeyEvent]:
        events: list[KeyEvent] = []
        while self._buffer:
            if self._buffer.startswith("\x1b"):
                parsed = self._parse_escape(force=force)
                if parsed is None:
                    break
                new_events, consumed = parsed
                events.extend(new_events)
                self._buffer = self._buffer[consumed:]
                continue
            char = self._buffer[0]
            mapped = _CONTROL_KEYS.get(char)
            if mapped is not None:
                events.append(KeyEvent(mapped))
                self._buffer = self._buffer[1:]
                continue
            run = self._take_printable()
            if run:
                events.append(KeyEvent(KeyAction.TEXT, run))
                continue
            # Unmapped control byte: drop it so it cannot leak into the editor.
            self._buffer = self._buffer[1:]
        return events

    def _take_printable(self) -> str:
        index = 0
        while index < len(self._buffer):
            char = self._buffer[index]
            if char < " " or char == "\x7f" or _is_control(char):
                break
            index += 1
        run = self._buffer[:index]
        self._buffer = self._buffer[index:]
        return run

    def _parse_escape(self, *, force: bool) -> tuple[list[KeyEvent], int] | None:
        if len(self._buffer) == 1:
            if force:
                return [KeyEvent(KeyAction.ESCAPE)], 1
            return None
        second = self._buffer[1]
        if second == "[":
            return self._parse_csi(force=force)
        if second == "O":
            if len(self._buffer) < 3:
                if force:
                    return [KeyEvent(KeyAction.ESCAPE)], 1
                return None
            action = _SS3_KEYS.get(self._buffer[2])
            if action is None:
                return [KeyEvent(KeyAction.ESCAPE)], 1
            return [KeyEvent(action)], 3
        if second == "\x1b":
            return [KeyEvent(KeyAction.ESCAPE)], 1
        action = _ALT_KEYS.get(second)
        if action is not None:
            return [KeyEvent(action)], 2
        # Unknown Alt chord: deliver the Escape and let the character follow as
        # ordinary text instead of swallowing a typed letter.
        return [KeyEvent(KeyAction.ESCAPE)], 1

    def _parse_csi(self, *, force: bool) -> tuple[list[KeyEvent], int] | None:
        buffer = self._buffer
        final_index = -1
        for index in range(2, len(buffer)):
            if buffer[index] in _CSI_FINALS:
                final_index = index
                break
        if final_index < 0:
            if force:
                return [KeyEvent(KeyAction.ESCAPE)], 1
            if len(buffer) > self._paste_limit:
                return [KeyEvent(KeyAction.TEXT, buffer)], len(buffer)
            return None
        final = buffer[final_index]
        params = buffer[2:final_index]
        consumed = final_index + 1
        if final == "~" and params.split(";", 1)[0] == "200":
            return self._parse_paste(consumed)
        if final == "u":
            return [self._decode_csi_u(params)], consumed
        if final == "Z":
            return [KeyEvent(KeyAction.SHIFT_TAB)], consumed
        if final == "~":
            return self._decode_tilde(params), consumed
        action = _FINAL_LETTER_KEYS.get(final)
        if action is None:
            return [], consumed
        parts = params.split(";")
        modifier = parts[1] if len(parts) > 1 else None
        shift, alt, ctrl = _modifier_flags(modifier)
        return [KeyEvent(_with_modifiers(action, shift, alt, ctrl))], consumed

    def _parse_paste(self, consumed: int) -> tuple[list[KeyEvent], int] | None:
        rest = self._buffer[consumed:]
        end = rest.find(_PASTE_END)
        if end < 0:
            if len(rest) > self._paste_limit:
                text = rest[: self._paste_limit]
                return [KeyEvent(KeyAction.PASTE, text)], len(self._buffer)
            return None
        text = rest[:end]
        return [KeyEvent(KeyAction.PASTE, text)], consumed + end + len(_PASTE_END)

    def _decode_tilde(self, params: str) -> list[KeyEvent]:
        parts = params.split(";")
        code = parts[0] if parts else ""
        action = _TILDE_KEYS.get(code)
        if action is None or action is KeyAction.TEXT:
            return []
        shift, alt, ctrl = _modifier_flags(parts[1] if len(parts) > 1 else None)
        if action is KeyAction.DELETE:
            if ctrl or alt:
                return [KeyEvent(KeyAction.DELETE_WORD_FORWARD)]
            return [KeyEvent(KeyAction.DELETE)]
        return [KeyEvent(_with_modifiers(action, shift, alt, ctrl))]

    def _decode_csi_u(self, params: str) -> KeyEvent:
        parts = params.split(";")
        try:
            code = int(parts[0]) if parts[0] else 0
        except ValueError:
            code = 0
        shift, alt, ctrl = _modifier_flags(parts[1] if len(parts) > 1 else None)
        if code in (8, 127):
            if ctrl or alt:
                return KeyEvent(KeyAction.DELETE_WORD_BACK)
            return KeyEvent(KeyAction.BACKSPACE)
        if code == 13:
            return KeyEvent(KeyAction.NEWLINE if shift else KeyAction.ENTER)
        if code == 9:
            return KeyEvent(KeyAction.SHIFT_TAB if shift else KeyAction.TAB)
        if code == 27:
            return KeyEvent(KeyAction.ESCAPE)
        if code == 122 and ctrl:
            return KeyEvent(KeyAction.REDO if shift else KeyAction.UNDO)
        if code == 97 and ctrl:
            return KeyEvent(KeyAction.SELECT_ALL)
        if code == 99 and ctrl:
            return KeyEvent(KeyAction.CANCEL)
        if code == 100 and ctrl:
            return KeyEvent(KeyAction.EOF)
        if code == 118 and ctrl:
            return KeyEvent(KeyAction.PASTE_CLIPBOARD)
        if code >= 32:
            return KeyEvent(KeyAction.TEXT, chr(code))
        return KeyEvent(KeyAction.ESCAPE)


def decode_keys(data: str | bytes) -> list[KeyEvent]:
    """Decode one self-contained chunk, flushing a trailing escape."""
    decoder = KeyDecoder()
    events = decoder.feed(data)
    events.extend(decoder.flush())
    return events
