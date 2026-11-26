"""自包含 HTML 导出：单文件、纯内联 CSS、无脚本与外部资源。

消息正文、工具参数与结果都先经过 ``redact_for_egress``，再经 ``html.escape``；
未知会话、空会话 id 与不存在的数据库都会在写入前被拒绝。
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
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

__all__ = ["ExportResult", "export_session_html"]

_MAX_TOOL_CHARS = 4000

_CSS = """
:root{--bg:#f7f8fa;--fg:#1b1f24;--muted:#5b6573;--card:#ffffff;--line:#dfe3e8;
--user:#2563eb;--assistant:#0f766e;--tool:#9a3412;--error:#b91c1c;--code:#f1f5f9;}
@media (prefers-color-scheme:dark){:root{--bg:#0f1419;--fg:#e6edf3;--muted:#9aa7b4;
--card:#161b22;--line:#30363d;--user:#60a5fa;--assistant:#2dd4bf;--tool:#fb923c;
--error:#f87171;--code:#1f2937;}}
*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--fg);
font-family:"Segoe UI",system-ui,-apple-system,"Microsoft YaHei",sans-serif;line-height:1.6}
main{max-width:1040px;margin:0 auto}header.page{margin-bottom:20px}
h1{font-size:22px;margin:0 0 8px}dl.meta{display:grid;grid-template-columns:max-content 1fr;
gap:2px 14px;margin:12px 0;color:var(--muted);font-size:13px}dl.meta dt{font-weight:600}
dl.meta dd{margin:0;word-break:break-all}.count{color:var(--muted);font-size:13px}
article.message{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:14px 16px;margin:14px 0}article.message>header{display:flex;gap:10px;align-items:center;
margin-bottom:8px}.role{font-weight:700;font-size:13px;letter-spacing:.02em}
article.user .role{color:var(--user)}article.assistant .role{color:var(--assistant)}
article.system .role{color:var(--muted)}time{color:var(--muted);font-size:12px}
pre.content{margin:0;white-space:pre-wrap;word-break:break-word;font-family:inherit;font-size:14px}
details.tool{margin:10px 0 0;border-top:1px dashed var(--line);padding-top:8px}
details.tool summary{cursor:pointer;color:var(--tool);font-weight:600;font-size:13px}
details.tool.error summary{color:var(--error)}pre.payload{background:var(--code);border-radius:8px;
padding:10px;overflow:auto;white-space:pre-wrap;word-break:break-word;font-size:12px}
footer.page{margin-top:28px;color:var(--muted);font-size:12px}
""".strip()

_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; style-src 'unsafe-inline'; img-src data:">
<title>{title}</title>
<style>
{css}
</style>
</head>
<body>
<main>
<header class="page">
<h1>{title}</h1>
<dl class="meta">
<dt>会话 ID</dt><dd><code>{session_id}</code></dd>
<dt>来源</dt><dd>{source}</dd>
<dt>模型</dt><dd>{model}</dd>
<dt>工作目录</dt><dd>{cwd}</dd>
<dt>开始时间</dt><dd>{started_at}</dd>
<dt>结束时间</dt><dd>{ended_at}</dd>
</dl>
<p class="count">共 {message_count} 条消息 · 导出时间 {exported_at} · 内容已脱敏</p>
</header>
{messages}
<footer class="page">本文件不包含脚本或外部资源，可离线打开。</footer>
</main>
</body>
</html>
"""


@dataclass(frozen=True, slots=True)
class ExportResult:
    """一次导出写入的落盘结果。"""

    path: Path
    bytes_written: int
    message_count: int
    redacted_fields: int
    format: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "bytes_written": self.bytes_written,
            "message_count": self.message_count,
            "redacted_fields": self.redacted_fields,
            "format": self.format,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 20)].rstrip() + "\n…（内容已截断）"


def _clean(value: Any) -> tuple[str, int]:
    return scrub_text(flatten_text(value))


def _render_tool_call(tool_call: Any, redactions: list[int], max_chars: int) -> str:
    name, arguments = tool_call_parts(tool_call)
    if not name and not arguments:
        return ""
    cleaned, count = scrub_payload(arguments)
    redactions.append(count)
    payload = json.dumps(cleaned, ensure_ascii=False, indent=2, sort_keys=True, default=str)
    label = html.escape(name or "工具")
    return (
        '<details class="tool"><summary>工具调用 · '
        f"{label}</summary><pre class=\"payload\">"
        f"{html.escape(_truncate(payload, max_chars))}</pre></details>"
    )


