"""HPACK-50 Session Recap：确定性证据、固定中文章节与注入摘要的失败回退。"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.sessions.portability_io._common import SessionNotFoundError
from atlas.sessions.portability_io.recap import (
    build_recap,
    build_recap_deterministic,
    collect_evidence,
)

pytestmark = pytest.mark.unit


def _build_recap_session(home: Path) -> str:
    home.mkdir(exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.create_session("recap-session", "cli", cwd=str(home.parent))
        db.set_session_title("recap-session", "导出修复")
        db.append_message("recap-session", "user", content="修复导出缺陷并运行测试")
        db.append_message(
            "recap-session",
            "assistant",
            content="先读文件。",
            tool_calls=[
                {
                    "id": "call-read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": "core/a.py"}',
                    },
                },
                {
                    "id": "call-write",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": '{"path": "core/b.py"}',
                    },
                },
                {
                    "id": "call-run",
                    "type": "function",
                    "function": {
                        "name": "run_tests",
                        "arguments": '{"target": "tests"}',
                    },
                },
            ],
        )
        db.append_message(
            "recap-session",
            "tool",
            content="Error: 文件不存在",
            tool_call_id="call-read",
            tool_name="read_file",
        )
        db.append_message(
            "recap-session",
            "tool",
            content="写入成功",
            tool_call_id="call-write",
            tool_name="write_file",
        )
        db.append_message("recap-session", "assistant", content="仍需处理一个错误。")
    return "recap-session"


def test_deterministic_recap_has_fixed_sections_and_evidence(tmp_path):
    home = tmp_path / "engine"
    session_id = _build_recap_session(home)
    evidence = collect_evidence(session_id, home=home)
    assert evidence.message_count == 5
    assert evidence.user_messages == 1
    assert evidence.assistant_messages == 2
    assert evidence.tool_messages == 2
    assert dict(evidence.tool_counts) == {
        "read_file": 1,
        "write_file": 1,
        "run_tests": 1,
    }
    assert evidence.files_touched == ("core/a.py", "core/b.py")
    assert evidence.open_tool_calls == ("run_tests",)
    assert len(evidence.open_errors) == 1

    recap = build_recap_deterministic(session_id, home=home)
    for heading in ("## 概览", "## 关键进展", "## 工具与文件", "## 未完成或风险", "## 下一步建议"):
        assert heading in recap
    assert "共 5 条" in recap
    assert "read_file×1" in recap
    assert "core/a.py" in recap
    assert "文件不存在" in recap
    assert "未配对的工具调用：run_tests" in recap
    assert recap == build_recap_deterministic(session_id, home=home)
    assert recap == build_recap_deterministic(session_id, home)


async def test_injected_async_summary_success_and_fallbacks(tmp_path):
    home = tmp_path / "engine"
    session_id = _build_recap_session(home)
    deterministic = build_recap_deterministic(session_id, home=home)
    seen: list[str] = []

    async def complete(prompt: str) -> str:
        seen.append(prompt)
        return "已完成读取与写入，仍需重跑测试。"

    with_summary = await build_recap(session_id, home=home, complete=complete)
    assert seen and "不要推测" in seen[0]
    assert "### AI 摘要" in with_summary
    assert "仍需重跑测试" in with_summary

    async def boom(prompt: str) -> str:
        raise RuntimeError("摘要服务不可用")

    failed = await build_recap(session_id, home=home, complete=boom)
    assert failed == deterministic
    assert "### AI 摘要" not in failed

    async def empty(prompt: str) -> str:
        return "   "

    assert await build_recap(session_id, home=home, complete=empty) == deterministic
    assert await build_recap(session_id, home=home) == deterministic


def test_recap_rejects_unknown_session(tmp_path):
    home = tmp_path / "engine"
    _build_recap_session(home)
    with pytest.raises(SessionNotFoundError, match="会话不存在"):
        build_recap_deterministic("missing-session", home=home)
