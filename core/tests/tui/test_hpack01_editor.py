"""Editor model and key-decoding tests for the native Atlas TUI."""

from __future__ import annotations

import pytest

from atlas.tui.editor import LineEditor, apply_key
from atlas.tui.keys import KeyAction, KeyDecoder, decode_keys

pytestmark = pytest.mark.unit


def feed(editor: LineEditor, data: str | bytes) -> list[KeyAction]:
    """Apply a literal key byte string and return the app-level actions."""
    actions: list[KeyAction | None] = []
    for event in decode_keys(data):
        actions.append(apply_key(editor, event))
    return [action for action in actions if action is not None]


def type_text(editor: LineEditor, text: str) -> None:
    for event in decode_keys(text):
        apply_key(editor, event)


def test_insert_motion_home_end_and_delete() -> None:
    editor = LineEditor()
    type_text(editor, "hello world")
    assert editor.text == "hello world"
    assert editor.cursor == 11

    actions = feed(editor, b"\x01")
    assert editor.cursor == 0
    assert actions == []

    feed(editor, b"\x05")
    assert editor.cursor == 11

    feed(editor, b"\x1b[H")
    assert editor.cursor == 0
    feed(editor, b"\x1b[F")
    assert editor.cursor == 11

    feed(editor, b"\x1b[D")
    assert editor.cursor == 10
    feed(editor, b"\x1b[3~")
    assert editor.text == "hello worl"
    assert editor.cursor == 10
    feed(editor, b"\x7f")
    assert editor.text == "hello wor"
    assert editor.cursor == 9


def test_word_left_right_and_delete_word() -> None:
    editor = LineEditor("alpha beta gamma")
    feed(editor, b"\x01")
    feed(editor, b"\x1b[1;5C")
    assert editor.cursor == 5
    feed(editor, b"\x1b[1;5C")
    assert editor.cursor == 10
    feed(editor, b"\x1b[1;5D")
    assert editor.cursor == 6
    feed(editor, b"\x17")
    assert editor.text == "beta gamma"
    assert editor.cursor == 0
    feed(editor, b"\x1bd")
    assert editor.text == " gamma"
    assert editor.cursor == 0
    feed(editor, b"\x1b[1;5C")
    assert editor.cursor == len(editor.text)


def test_kill_yank_undo_and_redo() -> None:
    editor = LineEditor("hello world")
    feed(editor, b"\x01")
    feed(editor, b"\x1b[1;5C")
    assert editor.cursor == 5

    feed(editor, b"\x0b")
    assert editor.text == "hello"
    assert editor.kill_ring == (" world",)

    feed(editor, b"\x19")
    assert editor.text == "hello world"

    feed(editor, b"\x1a")
    assert editor.text == "hello"

    feed(editor, b"\x12")
    assert editor.text == "hello world"

    feed(editor, b"\x15")
    assert editor.text == ""
    assert editor.kill_ring[-1] == "hello world"
    feed(editor, b"\x19")
    assert editor.text == "hello world"


def test_selection_with_shift_arrows_copy_and_cut() -> None:
    editor = LineEditor("hello world")
    feed(editor, b"\x01")
    for _ in range(5):
        feed(editor, b"\x1b[1;2C")
    assert editor.selection == (0, 5)
    assert editor.selected_text == "hello"
    assert editor.copy() == "hello"
    assert editor.text == "hello world"

    feed(editor, b"\x1b[1;2D")
    assert editor.selection == (0, 4)
    editor.select_all()
    assert editor.selection == (0, 11)
    cut = editor.cut()
    assert cut == "hello world"
    assert editor.text == ""
    assert editor.cursor == 0
    assert editor.kill_ring[-1] == "hello world"

    feed(editor, b"\x1a")
    assert editor.text == "hello world"


def test_selection_replaced_by_typing_and_paste() -> None:
    editor = LineEditor("alpha beta")
    editor.select_all()
    type_text(editor, "gamma")
    assert editor.text == "gamma"
    assert editor.selection is None

    editor.set_text("0123456789")
    editor.move_home()
    for _ in range(4):
        editor.move_right(extend=True)
    editor.insert_paste("ABCD", collapse_newlines=True)
    assert editor.text == "ABCD456789"


def test_shift_home_end_and_up_down_selection() -> None:
    editor = LineEditor("line one")
    feed(editor, b"\x1b[1;2H")
    assert editor.selection == (0, 8)
    feed(editor, b"\x1b[1;2F")
    assert editor.selection is None
    feed(editor, b"\x1b[1;2A")
    assert editor.selection == (0, 8)
    feed(editor, b"\x1b[1;2B")
    assert editor.selection is None