def _render_tool_result(
    message: dict[str, Any], redactions: list[int], max_chars: int
) -> str:
    raw = flatten_text(message.get("content"))
    cleaned, count = scrub_text(raw)
    redactions.append(count)
    name = html.escape(str(message.get("tool_name") or "工具结果"))
    classes = "tool error" if message.get("is_error") else "tool"
    return (
        f'<details class="{classes}"><summary>工具结果 · {name}</summary>'
        f'<pre class="payload">{html.escape(_truncate(cleaned, max_chars))}</pre></details>'
    )


def _render_message(
    message: dict[str, Any], index: int, redactions: list[int], max_chars: int
) -> str:
    role = str(message.get("role") or "unknown")
    role_label = {"user": "用户", "assistant": "助手", "tool": "工具", "system": "系统"}.get(
        role, role
    )
    timestamp = iso_timestamp(message.get("timestamp"))
    parts: list[str] = []
    content = flatten_text(message.get("content"))
    if content.strip() and role != "tool":
        cleaned, count = scrub_text(content)
        redactions.append(count)
        parts.append(f'<pre class="content">{html.escape(cleaned)}</pre>')
    for tool_call in message.get("tool_calls") or []:
        rendered = _render_tool_call(tool_call, redactions, max_chars)
        if rendered:
            parts.append(rendered)
    if role == "tool":
        parts.append(_render_tool_result(message, redactions, max_chars))
    if not parts:
        parts.append('<pre class="content">（空消息）</pre>')
    time_html = f"<time>{html.escape(timestamp)}</time>" if timestamp else ""
    return (
        f'<article class="message {html.escape(role, quote=True)}" '
        f'id="message-{index}"><header><span class="role">{html.escape(role_label)}</span>'
        f"{time_html}</header>{''.join(parts)}</article>"
    )


def render_session_html(
    session: dict[str, Any], *, max_tool_chars: int = _MAX_TOOL_CHARS
) -> tuple[str, int]:
    """把会话投影渲染成 HTML 文本；返回 ``(html, 脱敏字段数)``。"""
    redactions: list[int] = []

    def metadata(value: Any) -> str:
        cleaned, count = scrub_text(flatten_text(value))
        redactions.append(count)
        return html.escape(cleaned)

    title = metadata(session.get("title") or "未命名会话")
    session_id = metadata(session.get("id") or "")
    source = metadata(session.get("source") or "")
    model = metadata(session.get("model") or "")
    cwd = metadata(session.get("cwd") or "")
    started_at = metadata(iso_timestamp(session.get("started_at")))
    ended_at = metadata(iso_timestamp(session.get("ended_at")))
    exported_at = datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")
    messages = session.get("messages") or []
    body = "\n".join(
        _render_message(message, index, redactions, max_tool_chars)
        for index, message in enumerate(messages, start=1)
        if isinstance(message, dict)
    )
    document = _TEMPLATE.format(
        title=title,
        css=_CSS,
        session_id=session_id,
        source=source,
        model=model,
        cwd=cwd,
        started_at=started_at,
        ended_at=ended_at,
        exported_at=exported_at,
        message_count=len(messages),
        messages=body,
    )
    return document, sum(redactions)


def export_session_html(
    session_id: str,
    *args: Any,
    home: str | Path | None = None,
    db_path: str | Path | None = None,
    output_path: str | Path | None = None,
    max_tool_chars: int = _MAX_TOOL_CHARS,
) -> ExportResult:
    """导出一个会话为自包含 HTML 文件（原子写入）。

    兼容 ``(session_id, home, output_path)`` 与
    ``(session_id, output_path, home=...)`` 两种调用形态。``max_tool_chars``
    为单次工具参数/结果的截断上限；未知会话抛
    :class:`SessionNotFoundError`。
    """
    if not str(session_id or "").strip():
        raise ValueError("session_id 不能为空")
    home, db_path, target = resolve_export_call(
        args, home=home, db_path=db_path, output_path=output_path
    )
    session = load_session_export(session_id, home=home, db_path=db_path)
    document, redactions = render_session_html(
        session, max_tool_chars=max(200, int(max_tool_chars))
    )
    atomic_write_text(target, document, mode=0o600, create_parents=True)
    return ExportResult(
        path=target,
        bytes_written=len(document.encode("utf-8")),
        message_count=len(session.get("messages") or []),
        redacted_fields=redactions,
        format="html",
    )
