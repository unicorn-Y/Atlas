"""外部编码代理会话（Claude Code / Codex CLI）JSONL 的容错解析与导入。

外部日志只被读取，绝不修改。解析器把真实日志行归一成
:class:`ForeignMessage`（角色、文本、工具调用/结果、时间戳、来源 id），
坏行按数量计数后跳过——单行损坏不会中止整次导入。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.sessions.portability_io._common import resolve_db_path, split_home_or_db

__all__ = [
    "ForeignMessage",
    "ForeignSession",
    "ForeignToolCall",
    "SUPPORTED_SOURCES",
    "import_session_into_atlas",
    "normalize_source",
    "parse_foreign_session",
    "parse_session",
    "parse_session_file",
]

SUPPORTED_SOURCES = ("claude", "codex")

_SOURCE_ALIASES = {
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "codex": "codex",
    "codex-cli": "codex",
    "codex_cli": "codex",
}
_SOURCE_LABELS = {"claude": "Claude Code", "codex": "Codex CLI"}

_MAX_IMPORT_BYTES = 64 * 1024 * 1024
_TITLE_MAX = 120

# 外部日志里的注入式上下文包装，不是用户手写输入。
_WRAPPER_TAG_RE = re.compile(
    r"^<(?:user_instructions|environment_context|recommended_plugins|"
    r"skills_instructions|permissions[_-]instructions|turn_context|"
    r"command-name|command-message|local-command-stdout|system-reminder)\b",
    re.IGNORECASE,
)
_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})
_TOOL_RESULT_BLOCK_TYPES = frozenset({"tool_result", "function_call_output"})
_CODEX_TOOL_CALL_TYPES = frozenset({"function_call", "custom_tool_call", "local_shell_call"})
_CODEX_TOOL_OUTPUT_TYPES = frozenset(
    {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}
)
_ERROR_MARKERS = ("error", "failed", "exception", "traceback", "denied", "失败", "错误")


@dataclass(frozen=True, slots=True)
class ForeignToolCall:
    """外部日志中的一次工具调用。"""

    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ForeignMessage:
    """归一化后的一条消息；``tool_calls``/``tool_call_id`` 仅在相关角色上出现。"""

    role: str
    text: str
    timestamp: float | None = None
    message_id: str | None = None
    parent_id: str | None = None
    tool_calls: tuple[ForeignToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False

    def as_dict(self) -> dict[str, Any]:
        """JSON 友好的预览投影。"""
        return {
            "role": self.role,
            "text": self.text,
            "timestamp": self.timestamp,
            "message_id": self.message_id,
            "parent_id": self.parent_id,
            "tool_calls": [
                {"call_id": call.call_id, "name": call.name, "arguments": call.arguments}
                for call in self.tool_calls
            ],
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "is_error": self.is_error,
        }


@dataclass(frozen=True, slots=True)
class ForeignSession:
    """一份归一化后的外部会话。"""

    source: str
    path: Path
    source_session_id: str | None
    title: str
    cwd: str | None
    model: str | None
    messages: tuple[ForeignMessage, ...]
    skipped_lines: int = 0
    fingerprint: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        """``[来源] 标题``，用于界面列表。"""
        title = (self.title or self.path.stem).strip()
        return f"[{_SOURCE_LABELS.get(self.source, self.source)}] {title[:_TITLE_MAX]}"

    def as_dict(self) -> dict[str, Any]:
        """JSON 友好的预览投影（不含文件内容）。"""
        return {
            "source": self.source,
            "path": str(self.path),
            "source_session_id": self.source_session_id,
            "title": self.title,
            "cwd": self.cwd,
            "model": self.model,
            "skipped_lines": self.skipped_lines,
            "fingerprint": self.fingerprint,
            "metadata": dict(self.metadata),
            "messages": [message.as_dict() for message in self.messages],
        }


def normalize_source(source: str) -> str:
    """校验并归一化来源标识（``claude`` / ``codex`` 及其常见别名）。"""
    canonical = _SOURCE_ALIASES.get(str(source or "").strip().lower().lstrip("@"))
    if canonical is None:
        raise ValueError(f"不支持的外部会话来源：{source!r}（支持 claude / codex）")
    return canonical


# ---------------------------------------------------------------------------
# 行读取与基础归一化
# ---------------------------------------------------------------------------


def _read_json_lines(text: str) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    skipped = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            skipped += 1
            continue
        if isinstance(record, dict):
            records.append(record)
        else:
            skipped += 1
    return records, skipped


def _coerce_timestamp(value: Any) -> float | None:
    """接受 epoch 数字/文本或 ISO-8601（含 ``Z``）；无法识别时返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if _finite(value) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is not None:
        return number if _finite(number) else None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _is_wrapper_text(text: str) -> bool:
    return bool(_WRAPPER_TAG_RE.match(text.lstrip()))


