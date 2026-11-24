"""Unified tool presentation (port of DSH ``agent-tool-presentation``).

Every surface that shows a tool call — the run transcript, the approval card,
the CLI, future clients — must show the same title, the same one-line summary,
the same redacted arguments, and the same result classification. Before this
module each surface grew its own branch: ``engine/agent/display.py`` only
redacted ``browser_type.text`` while a ``local_file`` write carrying a token in
its content went out in the clear. The policy now lives here, once.

Presentation is pure: it never runs a tool and never mutates its arguments.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

from atlas.presets.persona import render_template

#: Key-name hints that mark a value as a secret wherever it appears in arguments.
SENSITIVE_KEY_HINTS: tuple[str, ...] = (
    "password", "passwd", "secret", "token", "api_key", "apikey", "authorization",
    "cookie", "credential", "private_key", "access_key", "client_secret",
)

#: Tools whose free-text fields are treated as sensitive even when the value is
#: not secret-shaped (typed browser content can be a password the user pasted).
FORCE_REDACT_TEXT_KEYS: dict[str, frozenset[str]] = {
    "browser_type": frozenset({"text"}),
    "browser_fill": frozenset({"text", "value"}),
    "local_file": frozenset(),  # content is shown; secret-shaped spans are still scrubbed
}

REDACTED = "***"

#: Display-only assignment scrub. The shared egress redactor deliberately only
#: masks credential-shaped values on assignment lines it can prove are config;
#: a transcript is a display surface where ``token=…`` must never survive, so a
#: key-name pass runs first and the shape pass still runs over the result.
_SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:password|passwd|secret|token|api[_-]?key|apikey|"
    r"access[_-]?key|client[_-]?secret|credential)[A-Za-z0-9_.-]*)(\s*[:=]\s*)([^\s,;&\"'}{]+)"
)


def _redact_text(value: str, *, force: bool = True) -> str:
    from atlas.engine.agent.redact import redact_sensitive_text

    scrubbed = _SENSITIVE_ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", value,
    )
    try:
        return redact_sensitive_text(scrubbed, force=force)
    except (TypeError, ValueError):  # a display path must never explode on odd input
        return scrubbed


def is_sensitive_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(hint in lowered for hint in SENSITIVE_KEY_HINTS)


def redact_arguments(
    arguments: Any, *, tool_name: str = "",
) -> Any:
    """Return a display copy of ``arguments`` with sensitive values masked.

    Masking rules, in order: a sensitive key name (including the tool's own
    declared sensitive fields) masks its whole value; every string is scrubbed of
    recognised credential shapes unconditionally, because a display path must not
    depend on the profile's logging redaction preference. Structure is preserved
    so the UI can still show keys and nesting.
    """
    tool_sensitive = presentation_for(tool_name).sensitive_keys
    forced = FORCE_REDACT_TEXT_KEYS.get(str(tool_name), frozenset())

    def walk(value: Any, key: str | None) -> Any:
        if isinstance(value, dict):
            return {str(item_key): walk(item, str(item_key)) for item_key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [walk(item, key) for item in value]
        if key is not None and (is_sensitive_key(key) or key in tool_sensitive or key in forced):
            return REDACTED
        if isinstance(value, str):
            return _redact_text(value, force=True)
        return value

    return walk(arguments, None)


def _first_text(value: Any, keys: tuple[str, ...]) -> str:
    if isinstance(value, dict):
        for key in keys:
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, (list, tuple)) and item:
                return " ".join(str(part) for part in item)
        for item in value.values():
            text = _first_text(item, keys)
            if text:
                return text
    elif isinstance(value, (list, tuple)):
        for item in value:
            text = _first_text(item, keys)
            if text:
                return text
    return ""


ERROR_HINTS = ("traceback", "error:", "failed", "failure", "exception", "错误", "失败")
DENIED_HINTS = ("denied", "approval_required", "permission denied", "被拒绝", "未授权")


def classify_result(result: Any) -> str:
    """Classify a tool result as ``ok | empty | error | denied | truncated``."""
    if result is None:
        return "empty"
    if isinstance(result, dict):
        lowered_keys = {str(key).lower() for key in result}
        if lowered_keys & {"denied", "approval_denied", "permission_denied"}:
            return "denied"
        if (
            result.get("ok") is False
            or result.get("is_error") is True
            or result.get("success") is False
        ):
            return "error"
        if (
            result.get("is_error") is False
            or result.get("ok") is True
            or result.get("success") is True
        ):
            if result.get("truncated") is True:
                return "truncated"
            return "ok" if result else "empty"
        if result.get("truncated") is True:
            return "truncated"
        if not result:
            return "empty"
        text = _first_text(result, ("content", "stdout", "output", "text", "data", "result"))
        if text:
            lowered = text.lower()
            if any(hint in lowered for hint in ERROR_HINTS):
                return "error"
            return "ok"
        return "ok"
    if isinstance(result, str):
        if not result.strip():
            return "empty"
        lowered = result.lower()
        if any(hint in lowered for hint in DENIED_HINTS):
            return "denied"
        if any(hint in lowered for hint in ERROR_HINTS):
            return "error"
        return "ok"
    return "ok"


def _result_summary(result: Any, *, max_length: int = 240) -> str:
    kind = classify_result(result)
    if kind == "empty":
        return ""
    text = ""
    if isinstance(result, dict):
        text = _first_text(
            result, ("summary", "message", "content", "stdout", "output", "text", "data", "result"),
        )
    elif isinstance(result, str):
        text = result
    else:
        text = str(result)
    text = _redact_text(text, force=True).strip()
    if len(text) > max_length:
        text = text[: max_length - 1].rstrip() + "…"
    return text


def _pretty_tool(tool_name: str) -> str:
    name = str(tool_name or "tool").strip()
    if name.startswith("mcp__"):
        server, _, remote = name.partition("__")[2].partition("__")
        return f"{remote or server} ({server})".strip()
    return name.replace("_", " ")


@dataclass(frozen=True)
class ToolPresentation:
    """A tool's presentation contract.

    ``title`` and ``summary`` are strict templates over the *display* arguments
    (already redacted); the variables available are the argument keys plus
    ``tool``. Missing variables degrade to the generic title rather than failing
    a render, because presentation must never break a run.
    """

    tool: str
    title: str = ""
    summary: str = ""
    sensitive_keys: frozenset[str] = frozenset()
    summary_keys: tuple[str, ...] = (
        "path", "command", "query", "url", "pattern", "goal", "name", "prompt",
    )

    def _variables(self, arguments: Any) -> dict[str, Any]:
        values: dict[str, Any] = {"tool": self.tool}
        if isinstance(arguments, dict):
            for key, value in arguments.items():
                if isinstance(value, (str, int, float, bool)):
                    values[str(key)] = value
        return values

    def title_for(self, arguments: Any) -> str:
        raw = self.title or _pretty_tool(self.tool)
        try:
            return render_template(raw, self._variables(arguments)) or _pretty_tool(self.tool)
        except ValueError:
            return _pretty_tool(self.tool)

    def summary_for(self, arguments: Any) -> str:
        if self.summary:
            try:
                return render_template(self.summary, self._variables(arguments)).strip()
            except ValueError:
                pass
        if isinstance(arguments, dict):
            for key in self.summary_keys:
                value = arguments.get(key)
                if key in self.sensitive_keys:
                    return REDACTED
                if isinstance(value, str) and value.strip():
                    return _redact_text(value.strip(), force=True)[:160]
        return ""


DEFAULT_TOOL_PRESENTATIONS: dict[str, ToolPresentation] = {
    "local_file": ToolPresentation(
        tool="local_file",
        title="文件操作",
        summary="{{action}} {{path}}",
        summary_keys=("path", "action"),
    ),
    "read_file": ToolPresentation(tool="read_file", title="读取文件", summary="{{path}}"),
    "search_files": ToolPresentation(tool="search_files", title="搜索文件", summary="{{pattern}}"),
    "local_shell": ToolPresentation(
        tool="local_shell", title="运行命令", summary="{{command}}",
        sensitive_keys=frozenset({"env"}),
    ),
    "run_command": ToolPresentation(
        tool="run_command", title="运行命令", summary="{{command}}",
        sensitive_keys=frozenset({"env"}),
    ),
    "browser_type": ToolPresentation(
        tool="browser_type", title="浏览器输入", summary="{{text}}",
        sensitive_keys=frozenset({"text"}),
        summary_keys=("text",),
    ),
    "browser_navigate": ToolPresentation(
        tool="browser_navigate", title="浏览器导航", summary="{{url}}", summary_keys=("url",),
    ),
    "delegate_task": ToolPresentation(
        tool="delegate_task", title="委派子任务", summary="{{goal}}",
        summary_keys=("goal", "prompt"),
    ),
    "present": ToolPresentation(tool="present", title="交付文件", summary="{{path}}"),
}

_LOCK = threading.RLock()
_PRESENTATIONS: dict[str, ToolPresentation] = dict(DEFAULT_TOOL_PRESENTATIONS)


def register_tool_presentation(presentation: ToolPresentation) -> Any:
    """Register or replace one tool's presentation; returns an idempotent disposer."""
    if not isinstance(presentation, ToolPresentation):
        raise TypeError("presentation must be a ToolPresentation")
    with _LOCK:
        previous = _PRESENTATIONS.get(presentation.tool)
        _PRESENTATIONS[presentation.tool] = presentation
    disposed = False

    def dispose() -> None:
        nonlocal disposed
        if disposed:
            return
        disposed = True
        with _LOCK:
            if _PRESENTATIONS.get(presentation.tool) is presentation:
                if previous is None:
                    _PRESENTATIONS.pop(presentation.tool, None)
                else:
                    _PRESENTATIONS[presentation.tool] = previous

    return dispose


