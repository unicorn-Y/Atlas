"""会话回顾：确定性的中文 Markdown 证据摘要 + 可选 LLM 摘要注入。

``build_recap`` 先本地计算证据（消息计数、工具使用、涉及文件、未完成错误），
再把证据交给可选的异步 ``complete(prompt)``；回调失败或返回空串时静默回退到
确定性文本，绝不因为摘要模型不可用而丢失回顾。
"""

from __future__ import annotations

import html
import inspect
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.sessions.portability_io._common import (
    flatten_text,
    iso_timestamp,
    load_session_export,
    tool_call_parts,
)
from atlas.sessions.portability_io._redaction import scrub_text

__all__ = [
    "RecapEvidence",
    "build_recap",
    "build_recap_deterministic",
    "collect_evidence",
    "render_recap",
]

logger = logging.getLogger(__name__)

_MAX_LISTED_TOOLS = 6
_MAX_LISTED_FILES = 6
_MAX_LISTED_ERRORS = 3
_PREVIEW_CHARS = 160
_AI_SUMMARY_CHARS = 4000
_ERROR_MARKERS = ("error", "exception", "traceback", "failed", "denied", "fatal", "失败", "错误")
_FILE_ARG_KEYS = ("path", "file_path", "notebook_path", "target_file", "filename")
Summarizer = Callable[[str], Awaitable[str] | str]


@dataclass(frozen=True, slots=True)
class RecapEvidence:
    """一次回顾所需的确定性证据；不含任何推测性内容。"""

    session_id: str
    title: str
    source: str
    workspace: str
    message_count: int
    user_messages: int
    assistant_messages: int
    tool_messages: int
    tool_counts: tuple[tuple[str, int], ...]
    files_touched: tuple[str, ...]
    open_errors: tuple[str, ...]
    open_tool_calls: tuple[str, ...]
    recent_user: str
    recent_assistant: str
    first_at: str
    last_at: str