def _flatten_content(value: Any) -> str:
    """把消息内容（字符串 / 块列表 / 块字典）压成纯文本。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_flatten_content(item) for item in value]
        return "\n\n".join(part for part in parts if part.strip())
    if isinstance(value, dict):
        block_type = value.get("type")
        if block_type in _TEXT_BLOCK_TYPES:
            text = value.get("text")
            return text if isinstance(text, str) else ""
        if block_type in _TOOL_RESULT_BLOCK_TYPES:
            return _flatten_content(value.get("content") or value.get("output"))
        if block_type in {"image", "input_image"}:
            return "[图片]"
        if block_type in {"thinking", "reasoning", "redacted_thinking"}:
            return ""
        text = value.get("text")
        if isinstance(text, str):
            return text
    return ""


def _blocks(content: Any) -> Iterable[Any]:
    if isinstance(content, list):
        return content
    return (content,) if content is not None else ()


def _arguments_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return {"input": value}
        return parsed if isinstance(parsed, dict) else {"input": parsed}
    if value is None:
        return {}
    return {"input": value}


def _first_user_line(messages: Iterable[ForeignMessage]) -> str:
    for message in messages:
        if message.role == "user":
            line = message.text.strip().splitlines()[0].strip() if message.text.strip() else ""
            if line:
                return line
    return ""


# ---------------------------------------------------------------------------
# Claude Code 日志
# ---------------------------------------------------------------------------


def _parse_claude(records: Iterable[dict[str, Any]]) -> tuple[list[ForeignMessage], dict[str, Any]]:
    messages: list[ForeignMessage] = []
    cwd: str | None = None
    session_id: str | None = None
    summary: str | None = None
    metadata: dict[str, Any] = {}
    for record in records:
        record_type = record.get("type")
        if record_type == "summary":
            value = record.get("summary")
            if isinstance(value, str) and value.strip():
                summary = value.strip()
            continue
        if record_type not in ("user", "assistant"):
            continue
        if record.get("isSidechain") or record.get("isMeta"):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or record_type).strip().lower()
        timestamp = _coerce_timestamp(record.get("timestamp") or message.get("timestamp"))
        message_id = record.get("uuid") if isinstance(record.get("uuid"), str) else None
        parent_id = record.get("parentUuid") if isinstance(record.get("parentUuid"), str) else None
        if cwd is None and isinstance(record.get("cwd"), str):
            cwd = record["cwd"]
        if session_id is None and isinstance(record.get("sessionId"), str):
            session_id = record["sessionId"]
        if isinstance(record.get("version"), str):
            metadata.setdefault("cli_version", record["version"])
        if isinstance(record.get("gitBranch"), str):
            metadata.setdefault("git_branch", record["gitBranch"])
        content = message.get("content")
        if role == "assistant":
            text_parts: list[str] = []
            calls: list[ForeignToolCall] = []
            for block in _blocks(content):
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type in _TEXT_BLOCK_TYPES:
                    value = block.get("text")
                    if isinstance(value, str):
                        text_parts.append(value)
                elif block_type == "tool_use":
                    name = str(block.get("name") or "tool")
                    call_id = str(block.get("id") or f"toolu-{len(messages)}-{len(calls)}")
                    calls.append(
                        ForeignToolCall(call_id, name, _arguments_object(block.get("input")))
                    )
                elif block_type in {"image", "input_image"}:
                    text_parts.append("[图片]")
            text = "\n\n".join(part for part in text_parts if part.strip())
            if text or calls:
                messages.append(
                    ForeignMessage(
                        role="assistant",
                        text=text,
                        timestamp=timestamp,
                        message_id=message_id,
                        parent_id=parent_id,
                        tool_calls=tuple(calls),
                    )
                )
        elif role == "user":
            text_parts = []
            results: list[ForeignMessage] = []
            for block in _blocks(content):
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type in _TEXT_BLOCK_TYPES:
                    value = block.get("text")
                    if isinstance(value, str):
                        text_parts.append(value)
                elif block_type == "tool_result":
                    result_text = _flatten_content(block.get("content"))
                    is_error = bool(block.get("is_error")) or _looks_like_error(result_text)
                    results.append(
                        ForeignMessage(
                            role="tool",
                            text=result_text,
                            timestamp=timestamp,
                            message_id=message_id,
                            parent_id=parent_id,
                            tool_call_id=str(block.get("tool_use_id") or "") or None,
                            is_error=is_error,
                        )
                    )
                elif block_type in {"image", "input_image"}:
                    text_parts.append("[图片]")
            text = "\n\n".join(part for part in text_parts if part.strip())
            if text and not _is_wrapper_text(text):
                messages.append(
                    ForeignMessage(
                        role="user",
                        text=text,
                        timestamp=timestamp,
                        message_id=message_id,
                        parent_id=parent_id,
                    )
                )
            messages.extend(results)
    meta = {"summary": summary, **metadata}
    return messages, {"cwd": cwd, "session_id": session_id, "title": summary, "metadata": meta}


# ---------------------------------------------------------------------------
# Codex CLI 日志
# ---------------------------------------------------------------------------


def _codex_tool_call(payload: dict[str, Any], payload_type: str, index: int) -> ForeignToolCall:
    if payload_type == "custom_tool_call":
        name = str(payload.get("name") or "custom_tool")
        raw = payload.get("input")
    elif payload_type == "local_shell_call":
        name = str(payload.get("name") or "local_shell")
        raw = payload.get("action")
    else:
        name = str(payload.get("name") or "function")
        raw = payload.get("arguments")
    call_id = str(payload.get("call_id") or payload.get("id") or f"call-{index}")
    return ForeignToolCall(call_id, name, _arguments_object(raw))


def _looks_like_error(text: str) -> bool:
    lowered = text.lstrip().lower()
    return any(marker in lowered[:400] for marker in _ERROR_MARKERS)


def _parse_codex(records: Iterable[dict[str, Any]]) -> tuple[list[ForeignMessage], dict[str, Any]]:
    messages: list[ForeignMessage] = []
    fallback: list[ForeignMessage] = []
    cwd: str | None = None
    session_id: str | None = None
    model: str | None = None
    metadata: dict[str, Any] = {}
    saw_message_item = False
    for record in records:
        record_type = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        timestamp = _coerce_timestamp(record.get("timestamp"))
        if record_type == "session_meta":
            if session_id is None:
                value = payload.get("id") or payload.get("session_id")
                if isinstance(value, str) and value.strip():
                    session_id = value.strip()
            if cwd is None and isinstance(payload.get("cwd"), str):
                cwd = payload["cwd"]
            for key in ("originator", "cli_version", "source"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    metadata.setdefault(key, value)
        elif record_type == "turn_context":
            if cwd is None and isinstance(payload.get("cwd"), str):
                cwd = payload["cwd"]
            value = payload.get("model") or payload.get("model_name")
            if isinstance(value, str) and value:
                model = value
            if isinstance(payload.get("approval_policy"), str):
                metadata.setdefault("approval_policy", payload["approval_policy"])
        elif record_type == "response_item":
            payload_type = str(payload.get("type") or "")
            if payload_type == "message":
                role = str(payload.get("role") or "").strip().lower()
                text = _flatten_content(payload.get("content")).strip()
                if role in {"user", "assistant"} and text:
                    if role == "user" and _is_wrapper_text(text):
                        continue
                    messages.append(
                        ForeignMessage(role=role, text=text, timestamp=timestamp)
                    )
                    saw_message_item = True
            elif payload_type in _CODEX_TOOL_CALL_TYPES:
                messages.append(
                    ForeignMessage(
                        role="assistant",
                        text="",
                        timestamp=timestamp,
                        tool_calls=(
                            _codex_tool_call(payload, payload_type, len(messages)),
                        ),
                    )
                )
            elif payload_type in _CODEX_TOOL_OUTPUT_TYPES:
                output = _flatten_content(payload.get("output") or payload.get("content"))
                messages.append(
                    ForeignMessage(
                        role="tool",
                        text=output,
                        timestamp=timestamp,
                        tool_call_id=str(payload.get("call_id") or "") or None,
                        tool_name=str(payload.get("name") or "") or None,
                        is_error=bool(payload.get("is_error")) or _looks_like_error(output),
                    )
                )
        elif record_type == "event_msg":
            payload_type = str(payload.get("type") or "")
            text = payload.get("message")
            if isinstance(text, str) and text.strip():
                if payload_type == "user_message":
                    fallback.append(
                        ForeignMessage(role="user", text=text.strip(), timestamp=timestamp)
                    )
                elif payload_type == "agent_message":
                    fallback.append(
                        ForeignMessage(role="assistant", text=text.strip(), timestamp=timestamp)
                    )
    if not saw_message_item and fallback:
        for message in fallback:
            if message.role == "user" and _is_wrapper_text(message.text):
                continue
            messages.append(message)
    return messages, {"cwd": cwd, "session_id": session_id, "model": model, "metadata": metadata}


# ---------------------------------------------------------------------------
# 公共入口
# ---------------------------------------------------------------------------


def parse_session_file(path: str | Path, source: str) -> ForeignSession:
    """解析一个外部会话 JSONL；坏行计数后跳过，返回归一化会话。"""
    canonical = normalize_source(source)
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise ValueError(f"外部会话文件不存在：{file_path}")
    if file_path.stat().st_size > _MAX_IMPORT_BYTES:
        raise ValueError(f"外部会话文件过大（上限 {_MAX_IMPORT_BYTES // (1024 * 1024)} MiB）")
    raw = file_path.read_bytes()
    fingerprint = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8-sig", errors="replace")
    records, skipped = _read_json_lines(text)
    parser = _parse_claude if canonical == "claude" else _parse_codex
    messages, meta = parser(records)
    title = str(meta.get("title") or "").strip() or _first_user_line(messages) or file_path.stem
    return ForeignSession(
        source=canonical,
        path=file_path.resolve(),
        source_session_id=meta.get("session_id"),
        title=title[:_TITLE_MAX],
        cwd=meta.get("cwd"),
        model=meta.get("model"),
        messages=tuple(messages),
        skipped_lines=skipped,
        fingerprint=fingerprint,
        metadata=dict(meta.get("metadata") or {}),
    )


def _db_messages(parsed: ForeignSession) -> list[dict[str, Any]]:
    """把归一化消息转成 SessionDB 导入载荷，保持工具调用/结果配对。"""
    call_ids = {
        call.call_id
        for message in parsed.messages
        for call in message.tool_calls
        if call.call_id
    }
    result_ids = {
        message.tool_call_id
        for message in parsed.messages
        if message.role == "tool" and message.tool_call_id
    }
    messages: list[dict[str, Any]] = []
    for message in parsed.messages:
        if message.role == "user":
            if not message.text.strip():
                continue
            item: dict[str, Any] = {"role": "user", "content": message.text}
        elif message.role == "assistant":
            paired = [call for call in message.tool_calls if call.call_id in result_ids]
            unpaired = [call for call in message.tool_calls if call.call_id not in result_ids]
            text = message.text
            if unpaired:
                notes = "\n".join(f"[调用工具：{call.name}]" for call in unpaired)
                text = f"{text}\n\n{notes}" if text.strip() else notes
            if not text.strip() and not paired:
                continue
            item = {"role": "assistant", "content": text}
            if paired:
                item["tool_calls"] = [
                    {
                        "id": call.call_id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in paired
                ]
        elif message.role == "tool":
            if not message.text.strip():
                continue
            if message.tool_call_id and message.tool_call_id in call_ids:
                item = {
                    "role": "tool",
                    "content": message.text,
                    "tool_call_id": message.tool_call_id,
                    "tool_name": message.tool_name or "tool",
                }
            else:
                # 孤立结果无法配对成工具行；作为助手文本保留，避免孤儿工具结果。
                label = f" · {message.tool_name}" if message.tool_name else ""
                item = {
                    "role": "assistant",
                    "content": f"[工具结果{label}]\n{message.text}",
                }
        else:
            continue
        if message.timestamp is not None:
            item["timestamp"] = message.timestamp
        messages.append(item)
    return messages


def import_session_into_atlas(
    source_path: str | Path,
    source: str,
    target: str | Path | None = None,
    *,
    home: str | Path | None = None,
    db_path: str | Path | None = None,
) -> str:
    """把一份外部 JSONL 导入 Atlas SessionDB；重复导入返回既有会话 id。

    幂等由 SessionDB 的 ``import_foreign_history`` 保证：同一来源工具 +
    外部 session id（缺失时用文件路径）+ 内容指纹只落一份记录。
    """
    canonical = normalize_source(source)
    if target is not None:
        if home is not None or db_path is not None:
            raise ValueError("home/db_path 与位置参数 target 只能提供一个")
        home, db_path = split_home_or_db(target)
    parsed = parse_session_file(source_path, canonical)
    messages = _db_messages(parsed)
    if not messages:
        raise ValueError(
            f"未从 {Path(source_path).name} 解析出可导入的消息"
            f"（已跳过 {parsed.skipped_lines} 行无效记录）"
        )
    from atlas.engine.state.atlas_state import SessionDB

    db_file = resolve_db_path(home, db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)
    origin = {
        "tool": canonical,
        "foreign_session_id": parsed.source_session_id,
        "path": str(parsed.path),
        "fingerprint": parsed.fingerprint,
        "skipped_lines": parsed.skipped_lines,
        "cwd": parsed.cwd,
        "model": parsed.model,
    }
    title = f"{_SOURCE_LABELS[canonical]} · {parsed.title}"[:_TITLE_MAX]
    session_cwd = parsed.cwd if parsed.cwd and Path(parsed.cwd).expanduser().is_dir() else None
    with SessionDB(db_path=db_file) as db:
        result = db.import_foreign_history(
            origin,
            messages,
            title=title,
            cwd=session_cwd,
            profile=db._own_profile_name(),
        )
    session_id = str(result.get("session_id") or "")
    if not session_id:
        raise RuntimeError("外部会话导入未返回会话 id")
    return session_id


# 兼容别名：外部会话预览与导入共用同一个解析器。
parse_foreign_session = parse_session_file
parse_session = parse_session_file