def presentation_for(tool_name: str) -> ToolPresentation:
    with _LOCK:
        found = _PRESENTATIONS.get(str(tool_name))
    return found or ToolPresentation(tool=str(tool_name or "tool"))


def tool_title(tool_name: str, arguments: Any = None) -> str:
    return presentation_for(tool_name).title_for(arguments)


def tool_summary(tool_name: str, arguments: Any = None, result: Any = None) -> str:
    presentation = presentation_for(tool_name)
    summary = presentation.summary_for(arguments)
    result_text = _result_summary(result) if result is not None else ""
    if summary and result_text:
        return f"{summary} · {result_text}"
    return summary or result_text


def present_tool_call(
    tool_name: str, arguments: Any = None, result: Any = None, *,
    max_result_length: int = 240,
) -> dict[str, Any]:
    """The single display payload every surface renders."""
    display_args = redact_arguments(arguments, tool_name=str(tool_name))
    presentation = presentation_for(tool_name)
    title = presentation.title_for(display_args)
    summary = presentation.summary_for(display_args)
    payload: dict[str, Any] = {
        "tool": str(tool_name),
        "title": title,
        "summary": summary,
        "arguments": display_args,
    }
    if result is not None:
        payload["result"] = {
            "kind": classify_result(result),
            "summary": _result_summary(result, max_length=max_result_length),
        }
    return payload


__all__ = [
    "DEFAULT_TOOL_PRESENTATIONS",
    "REDACTED",
    "SENSITIVE_KEY_HINTS",
    "ToolPresentation",
    "classify_result",
    "is_sensitive_key",
    "present_tool_call",
    "presentation_for",
    "redact_arguments",
    "register_tool_presentation",
    "tool_summary",
    "tool_title",
]