def _one_line(text: Any, limit: int = _PREVIEW_CHARS) -> str:
    cleaned, _ = scrub_text(flatten_text(text))
    flat = " ".join(cleaned.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _safe_inline(text: Any) -> str:
    """行内安全文本：转义 ``<``/``>``/``&``，避免回顾被当作原始 HTML 渲染。"""
    return html.escape(str(text), quote=False)


def _looks_like_error(text: str) -> bool:
    lowered = text.lstrip().lower()
    return any(marker in lowered[:400] for marker in _ERROR_MARKERS)


def _answered_call_ids(messages: Iterable[dict[str, Any]]) -> set[str]:
    return {
        str(message.get("tool_call_id"))
        for message in messages
        if message.get("role") == "tool" and message.get("tool_call_id")
    }


def collect_evidence(
    session_id: str,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> RecapEvidence:
    """读取真实会话并计算确定性的回顾证据。"""
    session = load_session_export(session_id, home=home, db_path=db_path)
    messages = [item for item in session.get("messages") or [] if isinstance(item, dict)]
    roles = Counter(str(message.get("role") or "unknown") for message in messages)
    answered = _answered_call_ids(messages)
    tool_counter: Counter[str] = Counter()
    files: list[str] = []
    errors: list[str] = []
    for message in messages:
        if message.get("role") == "assistant":
            for tool_call in message.get("tool_calls") or []:
                name, arguments = tool_call_parts(tool_call)
                if not name:
                    continue
                tool_counter[name] += 1
                for key in _FILE_ARG_KEYS:
                    value = arguments.get(key)
                    if isinstance(value, str) and value.strip() and value not in files:
                        cleaned, _ = scrub_text(value.strip())
                        files.append(cleaned)
                        break
    all_call_ids: list[str] = []
    for message in messages:
        if message.get("role") == "assistant":
            for tool_call in message.get("tool_calls") or []:
                name, _ = tool_call_parts(tool_call)
                call_id = str(tool_call.get("id") or "") if isinstance(tool_call, dict) else ""
                if name and call_id and call_id not in answered:
                    all_call_ids.append(name)
    for message in messages:
        if message.get("role") != "tool":
            continue
        content = flatten_text(message.get("content"))
        if message.get("is_error") or _looks_like_error(content):
            name = str(message.get("tool_name") or "工具")
            errors.append(f"{name}: {_one_line(content)}")
    recent_user = ""
    recent_assistant = ""
    for message in reversed(messages):
        if not recent_assistant and message.get("role") == "assistant":
            candidate = _one_line(message.get("content"))
            if candidate:
                recent_assistant = candidate
        if not recent_user and message.get("role") == "user":
            candidate = _one_line(message.get("content"))
            if candidate:
                recent_user = candidate
        if recent_user and recent_assistant:
            break
    timestamps = [iso_timestamp(message.get("timestamp")) for message in messages]
    timestamps = [value for value in timestamps if value]
    tool_counts = tuple(sorted(tool_counter.items(), key=lambda item: (-item[1], item[0])))
    return RecapEvidence(
        session_id=str(session.get("id") or session_id),
        title=str(session.get("title") or "未命名会话"),
        source=str(session.get("source") or ""),
        workspace=str(session.get("cwd") or ""),
        message_count=len(messages),
        user_messages=roles["user"],
        assistant_messages=roles["assistant"],
        tool_messages=roles["tool"],
        tool_counts=tool_counts[:_MAX_LISTED_TOOLS],
        files_touched=tuple(files[:_MAX_LISTED_FILES]),
        open_errors=tuple(errors[-_MAX_LISTED_ERRORS:]),
        open_tool_calls=tuple(dict.fromkeys(all_call_ids))[:_MAX_LISTED_TOOLS],
        recent_user=recent_user,
        recent_assistant=recent_assistant,
        first_at=timestamps[0] if timestamps else "",
        last_at=timestamps[-1] if timestamps else "",
    )


def _tool_line(evidence: RecapEvidence) -> str:
    if not evidence.tool_counts:
        return "未记录工具调用。"
    return "、".join(f"{name}×{count}" for name, count in evidence.tool_counts)


def _range_line(evidence: RecapEvidence) -> str:
    if not evidence.first_at and not evidence.last_at:
        return "无时间戳记录"
    return f"{evidence.first_at or '未知'} ～ {evidence.last_at or '未知'}"


def render_recap(evidence: RecapEvidence, *, ai_summary: str | None = None) -> str:
    """把证据渲染成固定章节的中文 Markdown。"""
    lines: list[str] = [f"# 会话回顾：{_safe_inline(evidence.title)}", "", "## 概览"]
    lines.append(
        f"- 消息构成：共 {evidence.message_count} 条"
        f"（用户 {evidence.user_messages} / 助手 {evidence.assistant_messages}"
        f" / 工具结果 {evidence.tool_messages}）"
    )
    lines.append(f"- 时间范围：{_range_line(evidence)}")
    source = evidence.source or "未知来源"
    workspace = evidence.workspace or "未记录工作目录"
    lines.append(f"- 来源：{source} · 工作目录：{workspace}")
    lines.append(f"- 会话 ID：`{evidence.session_id}`")
    if ai_summary:
        lines.extend(["", "### AI 摘要", ai_summary])
    lines.extend(["", "## 关键进展"])
    lines.append(f"- 最近用户请求：{_safe_inline(evidence.recent_user) or '未记录'}")
    lines.append(
        f"- 最近助手回复：{_safe_inline(evidence.recent_assistant) or '尚未收到助手回复'}"
    )
    lines.append(f"- 工具调用：{_tool_line(evidence)}")
    lines.extend(["", "## 工具与文件"])
    lines.append(f"- 工具使用：{_tool_line(evidence)}")
    if evidence.files_touched:
        listed = "、".join(_safe_inline(path) for path in evidence.files_touched)
        lines.append(f"- 涉及文件：{listed}")
    else:
        lines.append("- 涉及文件：未从工具参数中记录到文件路径")
    lines.extend(["", "## 未完成或风险"])
    if evidence.open_errors:
        lines.append(f"- 近期工具错误 {len(evidence.open_errors)} 处：")
        lines.extend(f"  - {_safe_inline(error)}" for error in evidence.open_errors)
    else:
        lines.append("- 未发现近期的工具错误。")
    if evidence.open_tool_calls:
        lines.append(f"- 未配对的工具调用：{'、'.join(evidence.open_tool_calls)}")
    else:
        lines.append("- 所有工具调用都有结果。")
    lines.extend(["", "## 下一步建议"])
    suggestions: list[str] = []
    if evidence.open_errors:
        suggestions.append(
            f"先处理最近一次工具错误：{_safe_inline(evidence.open_errors[-1])}"
        )
    if evidence.open_tool_calls:
        suggestions.append(f"补齐未完成的工具调用：{'、'.join(evidence.open_tool_calls)}")
    if evidence.files_touched:
        suggestions.append(f"复核改动文件：{_safe_inline(evidence.files_touched[0])}")
    if not evidence.recent_assistant:
        suggestions.append("先让助手给出阶段性结论，再继续下一步。")
    suggestions.append("提交前运行相关单元的定向测试与静态检查。")
    lines.extend(f"- {suggestion}" for suggestion in suggestions)
    return "\n".join(lines).rstrip() + "\n"


def build_recap_deterministic(
    session_id: str,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
) -> str:
    """只依据确定性证据生成回顾（同步，无模型调用）。"""
    return render_recap(collect_evidence(session_id, home=home, db_path=db_path))


def _summary_prompt(recap_text: str) -> str:
    return (
        "你是会话复盘助手。请只依据下面的证据，用中文 Markdown 写 3-6 条要点，"
        "说明已完成的工作、关键工具/文件、未完成项与下一步建议。\n"
        "要求：以 temperature=0 的确定性风格输出（不要推测、不要编造未出现的事实）；"
        "不要输出标题层级；"
        "不要复述完整的原始对话。\n\n"
        "证据如下：\n"
        f"{recap_text}"
    )


async def build_recap(
    session_id: str,
    home: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    complete: Summarizer | None = None,
) -> str:
    """生成中文 Markdown 回顾；``complete`` 注入的摘要失败时回退到确定性文本。"""
    evidence = collect_evidence(session_id, home=home, db_path=db_path)
    deterministic = render_recap(evidence)
    if complete is None:
        return deterministic
    try:
        result = complete(_summary_prompt(deterministic))
        if inspect.isawaitable(result):
            result = await result
        summary = str(result).strip() if isinstance(result, str) else str(result or "").strip()
    except Exception as exc:  # noqa: BLE001 - 注入的摘要器失败必须回退，不能中断回顾
        logger.warning("recap summarizer failed: %s", type(exc).__name__)
        return deterministic
    if not summary:
        return deterministic
    cleaned, _ = scrub_text(summary[:_AI_SUMMARY_CHARS])
    return render_recap(evidence, ai_summary=cleaned)
