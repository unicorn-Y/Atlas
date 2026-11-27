from __future__ import annotations

import io

import pytest

from atlas.tui.app import AtlasTuiApp, _QueuedPrompt
from atlas.tui.completion import CompletionEngine, apply_completion
from atlas.tui.editor import LineEditor, apply_key
from atlas.tui.keys import KeyAction, decode_keys
from atlas.tui.render import StreamWriter

pytestmark = pytest.mark.unit


def test_at_file_completion_preserves_reference_prefix_and_quoted_spaces(tmp_path) -> None:
    (tmp_path / "notes one.md").write_text("notes", encoding="utf-8")
    engine = CompletionEngine(workspace=tmp_path)
    result = engine.complete('@"notes o')
    assert result.items
    assert result.items[0].text == '@"notes one.md"'
    editor = LineEditor('@"notes o')
    apply_completion(editor, result)
    assert editor.text == '@"notes one.md"'


def test_multiline_shortcuts_and_clipboard_key_actions() -> None:
    events = decode_keys(b"\x1b\r\x16\x0f\x1bn\x1bp")
    assert [event.action for event in events] == [
        KeyAction.NEWLINE,
        KeyAction.PASTE_CLIPBOARD,
        KeyAction.TOGGLE_TOOL_OUTPUTS,
        KeyAction.NEXT_TOOL_OUTPUT,
        KeyAction.PREVIOUS_TOOL_OUTPUT,
    ]
    editor = LineEditor("first")
    assert apply_key(editor, events[0]) is None
    assert editor.text == "first\n"


def test_clipboard_image_becomes_submitted_attachment(tmp_path) -> None:
    app = AtlasTuiApp(
        object(),
        conversation_id="test",
        workspace=tmp_path,
        session_db_path=tmp_path / "sessions.db",
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        color=False,
        clipboard_image_reader=lambda: b"png-data",
    )
    app._handle_event(decode_keys(b"\x16")[0])
    app.editor.set_text("describe this")
    app._submit()
    queued = app._queue.get_nowait()
    assert isinstance(queued, _QueuedPrompt)
    assert queued.text == "describe this"
    assert queued.image_attachments == ("data:image/png;base64,cG5nLWRhdGE=",)


def test_status_card_is_compact_and_readable() -> None:
    writer = StreamWriter(io.StringIO(), color=False)
    writer.line(writer.card("待发队列", "2 条"))
    assert writer.stream.getvalue() == "[待发队列 · 2 条]\n"
