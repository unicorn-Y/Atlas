"""HPACK-50 外部 Claude/Codex JSONL 导入：解析、坏行容错与幂等。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.sessions.portability_io.foreign import (
    import_session_into_atlas,
    normalize_source,
    parse_session_file,
)

pytestmark = pytest.mark.unit


def _write_lines(path: Path, records: list[dict], *, broken: str | None = None) -> Path:
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    if broken is not None:
        lines.append(broken)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _claude_records(cwd: Path) -> list[dict]:
    return [
        {"type": "summary", "summary": "排查构建失败"},
        {
            "type": "user",
            "sessionId": "claude-session-1",
            "cwd": str(cwd),
            "uuid": "u-1",
            "parentUuid": None,
            "timestamp": "2026-01-02T03:04:05Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "帮我看看构建"}]},
        },
        {
            "type": "assistant",
            "sessionId": "claude-session-1",
            "cwd": str(cwd),
            "uuid": "u-2",
            "parentUuid": "u-1",
            "timestamp": "2026-01-02T03:04:06Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "先读取构建脚本。"},
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "read_file",
                        "input": {"path": "build.sh"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "sessionId": "claude-session-1",
            "cwd": str(cwd),
            "uuid": "u-3",
            "parentUuid": "u-2",
            "timestamp": "2026-01-02T03:04:07Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tool-1", "content": "#!/bin/sh\nmake"}
                ],
            },
        },
        {
            "type": "user",
            "isSidechain": True,
            "sessionId": "claude-session-1",
            "message": {"role": "user", "content": "sidechain 不应导入"},
        },
        {
            "type": "user",
            "isMeta": True,
            "sessionId": "claude-session-1",
            "message": {"role": "user", "content": "meta 不应导入"},
        },
        {
            "type": "user",
            "sessionId": "claude-session-1",
            "uuid": "u-4",
            "timestamp": "2026-01-02T03:04:08Z",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "<system-reminder>忽略我</system-reminder>"}],
            },
        },
    ]


def _codex_records(cwd: Path) -> list[dict]:
    return [
        {
            "timestamp": "2026-02-01T01:00:00Z",
            "type": "session_meta",
            "payload": {"id": "codex-session-9", "cwd": str(cwd), "cli_version": "0.9.0"},
        },
        {
            "timestamp": "2026-02-01T01:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "运行测试"}],
            },
        },
        {
            "timestamp": "2026-02-01T01:00:02Z",
            "type": "turn_context",
            "payload": {"cwd": str(cwd), "model": "gpt-5-codex"},
        },
        {
            "timestamp": "2026-02-01T01:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "执行测试命令。"}],
            },
        },
        {
            "timestamp": "2026-02-01T01:00:04Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command": ["pytest", "-q"]}',
                "call_id": "call-9",
            },
        },
        {
            "timestamp": "2026-02-01T01:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-9",
                "output": "3 passed",
            },
        },
        {
            "timestamp": "2026-02-01T01:00:06Z",
            "type": "event_msg",
            "payload": {"type": "agent_message", "message": "执行测试命令。"},
        },
    ]


def test_claude_parse_and_import_are_real_and_idempotent(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    source = _write_lines(tmp_path / "claude.jsonl", _claude_records(tmp_path), broken="{坏行")
    parsed = parse_session_file(source, "claude")
    assert parsed.source == "claude"
    assert parsed.source_session_id == "claude-session-1"
    assert parsed.cwd == str(tmp_path)
    assert parsed.skipped_lines == 1
    assert [message.role for message in parsed.messages] == ["user", "assistant", "tool"]
    assert parsed.messages[1].tool_calls[0].name == "read_file"
    assert parsed.messages[1].tool_calls[0].arguments == {"path": "build.sh"}
    assert parsed.messages[2].tool_call_id == "tool-1"

    SessionDB(db_path=home / "state.db").close()
    session_id = import_session_into_atlas(source, "claude", home=home)
    reimported = import_session_into_atlas(source, "claude", home=home)
    assert reimported == session_id
    assert import_session_into_atlas(source, "claude", home) == session_id

    with SessionDB(db_path=home / "state.db") as db:
        session = db.get_session(session_id)
        assert session is not None
        assert session["title"].startswith("Claude Code")
        assert session["cwd"] == str(tmp_path)
        messages = db.get_messages(session_id)
        assert [message["role"] for message in messages] == ["user", "assistant", "tool"]
        assert messages[1]["tool_calls"][0]["function"]["name"] == "read_file"
        assert messages[2]["tool_call_id"] == "tool-1"
        session_rows = db._read_one("SELECT COUNT(*) AS n FROM sessions")
        assert session_rows["n"] == 1
        assert db._read_one("SELECT COUNT(*) AS n FROM messages")["n"] == 3

    # 空的 home 也能导入：数据库与父目录按需创建
    fresh_home = tmp_path / "fresh-engine"
    fresh_id = import_session_into_atlas(source, "claude", fresh_home)
    with SessionDB(db_path=fresh_home / "state.db") as db:
        assert db.get_session(fresh_id) is not None
        assert len(db.get_messages(fresh_id)) == 3


def test_codex_parse_import_and_event_fallback(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    source = _write_lines(tmp_path / "rollout.jsonl", _codex_records(tmp_path), broken="not-json")
    parsed = parse_session_file(source, "codex")
    assert parsed.source == "codex"
    assert parsed.source_session_id == "codex-session-9"
    assert parsed.model == "gpt-5-codex"
    assert parsed.skipped_lines == 1
    assert [message.role for message in parsed.messages] == [
        "user",
        "assistant",
        "assistant",
        "tool",
    ]
    assert parsed.messages[2].tool_calls[0].call_id == "call-9"
    assert parsed.messages[2].tool_calls[0].arguments == {"command": ["pytest", "-q"]}
    assert parsed.messages[3].tool_call_id == "call-9"

    SessionDB(db_path=home / "state.db").close()
    session_id = import_session_into_atlas(source, "codex-cli", home=home)
    assert import_session_into_atlas(source, "codex", home=home) == session_id
    with SessionDB(db_path=home / "state.db") as db:
        messages = db.get_messages(session_id)
        assert messages[0]["content"] == "运行测试"
        assert messages[2]["tool_calls"][0]["id"] == "call-9"
        assert messages[3]["content"] == "3 passed"

    fallback_source = _write_lines(
        tmp_path / "events.jsonl",
        [
            {
                "timestamp": "2026-02-02T00:00:00Z",
                "type": "session_meta",
                "payload": {"id": "codex-events", "cwd": str(tmp_path)},
            },
            {
                "timestamp": "2026-02-02T00:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "只有事件日志"},
            },
            {
                "timestamp": "2026-02-02T00:00:02Z",
                "type": "event_msg",
                "payload": {"type": "agent_message", "message": "事件回复"},
            },
        ],
    )
    fallback = parse_session_file(fallback_source, "codex")
    assert [message.role for message in fallback.messages] == ["user", "assistant"]


def test_unknown_source_missing_file_and_empty_conversation(tmp_path):
    with pytest.raises(ValueError, match="不支持的外部会话来源"):
        normalize_source("cursor")
    with pytest.raises(ValueError, match="不支持的外部会话来源"):
        import_session_into_atlas(tmp_path / "x.jsonl", "cursor", home=tmp_path)
    with pytest.raises(ValueError, match="不存在"):
        parse_session_file(tmp_path / "missing.jsonl", "claude")

    home = tmp_path / "engine"
    home.mkdir()
    SessionDB(db_path=home / "state.db").close()
    only_broken = tmp_path / "broken.jsonl"
    only_broken.write_text("{oops\n[1,2]\n", encoding="utf-8")
    parsed = parse_session_file(only_broken, "claude")
    assert parsed.messages == ()
    assert parsed.skipped_lines == 2
    with pytest.raises(ValueError, match="未从"):
        import_session_into_atlas(only_broken, "claude", home=home)
