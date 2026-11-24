import pytest

from tests.test_c1_review_e2e import run_script
from tests.fakes.fake_llm_provider import Text, ToolCall


@pytest.mark.asyncio
async def test_native_write_emits_restorable_checkpoint_and_failed_read_is_error(tmp_path, monkeypatch):
    target = tmp_path / "fixture.txt"
    target.write_text("before", encoding="utf-8")
    events, _, _ = await run_script(tmp_path, monkeypatch, [
        ToolCall("read_file", {"path": str(target)}),
        # The kernel's native edit family is write/edit/apply_patch; the old
        # write_file alias is not a kernel tool (it has no handler branch).
        ToolCall("write", {"path": str(target), "content": "after"}),
        ToolCall("read_file", {"path": str(tmp_path / "absent.txt")}),
        Text("finished"),
    ])
    # The kernel owns its per-run queue and yields these events from
    # run_turn; reading the outer context queue would miss them.
    checkpoints = [item for item in events if item.get("type") == "checkpoint_created"]
    assert checkpoints
    assert target.read_text(encoding="utf-8") == "after"
    from atlas.agent.checkpoints import ShadowGitCheckpointStore
    store = ShadowGitCheckpointStore()
    store.restore_checkpoint(checkpoints[0]["checkpoint"]["id"])
    assert target.read_text(encoding="utf-8") == "before"
    failed = [item for item in events if item["type"] == "tool_result" and item["name"] == "read_file" and item.get("is_error")]
    assert failed and failed[0]["is_error"], [(item.get("type"), item.get("name"), item.get("is_error")) for item in events]
