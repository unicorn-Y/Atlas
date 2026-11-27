"""S14-14C: independent TUI transcripts and external session primitives."""

from __future__ import annotations

import os
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from atlas.api import session_extras_router
from atlas.api.app_services import AppServices
from atlas.tui.completion import CompletionEngine, apply_completion
from atlas.tui.editor import LineEditor
from atlas.tui.event_stream import EventStreamRenderer, TranscriptViews
from atlas.tui.render import StreamWriter


@pytest.mark.unit
def test_transcript_views_keep_main_and_subagent_text_when_switching() -> None:
    views = TranscriptViews()
    views.append("main-1")
    views.append("child-1", view_id="child", label="worker")
    assert views.select_view("child")
    assert views.active_text == "child-1"
    assert views.select_view("main")
    views.append("main-2")
    assert views.active_text == "main-1main-2"
    assert views.buffers["child"] == "child-1"
    assert views.labels["child"] == "worker"
    assert not views.select_view("missing")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_event_renderer_captures_subagent_stream_and_terminal_status() -> None:
    output = StringIO()
    renderer = EventStreamRenderer(StreamWriter(output, color=False))
    await renderer.handle({"type": "chunk", "content": "main text", "session_id": "root-session"})
    await renderer.handle({
        "type": "chunk", "content": "child text", "subagent_id": "a-1",
        "subagent_name": "worker",
    })
    await renderer.handle({"type": "subagent.failed", "subagent_id": "a-1"})
    assert renderer.transcripts.buffers["main"] == "main text"
    assert renderer.transcripts.buffers["a-1"] == "child text"
    assert renderer.transcripts.statuses["a-1"] == "failed"
    assert "子代理 worker 失败" in output.getvalue()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_create_and_rename_external_session_use_memory_service() -> None:
    memory = SimpleNamespace(
        create_conversation=AsyncMock(return_value="s-1"),
        update_conversation=AsyncMock(return_value=True),
        get_conversation=AsyncMock(side_effect=[
            {"id": "s-1", "title": "created", "workspace": "C:/repo"},
            {"id": "s-1", "title": "renamed", "workspace": "C:/repo"},
        ]),
        update_conversation_title=AsyncMock(return_value=True),
    )
    services = AppServices(memory=memory)
    created = await session_extras_router.create_control_session(
        services, {"title": "created", "workspace": "C:/repo"},
    )
    renamed = await session_extras_router.rename_control_session(
        services, "s-1", {"title": "renamed"},
    )
    assert created["session"]["id"] == "s-1"
    assert created["session"]["workspace"] == "C:/repo"
    assert renamed["session"]["title"] == "renamed"
    memory.update_conversation_title.assert_awaited_once_with("s-1", "renamed")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_session_control_returns_structured_summary_and_validates_actions() -> None:
    memory = SimpleNamespace(
        get_conversation=AsyncMock(return_value={"id": "s-2", "title": "task", "pinned": 1}),
        list_conversations=AsyncMock(return_value=[{"id": "s-2", "title": "task"}]),
    )
    services = AppServices(memory=memory)
    result = await session_extras_router.session_control(
        services, {"action": "read", "session_id": "s-2"},
    )
    assert result == {
        "ok": True, "action": "read",
        "session": {
            "id": "s-2", "title": "task", "created_at": "", "updated_at": "",
            "workspace": "", "archived": False, "pinned": True,
            "parent_session_id": None,
        },
    }
    listed = await session_extras_router.session_control(services, {"action": "list"})
    assert listed["sessions"][0]["id"] == "s-2"
    with pytest.raises(HTTPException) as error:
        await session_extras_router.session_control(services, {"action": "bogus"})
    assert error.value.status_code == 422


@pytest.mark.unit
@pytest.mark.asyncio
async def test_project_listing_requires_and_uses_project_service() -> None:
    project = SimpleNamespace(to_dict=lambda: {"project_id": "p-1", "name": "Atlas"})
    services = AppServices(projects=SimpleNamespace(list_projects=AsyncMock(return_value=[project])))
    result = await session_extras_router.list_control_projects(services)
    assert result == {"projects": [{"project_id": "p-1", "name": "Atlas"}]}
    with pytest.raises(HTTPException) as error:
        await session_extras_router.list_control_projects(AppServices())
    assert error.value.status_code == 503


@pytest.mark.unit
def test_at_file_completion_preserves_reference_marker(tmp_path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").touch()
    engine = CompletionEngine(workspace=tmp_path)
    editor = LineEditor("@src/ap")
    result = engine.complete(editor.text, editor.cursor)
    assert [item.text for item in result.items] == [f"@src{os.sep}app.py"]
    assert apply_completion(editor, result)
    assert editor.text == f"@src{os.sep}app.py"


@pytest.mark.unit
def test_at_file_completion_handles_quoted_paths_with_spaces(tmp_path) -> None:
    (tmp_path / "reference docs").mkdir()
    (tmp_path / "reference docs" / "my notes.md").touch()
    engine = CompletionEngine(workspace=tmp_path)
    editor = LineEditor("@'reference docs/my no")
    result = engine.complete(editor.text, editor.cursor)
    expected = f"@'reference docs{os.sep}my notes.md'"
    assert [item.text for item in result.items] == [expected]
    assert apply_completion(editor, result)
    assert editor.text == expected
