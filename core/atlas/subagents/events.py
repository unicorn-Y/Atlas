"""One normalized event model for every subagent provider.

External CLIs stream their own dialects: Claude Code emits Anthropic
``stream-json`` messages, Codex emits ``item.*`` thread events, ACP emits
JSON-RPC ``session/update`` notifications. A host that wants to show progress,
forward text, or record a tool call should not learn three dialects. Every
adapter therefore maps its wire records here, into five kinds:

``assistant_text``
    Model-visible text produced by the child.
``tool_call``
    A tool the child started or updated.
``progress``
    Anything else observable (phase changes, stderr, ignored frames).
``result``
    The child's terminal answer, optionally with usage.
``error``
    A provider-reported failure.

The mapping is intentionally lossy about provider specifics: unparsed frames
become ``progress`` so an upgraded CLI that adds a frame type cannot crash a
run, and the original record is retained under ``data["raw"]`` only when it is
small enough to be worth keeping.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

EVENT_ASSISTANT_TEXT = "assistant_text"
EVENT_TOOL_CALL = "tool_call"
EVENT_PROGRESS = "progress"
EVENT_RESULT = "result"
EVENT_ERROR = "error"

EVENT_KINDS: frozenset[str] = frozenset({
    EVENT_ASSISTANT_TEXT, EVENT_TOOL_CALL, EVENT_PROGRESS, EVENT_RESULT, EVENT_ERROR,
})
TERMINAL_KINDS: frozenset[str] = frozenset({EVENT_RESULT, EVENT_ERROR})

#: Frame dialects the registry knows; each maps to a normalizer below.
WIRE_PROFILES: tuple[str, ...] = ("claude-code", "codex", "acp", "sdk")

#: Bound on one event's text so a runaway child cannot exhaust host memory.
MAX_EVENT_TEXT = 200_000
#: Records larger than this are not echoed back as ``data["raw"]``.
MAX_RAW_RECORD = 4_000


@dataclass(frozen=True)
class SubagentEvent:
    """One normalized child event, ordered by the run's ``seq``."""

    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    seq: int = 0

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"unknown subagent event kind: {self.kind}")
        if type(self.seq) is not int or self.seq < 0:
            raise ValueError("subagent event seq must be a non-negative integer")

    @property
    def terminal(self) -> bool:
        """Whether this event ends the run's stream."""
        return self.kind in TERMINAL_KINDS

    @property
    def text(self) -> str:
        """The event's human-readable text, empty when it has none."""
        value = self.data.get("text")
        return value if isinstance(value, str) else ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "seq": self.seq, "data": dict(self.data)}


