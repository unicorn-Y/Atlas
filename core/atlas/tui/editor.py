"""Pure Python line editor model used by the native Atlas TUI.

The editor keeps a ``str`` plus a code-point cursor and never requires a
terminal: every operation is a plain method so the whole editing surface can be
unit-tested by feeding decoded keys.  Cursor arithmetic is surrogate-pair aware
(a UTF-16 style pair stored as two adjacent code points is treated as one
movement/deletion unit), and undo groups consecutive typing so one undo removes
a whole typed run instead of a single character.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from atlas.tui.keys import KeyAction, KeyEvent

__all__ = ["LineEditor", "apply_key"]

_WORD_EXTRA = "_"
_HIGH_SURROGATE_MIN = "\ud800"
_HIGH_SURROGATE_MAX = "\udbff"
_LOW_SURROGATE_MIN = "\udc00"
_LOW_SURROGATE_MAX = "\udfff"


@dataclass(frozen=True, slots=True)
class _Snapshot:
    text: str
    cursor: int
    anchor: int | None


def _is_high_surrogate(char: str) -> bool:
    return _HIGH_SURROGATE_MIN <= char <= _HIGH_SURROGATE_MAX


def _is_low_surrogate(char: str) -> bool:
    return _LOW_SURROGATE_MIN <= char <= _LOW_SURROGATE_MAX


def _is_word_char(char: str) -> bool:
    if char == _WORD_EXTRA:
        return True
    if char.isspace():
        return False
    if char.isalnum():
        return True
    return unicodedata.category(char)[0] in {"L", "N", "M"}


def _prev_index(text: str, index: int) -> int:
    """Step one character left, skipping both halves of a surrogate pair."""
    if index <= 0:
        return 0
    candidate = index - 1
    if (
        _is_low_surrogate(text[candidate])
        and candidate > 0
        and _is_high_surrogate(text[candidate - 1])
    ):
        return candidate - 1
    return candidate


def _next_index(text: str, index: int) -> int:
    """Step one character right, skipping both halves of a surrogate pair."""
    if index >= len(text):
        return len(text)
    candidate = index + 1
    if (
        _is_high_surrogate(text[index])
        and candidate < len(text)
        and _is_low_surrogate(text[candidate])
    ):
        return candidate + 1
    return candidate


def _clamp_cursor(text: str, cursor: int) -> int:
    cursor = max(0, min(cursor, len(text)))
    if 0 < cursor < len(text) and _is_high_surrogate(text[cursor - 1]) and _is_low_surrogate(
        text[cursor]
    ):
        return cursor - 1
    return cursor


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _collapse_lines(text: str) -> str:
    lines = [line.strip() for line in _normalize_newlines(text).split("\n")]
    return " ".join(line for line in lines if line)


class LineEditor:
    """An editable single-buffer line with selection, kill ring and undo."""

    def __init__(
        self,
        text: str = "",
        *,
        cursor: int | None = None,
        max_undo: int = 200,
        kill_ring_size: int = 16,
    ) -> None:
        self._text = text
        self._cursor = _clamp_cursor(text, len(text) if cursor is None else cursor)
        self._anchor: int | None = None
        self._undo: list[_Snapshot] = []
        self._redo: list[_Snapshot] = []
        self._max_undo = max(1, max_undo)
        self._kill_ring: list[str] = []
        self._kill_ring_size = max(1, kill_ring_size)
        self._last_edit: str | None = None
        self._last_cursor: int = self._cursor

    # -- read-only surface -------------------------------------------------

    @property
    def text(self) -> str:
        """Current buffer contents."""
        return self._text

    @property
    def cursor(self) -> int:
        """Cursor position as a code-point index."""
        return self._cursor

    @property
    def anchor(self) -> int | None:
        """Selection anchor, or ``None`` when there is no selection."""
        return self._anchor

    @property
    def selection(self) -> tuple[int, int] | None:
        """Sorted selection range, or ``None`` when empty."""
        if self._anchor is None or self._anchor == self._cursor:
            return None
        start, end = sorted((self._anchor, self._cursor))
        return start, end

    @property
    def has_selection(self) -> bool:
        """Whether a non-empty selection exists."""
        return self.selection is not None

    @property
    def selected_text(self) -> str:
        """The selected substring (empty without a selection)."""
        span = self.selection
        if span is None:
            return ""
        return self._text[span[0] : span[1]]

    @property
    def kill_ring(self) -> tuple[str, ...]:
        """Recently killed text, oldest first."""
        return tuple(self._kill_ring)

    @property
    def can_undo(self) -> bool:
        """Whether :meth:`undo` has anything to restore."""
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        """Whether :meth:`redo` has anything to restore."""
        return bool(self._redo)

    # -- whole-buffer operations ------------------------------------------

    def set_text(self, text: str, *, cursor: int | None = None) -> None:
        """Replace the buffer and clear editing history."""
        self._text = text
        self._cursor = _clamp_cursor(text, len(text) if cursor is None else cursor)
        self._anchor = None
        self._undo.clear()
        self._redo.clear()
        self._last_edit = None
        self._last_cursor = self._cursor

    def clear(self) -> None:
        """Empty the buffer."""
        self.set_text("")

    def reset_history(self) -> None:
        """Drop undo/redo stacks without touching the buffer."""
        self._undo.clear()
        self._redo.clear()
        self._last_edit = None
        self._last_cursor = self._cursor

    # -- editing -----------------------------------------------------------

    def insert(self, text: str, *, coalesce: bool = True) -> None:
        """Insert ``text`` at the cursor, replacing a selection if present."""
        if not text:
            return
        if self.has_selection:
            self._replace_selection(text, kind="insert")
            return
        group = "insert" if coalesce and "\n" not in text and "\t" not in text else "insert-run"
        self._push_undo(group)
        position = self._cursor
        self._text = self._text[:position] + text + self._text[position:]
        self._cursor = _clamp_cursor(self._text, position + len(text))
        self._anchor = None
        self._redo.clear()
        self._last_edit = group
        self._last_cursor = self._cursor

    def insert_paste(self, text: str, *, collapse_newlines: bool = True) -> None:
        """Insert pasted text, normalizing CRLF and optionally folding newlines.

        A collapsed paste becomes a single logical line; a non-collapsed paste
        keeps its newlines so the caller's multiline submit policy can decide
        what the model receives.
        """
        normalized = _normalize_newlines(text).replace("\x00", "")
        if collapse_newlines:
            normalized = _collapse_lines(normalized)
        if not normalized:
            return
        if self.has_selection:
            self._replace_selection(normalized, kind="paste")
            return
        self._push_undo("paste")
        position = self._cursor
        self._text = self._text[:position] + normalized + self._text[position:]
        self._cursor = _clamp_cursor(self._text, position + len(normalized))
        self._anchor = None
        self._redo.clear()
        self._last_edit = "paste"
        self._last_cursor = self._cursor

    def backspace(self) -> bool:
        """Delete the character (or selection) before the cursor."""
        if self._delete_selection("backspace"):
            return True
        start = _prev_index(self._text, self._cursor)
        if start == self._cursor:
            return False
        self._push_undo("backspace")
        self._text = self._text[:start] + self._text[self._cursor :]
        self._cursor = start
        self._anchor = None
        self._redo.clear()
        self._last_edit = "backspace"
        self._last_cursor = self._cursor
        return True

    def delete(self) -> bool:
        """Delete the character (or selection) under the cursor."""
        if self._delete_selection("delete"):
            return True
        end = _next_index(self._text, self._cursor)
        if end == self._cursor:
            return False
        self._push_undo("delete")
        self._text = self._text[: self._cursor] + self._text[end:]
        self._anchor = None
        self._redo.clear()
        self._last_edit = "delete"
        self._last_cursor = self._cursor
        return True

    def delete_word_backward(self) -> bool:
        """Delete the word before the cursor (Ctrl-W / Alt-Backspace)."""
        if self._delete_selection("delete-word"):
            return True
        start = self._word_left(self._cursor)
        if start == self._cursor:
            return False
        self._push_undo("delete-word")
        self._text = self._text[:start] + self._text[self._cursor :]
        self._cursor = start
        self._anchor = None
        self._redo.clear()
        self._last_edit = "delete-word"
        self._last_cursor = self._cursor
        return True

    def delete_word_forward(self) -> bool:
        """Delete the word after the cursor (Alt-D / Ctrl-Delete)."""
        if self._delete_selection("delete-word"):
            return True
        end = self._word_right(self._cursor)
        if end == self._cursor:
            return False
        self._push_undo("delete-word")
        self._text = self._text[: self._cursor] + self._text[end:]
        self._anchor = None
        self._redo.clear()
        self._last_edit = "delete-word"
        self._last_cursor = self._cursor
        return True

    # -- motion -------------------------------------------------------------

    def move_left(self, *, extend: bool = False) -> None:
        """Move the cursor one character left."""
        self._move_to(_prev_index(self._text, self._cursor), extend=extend)

    def move_right(self, *, extend: bool = False) -> None:
        """Move the cursor one character right."""
        self._move_to(_next_index(self._text, self._cursor), extend=extend)

    def move_home(self, *, extend: bool = False) -> None:
        """Move to the start of the buffer."""
        self._move_to(0, extend=extend)

    def move_end(self, *, extend: bool = False) -> None:
        """Move to the end of the buffer."""
        self._move_to(len(self._text), extend=extend)

    def move_word_left(self, *, extend: bool = False) -> None:
        """Move to the beginning of the previous word."""
        self._move_to(self._word_left(self._cursor), extend=extend)

    def move_word_right(self, *, extend: bool = False) -> None:
        """Move to the end of the next word."""
        self._move_to(self._word_right(self._cursor), extend=extend)

    def select_all(self) -> None:
        """Select the whole buffer."""
        self._anchor = 0
        self._cursor = len(self._text)
        self._last_edit = None

    def clear_selection(self) -> None:
        """Drop the selection while keeping the cursor."""
        self._anchor = None

    # -- kill / yank / clipboard -------------------------------------------

    def kill_to_end(self) -> str:
        """Kill from the cursor to the end of the logical line (Ctrl-K)."""
        _, line_end = self._line_bounds()
        return self._kill_range(self._cursor, line_end)

    def kill_to_start(self) -> str:
        """Kill from the start of the logical line to the cursor (Ctrl-U)."""
        line_start, _ = self._line_bounds()
        return self._kill_range(line_start, self._cursor)

    def yank(self) -> str:
        """Insert the most recent kill-ring entry (Ctrl-Y)."""
        if not self._kill_ring:
            return ""
        text = self._kill_ring[-1]
        self.insert_paste(text, collapse_newlines=False)
        return text

    def copy(self) -> str:
        """Return the selected text (empty without a selection)."""
        return self.selected_text

    def cut(self) -> str:
        """Remove and return the selection, or kill to line end without one."""
        span = self.selection
        if span is None:
            return self.kill_to_end()
        text = self._text[span[0] : span[1]]
        if not text:
            return ""
        self._push_undo("cut")
        self._text = self._text[: span[0]] + self._text[span[1] :]
        self._cursor = span[0]
        self._anchor = None
        self._redo.clear()
        self._push_kill_ring(text)
        self._last_edit = "cut"
        self._last_cursor = self._cursor
        return text

    # -- undo / redo --------------------------------------------------------

    def undo(self) -> bool:
        """Restore the previous edit snapshot."""
        if not self._undo:
            return False
        self._redo.append(self._snapshot())
        previous = self._undo.pop()
        self._restore(previous)
        self._last_edit = None
        return True

    def redo(self) -> bool:
        """Re-apply the last undone edit."""
        if not self._redo:
            return False
        self._undo.append(self._snapshot())
        nxt = self._redo.pop()
        self._restore(nxt)
        self._last_edit = None
        return True

    # -- submission ---------------------------------------------------------

    def submission_text(self, *, collapse_newlines: bool = True) -> str:
        """Text to send to the model.

        With ``collapse_newlines`` a multiline buffer is folded into one line;
        otherwise interior newlines are preserved and only the outer whitespace
        is stripped.
        """
        if collapse_newlines:
            return _collapse_lines(self._text)
        return _normalize_newlines(self._text).strip()

    # -- internals ----------------------------------------------------------

    def _snapshot(self) -> _Snapshot:
        return _Snapshot(self._text, self._cursor, self._anchor)

    def _restore(self, snapshot: _Snapshot) -> None:
        self._text = snapshot.text
        self._cursor = _clamp_cursor(self._text, snapshot.cursor)
        self._anchor = snapshot.anchor
        self._last_cursor = self._cursor

    def _push_undo(self, group: str) -> None:
        if self._undo and group in {"insert", "backspace", "delete"}:
            same_group = self._last_edit == group and self._last_cursor == self._cursor
            if same_group:
                return
        self._undo.append(self._snapshot())
        if len(self._undo) > self._max_undo:
            del self._undo[0]

    def _push_kill_ring(self, text: str) -> None:
        if not text:
            return
        self._kill_ring.append(text)
        if len(self._kill_ring) > self._kill_ring_size:
            del self._kill_ring[0]

    def _delete_selection(self, group: str) -> bool:
        span = self.selection
        if span is None:
            return False
        self._push_undo(group)
        self._text = self._text[: span[0]] + self._text[span[1] :]
        self._cursor = span[0]
        self._anchor = None
        self._redo.clear()
        self._last_edit = group
        self._last_cursor = self._cursor
        return True

    def _replace_selection(self, replacement: str, *, kind: str) -> None:
        span = self.selection
        if span is None:
            self.insert(replacement, coalesce=False)
            return
        self._push_undo(kind)
        self._text = self._text[: span[0]] + replacement + self._text[span[1] :]
        self._cursor = _clamp_cursor(self._text, span[0] + len(replacement))
        self._anchor = None
        self._redo.clear()
        self._last_edit = kind
        self._last_cursor = self._cursor

    def _move_to(self, position: int, *, extend: bool) -> None:
        if extend:
            if self._anchor is None:
                self._anchor = self._cursor
        else:
            self._anchor = None
        self._cursor = _clamp_cursor(self._text, position)
        self._last_edit = None

    def _word_left(self, position: int) -> int:
        index = position
        while index > 0:
            previous = _prev_index(self._text, index)
            if not self._text[previous].isspace():
                break
            index = previous
        while index > 0:
            previous = _prev_index(self._text, index)
            if not _is_word_char(self._text[previous]):
                break
            index = previous
        return index

    def _word_right(self, position: int) -> int:
        index = position
        length = len(self._text)
        while index < length:
            char = self._text[index]
            if not char.isspace():
                break
            index = _next_index(self._text, index)
        while index < length:
            char = self._text[index]
            if not _is_word_char(char):
                break
            index = _next_index(self._text, index)
        return index

    def _line_bounds(self) -> tuple[int, int]:
        line_start = self._text.rfind("\n", 0, self._cursor) + 1
        line_end = self._text.find("\n", self._cursor)
        if line_end < 0:
            line_end = len(self._text)
        return line_start, line_end

    def _kill_range(self, start: int, end: int) -> str:
        if end <= start:
            return ""
        text = self._text[start:end]
        self._push_undo("kill")
        self._text = self._text[:start] + self._text[end:]
        self._cursor = _clamp_cursor(self._text, start)
        self._anchor = None
        self._redo.clear()
        self._push_kill_ring(text)
        self._last_edit = "kill"
        self._last_cursor = self._cursor
        return text


def apply_key(editor: LineEditor, event: KeyEvent) -> str | None:
    """Apply a decoded key to ``editor`` and return an app-level command.

    Returned commands (``"submit"``, ``"cancel"``, ``"eof"``, ``"complete"``,
    ``"history_prev"``, ``"history_next"``) are handled by the app loop; every
    editing key mutates the editor and returns ``None``.
    """
    action = event.action
    if action is KeyAction.TEXT:
        editor.insert(event.text)
        return None
    if action is KeyAction.PASTE:
        editor.insert_paste(event.text, collapse_newlines=True)
        return None
    if action is KeyAction.ENTER:
        return "submit"
    if action is KeyAction.NEWLINE:
        editor.insert("\n", coalesce=False)
        return None
    if action is KeyAction.TAB:
        return "complete"
    if action is KeyAction.SHIFT_TAB:
        return "complete_back"
    if action is KeyAction.BACKSPACE:
        editor.backspace()
        return None
    if action is KeyAction.DELETE:
        editor.delete()
        return None
    if action is KeyAction.LEFT:
        editor.move_left()
        return None
    if action is KeyAction.RIGHT:
        editor.move_right()
        return None
    if action is KeyAction.HOME:
        editor.move_home()
        return None
    if action is KeyAction.END:
        editor.move_end()
        return None
    if action is KeyAction.SHIFT_LEFT:
        editor.move_left(extend=True)
        return None
    if action is KeyAction.SHIFT_RIGHT:
        editor.move_right(extend=True)
        return None
    if action is KeyAction.SHIFT_HOME:
        editor.move_home(extend=True)
        return None
    if action is KeyAction.SHIFT_END:
        editor.move_end(extend=True)
        return None
    if action is KeyAction.SHIFT_UP:
        editor.move_home(extend=True)
        return None
    if action is KeyAction.SHIFT_DOWN:
        editor.move_end(extend=True)
        return None
    if action is KeyAction.WORD_LEFT:
        editor.move_word_left()
        return None
    if action is KeyAction.WORD_RIGHT:
        editor.move_word_right()
        return None
    if action is KeyAction.DELETE_WORD_BACK:
        editor.delete_word_backward()
        return None
    if action is KeyAction.DELETE_WORD_FORWARD:
        editor.delete_word_forward()
        return None
    if action is KeyAction.KILL_TO_END:
        editor.kill_to_end()
        return None
    if action is KeyAction.KILL_TO_START:
        editor.kill_to_start()
        return None
    if action is KeyAction.YANK:
        editor.yank()
        return None
    if action is KeyAction.UNDO:
        editor.undo()
        return None
    if action is KeyAction.REDO:
        editor.redo()
        return None
    if action is KeyAction.SELECT_ALL:
        editor.select_all()
        return None
    if action is KeyAction.PASTE_CLIPBOARD:
        return "paste_clipboard"
    if action is KeyAction.TOGGLE_TOOL_OUTPUTS:
        return "toggle_tool_outputs"
    if action is KeyAction.NEXT_TOOL_OUTPUT:
        return "next_tool_output"
    if action is KeyAction.PREVIOUS_TOOL_OUTPUT:
        return "previous_tool_output"
    if action is KeyAction.UP:
        return "history_prev"
    if action is KeyAction.DOWN:
        return "history_next"
    if action is KeyAction.CANCEL:
        return "cancel"
    if action is KeyAction.EOF:
        return "eof"
    if action is KeyAction.ESCAPE:
        return "escape"
    return None
