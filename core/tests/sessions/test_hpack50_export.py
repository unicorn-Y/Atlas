"""HPACK-50 HTML/Markdown 导出：XSS 转义、密钥脱敏、自包含与原子写入。"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.sessions.portability_io._common import SessionNotFoundError
from atlas.sessions.portability_io.export_html import export_session_html
from atlas.sessions.portability_io.export_md import export_session_markdown

pytestmark = pytest.mark.unit

_SECRET = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
_XSS = '<script>alert("xss")</script>'
_IMG_XSS = '<img src=x onerror="alert(1)">'


def _build_session(home: Path, *, title: str = "导出测试") -> str:
    home.mkdir(exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.create_session("export-session", "cli", cwd=str(home.parent))
        db.set_session_title("export-session", title)
        db.append_message(
            "export-session",
            "user",
            content=f"请看 {_XSS} 以及密钥 {_SECRET}",
        )
        db.append_message(
            "export-session",
            "assistant",
            content="读取文件后继续。",
            tool_calls=[
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": "a.py", "token": "' + _SECRET + '"}',
                    },
                }
            ],
        )
        db.append_message(
            "export-session",
            "tool",
            content=f"{_IMG_XSS}\nError: 失败 {_SECRET}",
            tool_call_id="call-1",
            tool_name="read_file",
        )
        db.append_message(
            "export-session",
            "user",
            content="结尾 ``` 反引号\n```\ninside fence",
        )
    return "export-session"


def test_html_export_is_self_contained_escaped_and_redacted(tmp_path):
    home = tmp_path / "engine"
    session_id = _build_session(home)
    path = tmp_path / "out" / "session.html"
    result = export_session_html(session_id, path, home=home)
    assert result.path == path
    assert result["path"] == path
    assert result.as_dict()["message_count"] == 4
    assert result.bytes_written == path.stat().st_size > 0
    assert result.message_count == 4
    assert result.redacted_fields > 0
    document = path.read_text(encoding="utf-8")
    assert "<script" not in document
    assert "src=\"http" not in document
    assert "<link" not in document
    assert "&lt;script&gt;alert" in document
    assert "&lt;img src=x" in document
    assert "<img src=x" not in document
    assert _SECRET not in document
    assert "共 4 条消息" in document
    assert "工具结果" in document
    assert "Error" in document
    # 原子写入不留下临时文件
    assert list(path.parent.glob(".tmp*")) == []
    export_session_html(session_id, path, home=home)
    assert path.exists()
    # 契约顺序 (session_id, home, output_path) 同样可用
    contract = export_session_html(session_id, home, tmp_path / "contract.html")
    assert contract.path.exists()
    assert contract.message_count == 4


def test_markdown_export_escapes_and_redacts(tmp_path):
    home = tmp_path / "engine"
    session_id = _build_session(home, title=f"<script>标题</script> {_SECRET}")
    path = tmp_path / "session.md"
    result = export_session_markdown(session_id, path, home=home)
    assert result.format == "md"
    assert result.bytes_written == path.stat().st_size > 0
    document = path.read_text(encoding="utf-8")
    assert _SECRET not in document
    # 标题/头部被转义；正文只以围栏代码块出现，原始标签仅保留在围栏内部
    assert "&lt;script&gt;标题" in document
    assert _XSS not in document.split("## 1.")[0]
    assert document.count(_XSS) == 1
    assert "format: \"atlas.session.markdown.v1\"" in document
    assert "````text" in document  # 正文自身含 ``` 时围栏自动加长
    assert "<script>标题" not in document


def test_export_rejects_unknown_session_and_bad_arguments(tmp_path):
    home = tmp_path / "engine"
    _build_session(home)
    with pytest.raises(SessionNotFoundError, match="会话不存在"):
        export_session_html("missing", tmp_path / "x.html", home=home)
    with pytest.raises(SessionNotFoundError, match="会话不存在"):
        export_session_markdown("missing", tmp_path / "x.md", home=home)
    with pytest.raises(ValueError, match="session_id 不能为空"):
        export_session_html("", tmp_path / "x.html", home=home)
    with pytest.raises(FileNotFoundError, match="会话数据库不存在"):
        export_session_html("anything", tmp_path / "x.html", home=tmp_path / "nope")
    with pytest.raises(ValueError, match="必须提供 home 或 db_path"):
        export_session_html("anything", tmp_path / "x.html")