def clip_text(value: Any, limit: int = MAX_EVENT_TEXT) -> str:
    """Coerce any wire value to bounded text without raising on odd bodies."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def parse_ndjson_line(line: str) -> dict[str, Any] | None:
    """Decode one NDJSON/JSONL line, or ``None`` when it is not an object.

    A CLI that prints a banner, a stack trace, or a partial line must not abort
    the run: the reader turns ``None`` into a ``progress`` event instead.
    """
    text = str(line or "").strip()
    if not text:
        return None
    try:
        record = json.loads(text)
    except (TypeError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _blocks_text(value: Any) -> str:
    """Join text out of a string, a content-block list, or an SDK block dict."""
    if isinstance(value, str):
        return value
    parts: list[str] = []
    if isinstance(value, Mapping):
        items: Any = [value]
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return ""
    for item in items:
        if isinstance(item, str):
            parts.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        if item.get("type") in {"text", "input_text", "output_text"} or "text" in item:
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif isinstance(item.get("content"), (str, list, tuple)):
            parts.append(_blocks_text(item.get("content")))
    return "".join(parts)


def _event(kind: str, **data: Any) -> SubagentEvent:
    return SubagentEvent(kind=kind, data={key: value for key, value in data.items()
                                           if value is not None})


def _normalize_claude_code(record: Mapping[str, Any]) -> tuple[SubagentEvent, ...]:
    kind = str(record.get("type") or "")
    if kind == "assistant":
        message = record.get("message")
        content = message.get("content") if isinstance(message, Mapping) else message
        items = content if isinstance(content, (list, tuple)) else [content]
        events: list[SubagentEvent] = []
        for item in items:
            if isinstance(item, Mapping) and item.get("type") == "tool_use":
                events.append(_event(
                    EVENT_TOOL_CALL,
                    name=clip_text(item.get("name"), 200),
                    arguments=item.get("input"),
                    call_id=clip_text(item.get("id"), 200) or None,
                    phase="start",
                ))
            else:
                text = _blocks_text(item)
                if text:
                    events.append(_event(EVENT_ASSISTANT_TEXT, text=clip_text(text)))
        return tuple(events) or (_event(EVENT_PROGRESS, text="assistant frame"),)
    if kind == "result":
        is_error = bool(record.get("is_error"))
        text = clip_text(record.get("result"))
        if is_error or str(record.get("subtype") or "") != "success":
            detail = text or clip_text("; ".join(
                str(item) for item in (record.get("errors") or ()) if str(item).strip()
            )) or "claude-code reported a non-success result"
            return (_event(EVENT_ERROR, message=detail,
                           subtype=clip_text(record.get("subtype"), 80) or None),)
        usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
        return (_event(EVENT_RESULT, text=text, usage=dict(usage) if usage else None,
                       subtype="success"),)
    if kind == "error":
        detail = clip_text(record.get("error") or record.get("message") or "claude-code error")
        return (_event(EVENT_ERROR, message=detail),)
    if kind == "system":
        subtype = clip_text(record.get("subtype") or "event", 80)
        return (_event(EVENT_PROGRESS, text=f"claude-code system: {subtype}"),)
    if kind == "user":
        return (_event(EVENT_PROGRESS, text="claude-code tool result frame"),)
    return ()


def _normalize_codex(record: Mapping[str, Any]) -> tuple[SubagentEvent, ...]:
    kind = str(record.get("type") or "")
    item = record.get("item") if isinstance(record.get("item"), Mapping) else {}
    if kind in {"item.completed", "item.started", "item.updated"}:
        item_type = str(item.get("type") or "")
        phase = "start" if kind == "item.started" else "update"
        if item_type in {"agent_message", "assistant_message"}:
            text = clip_text(item.get("text"))
            return (_event(EVENT_ASSISTANT_TEXT, text=text),) if text else ()
        if item_type in {"command_execution", "mcp_tool_call", "tool_call", "file_change"}:
            return (_event(
                EVENT_TOOL_CALL,
                name=clip_text(item.get("command") or item_type, 200),
                arguments=item.get("arguments") or item.get("command") or None,
                call_id=clip_text(item.get("id"), 200) or None,
                phase=phase,
            ),)
        if item_type in {"reasoning", "agent_reasoning"}:
            text = clip_text(item.get("text"))
            return (_event(EVENT_PROGRESS, text=text),) if text else ()
        return (_event(EVENT_PROGRESS, text=f"codex item: {clip_text(item_type, 80)}"),)
    if kind in {"turn.completed", "task.completed"}:
        usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
        text = clip_text(item.get("text") if item else record.get("result"))
        return (_event(EVENT_RESULT, text=text, usage=dict(usage) if usage else None),)
    if kind in {"turn.failed", "error", "task.failed"}:
        failure = record.get("error")
        detail = failure.get("message") if isinstance(failure, Mapping) else failure
        return (_event(EVENT_ERROR, message=clip_text(detail or record.get("message")
                                                     or "codex error")),)
    if kind in {"thread.started", "turn.started", "item.reasoning"}:
        return (_event(EVENT_PROGRESS, text=f"codex {kind}"),)
    return ()


def _normalize_acp(record: Mapping[str, Any]) -> tuple[SubagentEvent, ...]:
    method = str(record.get("method") or "")
    params = record.get("params") if isinstance(record.get("params"), Mapping) else {}
    if method == "session/update":
        update = params.get("update") if isinstance(params.get("update"), Mapping) else {}
        kind = str(update.get("sessionUpdate") or update.get("session_update") or "")
        if kind == "agent_message_chunk":
            text = _blocks_text(update.get("content"))
            return (_event(EVENT_ASSISTANT_TEXT, text=clip_text(text)),) if text else ()
        if kind in {"tool_call", "tool_call_update"}:
            return (_event(
                EVENT_TOOL_CALL,
                name=clip_text(update.get("title") or update.get("kind") or "tool", 200),
                arguments=update.get("rawInput") or update.get("raw_input"),
                call_id=clip_text(update.get("toolCallId") or update.get("tool_call_id"), 200)
                or None,
                phase="start" if kind == "tool_call" else "update",
            ),)
        if kind in {"plan", "agent_thought_chunk"}:
            text = _blocks_text(update.get("content")) or clip_text(update.get("entries"))
            return (_event(EVENT_PROGRESS, text=text),) if text else ()
        return (_event(EVENT_PROGRESS, text=f"acp update: {clip_text(kind, 80)}"),)
    if "error" in record:
        error = record.get("error") if isinstance(record.get("error"), Mapping) else {}
        return (_event(EVENT_ERROR, message=clip_text(
            error.get("message") or record.get("error") or "acp error"),),)
    if "result" in record:
        result = record.get("result")
        if isinstance(result, Mapping):
            text = _blocks_text(result.get("content")) or clip_text(result.get("text"))
            usage = result.get("usage") if isinstance(result.get("usage"), Mapping) else None
        else:
            text, usage = clip_text(result), None
        return (_event(EVENT_RESULT, text=text, usage=dict(usage) if usage else None),)
    return (_event(EVENT_PROGRESS, text=f"acp frame: {clip_text(method or 'notification', 80)}"),)


def _normalize_sdk(record: Mapping[str, Any]) -> tuple[SubagentEvent, ...]:
    kind = str(record.get("type") or "")
    if kind in {EVENT_ASSISTANT_TEXT, "text", "assistant"}:
        return (_event(EVENT_ASSISTANT_TEXT, text=clip_text(_blocks_text(
            record.get("text") or record.get("content")) or record.get("content")),),)
    if kind in {EVENT_TOOL_CALL, "tool"}:
        return (_event(
            EVENT_TOOL_CALL,
            name=clip_text(record.get("name") or "tool", 200),
            arguments=record.get("arguments"),
            call_id=clip_text(record.get("call_id") or record.get("id"), 200) or None,
            phase=str(record.get("phase") or "start"),
        ),)
    if kind in {EVENT_RESULT, "done"}:
        usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
        return (_event(EVENT_RESULT, text=clip_text(
            record.get("text") or record.get("result")), usage=dict(usage) if usage else None),)
    if kind in {EVENT_ERROR, "failed"}:
        return (_event(EVENT_ERROR, message=clip_text(
            record.get("error") or record.get("message") or "sdk error")),)
    if kind == EVENT_PROGRESS:
        return (_event(EVENT_PROGRESS, text=clip_text(record.get("text"))),)
    return ()


_NORMALIZERS = {
    "claude-code": _normalize_claude_code,
    "codex": _normalize_codex,
    "acp": _normalize_acp,
    "sdk": _normalize_sdk,
}


def normalize_wire_event(
    profile: str, record: Mapping[str, Any],
) -> tuple[SubagentEvent, ...]:
    """Map one provider wire record onto zero or more normalized events.

    An unrecognized frame for a known profile yields no event (it carries no
    model-visible meaning); an unrecognized *profile* is refused because
    silently accepting it would hide a mis-registered provider.
    """
    normalizer = _NORMALIZERS.get(profile)
    if normalizer is None:
        raise ValueError(f"unknown subagent wire profile: {profile}")
    if not isinstance(record, Mapping):
        raise ValueError("subagent wire record must be an object")
    events = normalizer(record)
    if len(json.dumps(record, default=str)) <= MAX_RAW_RECORD:
        for event in events:
            event.data.setdefault("raw", dict(record))
    return events
