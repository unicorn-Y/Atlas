import pytest

from tests.test_c1_review_e2e import run_script
from tests.fakes.fake_llm_provider import Text, ToolCall


@pytest.mark.asyncio
async def test_real_inline_todos_update_atlas_store_and_frontend_event(tmp_path, monkeypatch):
    events, requests, ctx = await run_script(tmp_path, monkeypatch, [
        # The legacy inline "tool_call" batch wrapper no longer exists; the
        # kernel dispatches the Atlas tool directly and the fake model calls it.
        ToolCall("todo_list", {"todos": [{"id": "task", "content": "fixture task", "status": "in_progress"}]}),
        Text("todo saved"),
    ])
    atlas_result = next(item for item in reversed(events) if item.get("type") == "atlas.result")
    assert atlas_result["result"]["final_response"] == "todo saved"
    snapshot = ctx.todo_store.snapshot()["todos"]
    assert snapshot, "Atlas todo store did not persist the inline update"
    assert snapshot[0]["text"] == "fixture task"
    # The model saw the durable Atlas revision in its tool message.
    tool_rows = [row for row in requests[1]["messages"] if row["role"] == "tool"]
    assert tool_rows and '"revision": 1' in str(tool_rows[-1].get("content"))
    # The frontend event is yielded by the kernel's own queue.
    assert any(item.get("type") == "run_todos" for item in events)


@pytest.mark.asyncio
async def test_eager_inline_todo_updates_atlas(tmp_path, monkeypatch):
    _, _, ctx = await run_script(tmp_path, monkeypatch, [
        ToolCall("todo_list", {"todos": [{"id": "eager", "content": "inline fixture", "status": "pending"}]}),
        Text("saved"),
    ], hermes_config="api_max_retries: 1\ntools:\n  tool_search:\n    defer: []")
    assert ctx.todo_store.snapshot()["todos"][0]["text"] == "inline fixture"
