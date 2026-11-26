"""Markdown 导出：YAML 风格头 + 逐消息围栏代码块。

正文始终放进动态长度的围栏里（内容含 ``` 时自动加长围栏），标题与元数据经过
HTML 转义，避免在 Markdown 渲染器里被当成原始 HTML 执行。所有文本先过
``redact_for_egress``。
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text
from atlas.sessions.portability_io._common import (
    flatten_text,
    iso_timestamp,
    load_session_export,
    resolve_export_call,
    tool_call_parts,
)
from atlas.sessions.portability_io._redaction import scrub_payload, scrub_text
from atlas.sessions.portability_io.export_html import ExportResult

__all__ = ["export_session_markdown", "render_session_markdown"]

_MAX_TOOL_CHARS = 4000
_FORMAT = "atlas.session.markdown.v1"


def _inline(value: Any) -> str:
    """行内文本：压成单行并转义 ``<``/``>``/``&``，防止标题被当作 HTML。"""
    text = " ".join(flatten_text(value).split())
    return html.escape(text, quote=False)


def _yaml_value(value: Any) -> str:
    """JSON 字符串化的 YAML 值；尖括号转义成 JSON 的 ``\\u003c`` 形式。"""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def _fence(text: str, language: str = "text") -> str:
    """生成长度安全的三反引号围栏（内容里的反引号串比围栏短）。"""
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 20)].rstrip() + "\n…（内容已截断）"


def _render_tool_call(tool_call: Any, redactions: list[int], max_chars: int) -> str:
    name, arguments = tool_call_parts(tool_call)
    if not name and not arguments:
        return ""
    cleaned, count = scrub_payload(arguments)
    redactions.append(count)
    payload = json.dumps(cleaned, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    return (
        f"#### 工具调用 · {_inline(name or '工具')}\n\n"
        f"{_fence(_truncate(payload, max_chars), 'json')}\n"
    )


def _render_message(
    message: dict[str, Any], index: int, redactions: list[int], max_chars: int
) -> str:
    role = str(message.get("role") or "unknown")
    role_label = {"user": "用户", "assistant": "助手", "tool": "工具", "system": "系统"}.get(
        role, role
    )
    timestamp = iso_timestamp(message.get("timestamp"))
    heading = f"## {index}. {role_label}" + (f" · {timestamp}" if timestamp else "")
    blocks: list[str] = [heading, ""]
    content = flatten_text(message.get("content"))
    if role != "tool" and content.strip():
        cleaned, count = scrub_text(content)
        redactions.append(count)
        blocks.append(_fence(cleaned))
        blocks.append("")
    for tool_call in message.get("tool_calls") or []:
        rendered = _render_tool_call(tool_call, redactions, max_chars)
        if rendered:
            blocks.append(rendered)
    if role == "tool":
        cleaned, count = scrub_text(content)
        redactions.append(count)
        marker = "> ⚠️ 该工具结果标记为错误。" if message.get("is_error") else "> 工具结果"
        blocks.extend([marker, "", _fence(_truncate(cleaned, max_chars)), ""])
    return "\n".join(blocks).rstrip() + "\n"


def render_session_markdown(
    session: dict[str, Any], *, max_tool_chars: int = _MAX_TOOL_CHARS
) -> tuple[str, int]:
    """把会话投影渲染成 Markdown；返回 ``(文本, 脱敏字段数)``。"""
    redactions: list[int] = []

    def cleaned(value: Any) -> str:
        text, count = scrub_text(str(value or ""))
        redactions.append(count)
        return text

    title = cleaned(session.get("title") or "未命名会话")
    header = [
        "---",
        f"format: {_yaml_value(_FORMAT)}",
        f"session_id: {_yaml_value(cleaned(session.get('id') or ''))}",
        f"title: {_yaml_value(title)}",
        f"source: {_yaml_value(cleaned(session.get('source') or ''))}",
        f"model: {_yaml_value(cleaned(session.get('model') or ''))}",
        f"workspace: {_yaml_value(cleaned(session.get('cwd') or ''))}",
        f"started_at: {_yaml_value(iso_timestamp(session.get('started_at')))}",
        f"ended_at: {_yaml_value(iso_timestamp(session.get('ended_at')))}",
        f"exported_at: {_yaml_value(datetime.now(tz=UTC).isoformat().replace('+00:00', 'Z'))}",
        f"message_count: {len(session.get('messages') or [])}",
        "redacted: true",
        "---",
        "",
        f"# {_inline(title)}",
        "",
        f"> 会话 ID：`{cleaned(session.get('id') or '')}` · "
        f"来源：{_inline(session.get('source') or '')} · "
        f"消息数：{len(session.get('messages') or [])}（内容已脱敏）",
        "",
    ]
    body = [
        _render_message(message, index, redactions, max_tool_chars)
        for index, message in enumerate(session.get("messages") or [], start=1)
        if isinstance(message, dict)
    ]
    document = "\n".join(header) + "\n" + "\n".join(body)
    return document, sum(redactions)


def export_session_markdown(
    session_id: str,
    *args: Any,
    home: str | Path | None = None,
    db_path: str | Path | None = None,
    output_path: str | Path | None = None,
    max_tool_chars: int = _MAX_TOOL_CHARS,
) -> ExportResult:
    """导出一个会话为 Markdown 文件（原子写入）。

    兼容 ``(session_id, home, output_path)`` 与
    ``(session_id, output_path, home=...)``；未知会话抛 ``SessionNotFoundError``。
    """
    if not str(session_id or "").strip():
        raise ValueError("session_id 不能为空")
    home, db_path, target = resolve_export_call(
        args, home=home, db_path=db_path, output_path=output_path
    )
    session = load_session_export(session_id, home=home, db_path=db_path)
    document, redactions = render_session_markdown(
        session, max_tool_chars=max(200, int(max_tool_chars))
    )
    atomic_write_text(target, document, mode=0o600, create_parents=True)
    return ExportResult(
        path=target,
        bytes_written=len(document.encode("utf-8")),
        message_count=len(session.get("messages") or []),
        redacted_fields=redactions,
        format="md",
    )