def test_bracketed_paste_collapses_newlines() -> None:
    editor = LineEditor()
    events = decode_keys(b"\x1b[200~first line\r\nsecond line\x1b[201~")
    assert len(events) == 1
    assert events[0].action is KeyAction.PASTE
    assert events[0].text == "first line\r\nsecond line"

    apply_key(editor, events[0])
    assert editor.text == "first line second line"
    assert editor.submission_text(collapse_newlines=True) == "first line second line"


def test_multiline_paste_and_submission_rules() -> None:
    editor = LineEditor()
    editor.insert_paste("第一行\n第二行\n\n第三行", collapse_newlines=False)
    assert editor.text == "第一行\n第二行\n\n第三行"
    assert editor.submission_text(collapse_newlines=True) == "第一行 第二行 第三行"
    assert editor.submission_text(collapse_newlines=False) == "第一行\n第二行\n\n第三行"

    compact = LineEditor()
    compact.insert_paste("a\nb", collapse_newlines=True)
    assert compact.text == "a b"


def test_paste_strips_nul_bytes() -> None:
    editor = LineEditor()
    editor.insert_paste("a\x00b", collapse_newlines=True)
    assert editor.text == "ab"


def test_utf8_multibyte_split_across_reads() -> None:
    decoder = KeyDecoder()
    payload = "中文".encode()
    assert decoder.feed(payload[:2]) == []
    events = decoder.feed(payload[2:])
    assert len(events) == 1
    assert events[0].action is KeyAction.TEXT
    assert events[0].text == "中文"


def test_incomplete_escape_is_buffered_then_flushed() -> None:
    decoder = KeyDecoder()
    assert decoder.feed("\x1b[") == []
    assert decoder.feed("D") == [decode_keys(b"\x1b[D")[0]]
    assert decoder.flush() == []

    trailing = KeyDecoder()
    assert trailing.feed("\x1b") == []
    assert [event.action for event in trailing.flush()] == [KeyAction.ESCAPE]


def test_surrogate_pair_cursor_never_splits_pair() -> None:
    pair = "\ud83d\ude00"
    editor = LineEditor(f"a{pair}b", cursor=2)
    assert editor.cursor == 1
    editor.delete()
    assert editor.text == "ab"
    assert editor.cursor == 1

    backspacing = LineEditor(f"a{pair}b", cursor=3)
    backspacing.backspace()
    assert backspacing.text == "ab"
    assert backspacing.cursor == 1


def test_undo_groups_typed_run_and_redo_restores_it() -> None:
    editor = LineEditor()
    type_text(editor, "abc")
    type_text(editor, "def")
    assert editor.text == "abcdef"
    assert editor.undo() is True
    assert editor.text == ""
    assert editor.redo() is True
    assert editor.text == "abcdef"
    assert editor.undo() is True
    assert editor.text == ""


def test_ctrl_d_and_cancel_are_app_actions() -> None:
    editor = LineEditor()
    actions = feed(editor, b"\x03")
    assert actions == ["cancel"]
    actions = feed(editor, b"\x04")
    assert actions == ["eof"]
    actions = feed(editor, b"\r")
    assert actions == ["submit"]
    actions = feed(editor, b"\t")
    assert actions == ["complete"]


def test_csi_u_modified_keys_and_alt_keys() -> None:
    decoder = KeyDecoder()
    events = decoder.feed("\x1b[122;6u")
    assert events[0].action is KeyAction.REDO

    editor = LineEditor("one two")
    feed(editor, b"\x01")
    feed(editor, b"\x1bf")
    assert editor.cursor == 3
    feed(editor, b"\x1bb")
    assert editor.cursor == 0


def test_ss3_application_mode_arrows() -> None:
    editor = LineEditor("abc")
    feed(editor, b"\x1bOD")
    assert editor.cursor == 2
    feed(editor, b"\x1bOH")
    assert editor.cursor == 0
    feed(editor, b"\x1bOF")
    assert editor.cursor == 3


def test_delete_word_forward_binding() -> None:
    editor = LineEditor("alpha beta")
    feed(editor, b"\x01")
    feed(editor, b"\x1b[3;5~")
    assert editor.text.startswith(" beta")
    assert editor.cursor == 0


def test_kill_ring_is_bounded() -> None:
    editor = LineEditor("abcdef", kill_ring_size=2)
    for _ in range(4):
        editor.move_home()
        editor.kill_to_end()
        editor.set_text("abcdef")
    assert len(editor.kill_ring) == 2
