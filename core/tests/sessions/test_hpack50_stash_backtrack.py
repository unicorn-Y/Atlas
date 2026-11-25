"""HPACK-50 Prompt Stash、真实回退与交接会话。"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.state.atlas_state_rewind import RewindCoverageError
from atlas.sessions.backtrack import (
    backtrack_to_turn,
    build_handoff,
    list_user_turns,
)
from atlas.sessions.prompt_stash import (
    PromptStash,
    StashCorruptError,
    StashLimitError,
)

pytestmark = pytest.mark.unit


def _two_turn_session(home: Path, session_id: str = "bt") -> str:
    home.mkdir(exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.create_session(session_id, "cli", cwd=str(home.parent))
        db.append_message(session_id, "user", content="第一个提示")
        db.append_message(session_id, "assistant", content="第一个回答")
        db.append_message(session_id, "user", content="第二个提示")
        db.append_message(session_id, "assistant", content="第二个回答")
    return session_id


def test_prompt_stash_persists_dedupes_searches_and_limits(tmp_path):
    root = tmp_path / "stash"
    first = PromptStash(root)
    entry = first.add("记住这个提示", tags=["计划"], session_id="s1")
    assert entry.id and entry.content_sha256
    again = first.add("记住这个提示")
    assert again.id == entry.id
    assert len(first) == 1

    reopened = PromptStash(root)
    assert reopened.get(entry.id) == entry
    assert [item.text for item in reopened.list()] == ["记住这个提示"]
    assert reopened.search("计划")[0].id == entry.id
    assert reopened.search("不存在的词") == []
    assert reopened.delete(entry.id) is True
    assert reopened.delete(entry.id) is False

    limited = PromptStash(tmp_path / "small", max_entries=2)
    limited.add("一号")
    limited.add("二号")
    limited.add("三号")
    assert [item.text for item in limited.list()] == ["三号", "二号"]
    with pytest.raises(StashLimitError, match="单条提示词"):
        PromptStash(tmp_path / "tiny", max_entry_chars=4).add("12345")


def test_prompt_stash_corrupt_file_is_explicit_and_recoverable(tmp_path):
    root = tmp_path / "corrupt"
    root.mkdir()
    (root / "prompt-stash.json").write_text("{ 不是 JSON", encoding="utf-8")
    with pytest.raises(StashCorruptError, match="损坏"):
        PromptStash(root).list()
    assert (root / "prompt-stash.json").exists()  # 默认不覆盖坏文件

    recovered = PromptStash(root, recover_corrupt=True)
    assert recovered.list() == []
    assert recovered.recovered_from is not None
    assert recovered.recovered_from.exists()
    assert recovered.add("恢复后的条目").text == "恢复后的条目"


def test_backtrack_rewinds_a_real_session_and_stashes_the_prompt(tmp_path):
    home = tmp_path / "engine"
    session_id = _two_turn_session(home)
    turns = list_user_turns(session_id, home)
    assert [turn.text for turn in turns] == ["第一个提示", "第二个提示"]
    assert [turn.ordinal for turn in turns] == [0, 1]

    stash_root = tmp_path / "stash"
    result = backtrack_to_turn(session_id, 1, home=home, stash_root=stash_root)
    assert result.ordinal == 1
    assert result.prompt == "第二个提示"
    assert result.pre_rewind_message_count == 4
    assert result.stashed_id is not None
    stashed = PromptStash(stash_root).get(result.stashed_id)
    assert stashed is not None and stashed.text == "第二个提示"

    with SessionDB(db_path=home / "state.db") as db:
        assert [message["content"] for message in db.get_messages(session_id)] == [
            "第一个提示",
            "第一个回答",
        ]
        assert len(db.get_messages(session_id, include_inactive=True)) == 4


def test_backtrack_propagates_coverage_errors_without_mutation(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    with SessionDB(db_path=home / "state.db") as db:
        db.create_session("coverage", "cli")
        db.append_message("coverage", "user", content="一")
        db.append_message("coverage", "tool", content="孤立结果", tool_call_id="ghost")
        db.append_message("coverage", "assistant", content="回复")
        db.append_message("coverage", "user", content="二")
        db.append_message("coverage", "assistant", content="回复二")

    with pytest.raises(RewindCoverageError, match="coverage is incomplete"):
        backtrack_to_turn("coverage", 1, home=home, stash=False)
    with SessionDB(db_path=home / "state.db") as db:
        assert len(db.get_messages("coverage")) == 5


def test_build_handoff_creates_preamble_copied_turns_and_pending_prompt(tmp_path):
    home = tmp_path / "engine"
    _two_turn_session(home, "ho")
    handoff = build_handoff(
        "ho",
        "接下来请继续修复",
        home=home,
        through_user_turns=2,
        summary="阶段摘要：导出已修复。",
    )
    assert handoff.copied_user_turns == 2
    with SessionDB(db_path=home / "state.db") as db:
        messages = db.get_messages(handoff.session_id)
        assert messages[0]["role"] == "assistant"
        assert "阶段摘要：导出已修复。" in messages[0]["content"]
        assert messages[-1]["role"] == "user"
        assert messages[-1]["content"] == "接下来请继续修复"
        assert [message["content"] for message in messages[1:-1]] == [
            "第一个提示",
            "第一个回答",
            "第二个提示",
            "第二个回答",
        ]
        assert db.get_session(handoff.session_id)["title"].startswith("交接")

    minimal = build_handoff("ho", "只带摘要", home=home, through_user_turns=0)
    with SessionDB(db_path=home / "state.db") as db:
        roles = [message["role"] for message in db.get_messages(minimal.session_id)]
        assert roles == ["assistant", "user"]
        assert db.get_messages(minimal.session_id)[-1]["content"] == "只带摘要"

    with pytest.raises(ValueError, match="待发送的提示词不能为空"):
        build_handoff("ho", "   ", home=home)
