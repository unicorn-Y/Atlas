"""Render Atlas orchestrator events as a compact terminal turn.

Consumes the same event dictionaries :meth:`AgentOrchestrator.run` yields
(``chunk`` / ``tool_call`` / ``tool_result`` / ``approval_required`` /
``run_usage`` / ``error`` / ``done`` / ``cancelled`` plus the recovery,
planning and compaction notices) and writes streaming assistant text, one-line
tool activity, approval decisions and a usage footer.

Approvals go through :class:`ApprovalBroker`, which accepts an injected async
handler and de-duplicates the two delivery paths Atlas uses (the queued
``approval_required`` event and the ``approval_callback`` the orchestrator
awaits), so the user is asked once per tool call.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from atlas.tui.render import StreamWriter

__all__ = [
    "ApprovalBroker",
    "ApprovalRequest",
    "EventStreamRenderer",
    "ToolDisplay",
    "TranscriptViews",
    "TurnState",
    "UsageTotals",
]

ApprovalHandler = Callable[["ApprovalRequest"], Awaitable[str]]
ApprovalCallback = Callable[[str, str, dict[str, Any]], Awaitable[str]]

_STATUS_LABELS = {
    "reasoning": "思考中",
    "waiting": "等待模型",
    "retrying": "重试中",
    "cancelling": "正在停止",
}
_SECRET_HINTS = ("api_key", "apikey", "password", "secret", "token", "credential")
_APPROVAL_PROMPT = "[approval] 需要确认：{name}{risk}{operation}"
_APPROVAL_ALLOW = "  -> 已允许"
_APPROVAL_ALLOW_SESSION = "  -> 已允许（本会话）"
_APPROVAL_DENY = "  -> 已拒绝"
_TOOL_LINE = "[tool] {name}{args}"
_TOOL_OK = "[ok] {name}{elapsed}"
_TOOL_FAIL = "[fail] {name}{elapsed}: {detail}"
_ERROR_LINE = "错误：{detail}"
_CANCELLED_LINE = "已停止（会话已保留）"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """One tool-call approval question."""

    event_id: str
    tool_name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    risk: str = ""
    operation: str = ""
    source: str = ""


@dataclass(slots=True)
class ToolDisplay:
    """A tool invocation and its result, for the compact transcript."""

    call_id: str
    name: str
    arguments: str
    started_at: float
    finished_at: float | None = None
    is_error: bool = False
    result_excerpt: str = ""

    @property
    def elapsed(self) -> float | None:
        """Seconds between call and result, when known."""
        if self.finished_at is None:
            return None
        return max(0.0, self.finished_at - self.started_at)


@dataclass(slots=True)
class UsageTotals:
    """Accumulated usage for one turn."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    context_tokens: int | None = None
    context_limit: int | None = None
    model: str | None = None
    request_count: int = 0

    def merge(self, usage: Mapping[str, Any]) -> None:
        """Fold one ``run_usage`` payload into the totals."""
        self.input_tokens += _as_int(usage.get("input_tokens")) or 0
        self.output_tokens += _as_int(usage.get("output_tokens")) or 0
        self.cached_input_tokens += _as_int(usage.get("cached_input_tokens")) or 0
        self.request_count += _as_int(usage.get("request_count")) or 1
        context_tokens = _as_int(usage.get("context_tokens"))
        if context_tokens is not None:
            self.context_tokens = context_tokens
        context_limit = _as_int(usage.get("context_limit"))
        if context_limit is not None:
            self.context_limit = context_limit
        model = usage.get("model")
        if isinstance(model, str) and model:
            self.model = model

    def footer(self, *, status: str, elapsed: float, tools: int = 0) -> str:
        """Render ``model · ↑in ↓out · context · tools · duration``."""
        label = {
            "done": "完成",
            "error": "出错",
            "cancelled": "已停止",
        }.get(status, "完成")
        pieces = [label]
        if self.model:
            pieces.append(self.model)
        pieces.append(f"↑{self.input_tokens} ↓{self.output_tokens} tokens")
        if self.context_tokens is not None:
            window = f"{self.context_tokens}"
            if self.context_limit:
                window += f"/{self.context_limit}"
            pieces.append(f"上下文 {window}")
        if tools:
            pieces.append(f"{tools} 次工具")
        pieces.append(f"{elapsed:.1f}s")
        return " · ".join(pieces)


@dataclass(slots=True)
class TurnState:
    """Mutable state of the turn currently being rendered."""

    status: str = "idle"
    assistant_text: str = ""
    model: str | None = None
    title: str | None = None
    tool_calls: list[ToolDisplay] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    approvals: list[tuple[ApprovalRequest, str]] = field(default_factory=list)
    usage: UsageTotals = field(default_factory=UsageTotals)
    started_at: float = 0.0
    ended_at: float | None = None

    @property
    def running(self) -> bool:
        """Whether a turn is in progress."""
        return self.status == "running"

    @property
    def elapsed(self) -> float:
        """Seconds since the turn started (frozen once finished)."""
        if self.started_at <= 0:
            return 0.0
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def begin(self, model: str | None = None) -> None:
        """Reset every per-turn field and start the clock."""
        self.status = "running"
        self.assistant_text = ""
        self.model = model
        self.title = None
        self.tool_calls = []
        self.errors = []
        self.approvals = []
        self.usage = UsageTotals()
        self.started_at = time.monotonic()
        self.ended_at = None


@dataclass(slots=True)
class TranscriptViews:
    """Independent in-memory transcripts for the main run and its subagents.

    Switching the selected view only changes ``active_id``; buffers are never
    drained or cleared, so callers can move between live subagent streams and
    return to the main transcript without losing text.
    """

    main_id: str = "main"
    active_id: str = "main"
    buffers: dict[str, str] = field(default_factory=lambda: {"main": ""})
    labels: dict[str, str] = field(default_factory=lambda: {"main": "主会话"})
    statuses: dict[str, str] = field(default_factory=lambda: {"main": "running"})

    @property
    def active_text(self) -> str:
        return self.buffers.get(self.active_id, "")

    @property
    def view_ids(self) -> tuple[str, ...]:
        return (self.main_id, *(key for key in self.buffers if key != self.main_id))

    def select_view(self, view_id: str) -> bool:
        """Select a retained view; return False when the ID is unknown."""
        if view_id not in self.buffers:
            return False
        self.active_id = view_id
        return True

    def append(self, text: str, *, view_id: str | None = None, label: str | None = None) -> None:
        if not text:
            return
        key = str(view_id or self.main_id)
        self.buffers.setdefault(key, "")
        self.labels.setdefault(key, str(label or key))
        self.statuses.setdefault(key, "running")
        self.buffers[key] += text

    def finish(self, view_id: str, status: str = "completed") -> None:
        key = str(view_id)
        if key in self.buffers:
            self.statuses[key] = status


class ApprovalBroker:
    """De-duplicating bridge between approval events and the user handler.

    Without a handler every request fails closed (``deny``).  With one, the
    handler is awaited once per ``event_id`` even when the orchestrator's
    callback and the queued event both ask for the same tool call.
    """

    def __init__(self, handler: ApprovalHandler | None = None) -> None:
        self._handler = handler
        self._futures: dict[str, asyncio.Future[str]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._decided: dict[str, str] = {}

    @property
    def has_handler(self) -> bool:
        """Whether user interaction is available."""
        return self._handler is not None

    async def decide(self, request: ApprovalRequest) -> str:
        """Return ``allow``/``allow_session``/``deny`` for ``request``."""
        if self._handler is None:
            return "deny"
        key = request.event_id or f"{request.tool_name}:{request.arguments!r}"
        decided = self._decided.get(key)
        if decided is not None:
            return decided
        future = self._futures.get(key)
        if future is None or future.done():
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            self._futures[key] = future
            task = loop.create_task(self._ask(key, request, future))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(future)

    async def orchestrator_callback(
        self, event_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> str:
        """Adapter matching ``AgentOrchestrator.run(approval_callback=...)``."""
        request = ApprovalRequest(
            event_id=str(event_id),
            tool_name=str(tool_name),
            arguments=dict(arguments or {}),
            source="callback",
        )
        decision = await self.decide(request)
        return "allow" if decision.startswith("allow") else "deny"

    def cancel_pending(self) -> None:
        """Resolve every in-flight prompt as denied and drop its handler task."""
        for future in list(self._futures.values()):
            if not future.done():
                future.set_result("deny")
        self._futures.clear()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    async def _ask(
        self, key: str, request: ApprovalRequest, future: asyncio.Future[str]
    ) -> None:
        try:
            raw = await self._handler(request) if self._handler is not None else "deny"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a broken handler must fail closed
            raw = f"deny:{type(exc).__name__}"
        decision = _normalize_decision(raw)
        if not future.done():
            future.set_result(decision)
        self._decided[key] = decision
        if len(self._decided) > 64:
            for stale in list(self._decided)[:-64]:
                del self._decided[stale]
        self._futures.pop(key, None)


class EventStreamRenderer:
    """Consume orchestrator events and write the visible turn transcript."""

    def __init__(
        self,
        writer: StreamWriter,
        *,
        approval_broker: ApprovalBroker | None = None,
        show_usage: bool = True,
        show_tools: bool = True,
        show_notices: bool = True,
    ) -> None:
        self.writer = writer
        self.approval_broker = approval_broker or ApprovalBroker()
        self.show_usage = show_usage
        self.show_tools = show_tools
        self.show_notices = show_notices
        self.state = TurnState()
        self._tools: dict[str, ToolDisplay] = {}
        self._last_status: str | None = None
        self._footer_printed = False
        self._cancelled_reported = False
        self.transcripts = TranscriptViews()

    # -- public API ---------------------------------------------------------

    def begin_turn(self, model: str | None = None) -> None:
        """Start a new turn with fresh state."""
        self.state.begin(model)
        self._tools.clear()
        self._last_status = None
        self._footer_printed = False
        self._cancelled_reported = False

    async def handle(self, event: Mapping[str, Any]) -> None:
        """Render one orchestrator event."""
        event_type = str(event.get("type") or "")
        self._capture_transcript(event, event_type)
        if event_type in {"subagent.started", "subagent.completed", "subagent.failed", "subagent.cancelled"}:
            self._on_subagent_lifecycle(event, event_type)
            return
        if event_type == "chunk":
            self._on_chunk(event)
        elif event_type == "tool_call":
            self._on_tool_call(event)
        elif event_type == "tool_result":
            self._on_tool_result(event)
        elif event_type in {"approval_required", "approval.required"}:
            await self._on_approval(event)
        elif event_type == "approval_responded":
            self._on_approval_responded(event)
        elif event_type == "run_usage":
            self._on_usage(event)
        elif event_type == "run_status":
            self._on_status(event)
        elif event_type == "error":
            self._on_error(event)
        elif event_type == "cancelled":
            self.mark_cancelled()
        elif event_type == "done":
            self._on_done(event)
        elif event_type == "session.title":
            self._on_title(event)
        elif event_type == "run.recovery.notice":
            self._on_notice(event)
        elif event_type in {"context.compacted.in_place", "context.compacted.phase_boundary"}:
            self._on_compaction(event)
        elif event_type == "plan_updated":
            self._notice("· 计划已更新")
        elif event_type == "run_verify_nudge":
            self._notice("· 代码已变更，正在核对结果")
        elif event_type == "goal_evaluated":
            self._on_goal(event)
        elif event_type == "run_todos":
            self._notice("· 待办已更新")
        elif event_type == "deliverable.presented":
            self._on_deliverable(event)

    async def handle_synthetic_error(self, exc: BaseException) -> None:
        """Render an exception raised outside the event protocol."""
        await self.handle(
            {
                "type": "error",
                "category": "runtime",
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )

    def mark_cancelled(self) -> None:
        """Render the terminal cancelled state (also used by task enforcement)."""
        if self._cancelled_reported:
            return
        self._cancelled_reported = True
        self.writer.ensure_newline()
        self.state.status = "cancelled"
        self.state.ended_at = time.monotonic()
        self.writer.line(self.writer.style(_CANCELLED_LINE, "yellow"))
        if self.show_usage and not self._footer_printed:
            self._print_footer()

    def finish_turn(self) -> None:
        """Close the turn after the event stream ends."""
        self.writer.ensure_newline()
        if self.state.status == "running":
            self.state.status = "error" if self.state.errors else "done"
        if self.state.ended_at is None:
            self.state.ended_at = time.monotonic()
        if self.show_usage and not self._footer_printed:
            self._print_footer()

    # -- event handlers -----------------------------------------------------

    def _on_chunk(self, event: Mapping[str, Any]) -> None:
        content = event.get("content")
        if not isinstance(content, str) or not content:
            return
        self.writer.write(content)
        self.state.assistant_text += content

    def _capture_transcript(self, event: Mapping[str, Any], event_type: str) -> None:
        """Retain text from the main stream and explicitly tagged subagent events."""
        view_id = _subagent_view_id(event)
        if event_type in {"chunk", "message.delta", "text_delta"}:
            content = event.get("content")
            if content is None and isinstance(event.get("data"), Mapping):
                content = event["data"].get("content")
            if isinstance(content, str):
                self.transcripts.append(content, view_id=view_id,
                                        label=str(event.get("subagent_name") or view_id or "主会话"))
        elif view_id and event_type in {"tool_call", "tool_result", "error", "approval_required"}:
            name = str(event.get("name") or event.get("tool_name") or event_type)
            text = str(event.get("content") or event.get("detail") or "")
            line = f"\n[{event_type}] {name}"
            if text:
                line += f": {text}"
            self.transcripts.append(line + "\n", view_id=view_id,
                                    label=str(event.get("subagent_name") or view_id))

    def _on_subagent_lifecycle(self, event: Mapping[str, Any], event_type: str) -> None:
        view_id = _subagent_view_id(event)
        if not view_id:
            return
        status = event_type.rsplit(".", 1)[-1]
        self.transcripts.buffers.setdefault(view_id, "")
        self.transcripts.labels.setdefault(view_id, str(event.get("subagent_name") or view_id))
        self.transcripts.finish(view_id, status)
        if self.show_notices:
            label = self.transcripts.labels[view_id]
            wording = {"completed": "已完成", "failed": "失败", "cancelled": "已取消", "started": "已启动"}.get(status, status)
            self._notice(f"· 子代理 {label} {wording}")
        if status in {"failed", "cancelled", "completed"}:
            return
        self.transcripts.statuses[view_id] = "running"

    def _on_tool_call(self, event: Mapping[str, Any]) -> None:
        if not self.show_tools:
            return
        self.writer.ensure_newline()
        call_id = str(event.get("id") or event.get("tool_call_id") or "")
        name = str(event.get("name") or event.get("tool_name") or "tool")
        args = _format_arguments(event.get("arguments"))
        display = ToolDisplay(
            call_id=call_id,
            name=name,
            arguments=args,
            started_at=time.monotonic(),
        )
        self.state.tool_calls.append(display)
        if call_id:
            self._tools[call_id] = display
        suffix = f" {args}" if args else ""
        self.writer.line(self.writer.dim(_TOOL_LINE.format(name=name, args=suffix)))

    def _on_tool_result(self, event: Mapping[str, Any]) -> None:
        if not self.show_tools:
            return
        self.writer.ensure_newline()
        call_id = str(event.get("id") or event.get("tool_call_id") or "")
        display = self._tools.get(call_id)
        is_error = bool(event.get("is_error"))
        name = str(event.get("name") or (display.name if display else "tool"))
        elapsed = ""
        if display is not None:
            display.finished_at = time.monotonic()
            display.is_error = is_error
            display.result_excerpt = _content_excerpt(event.get("content"))
            elapsed = f" · {(display.elapsed or 0.0):.1f}s"
        if is_error:
            detail = display.result_excerpt if display is not None else ""
            detail = f" {detail}" if detail else ""
            self.writer.line(self.writer.style(_TOOL_FAIL.format(
                name=name, elapsed=elapsed, detail=detail), "red"))
        else:
            self.writer.line(self.writer.dim(_TOOL_OK.format(name=name, elapsed=elapsed)))

    async def _on_approval(self, event: Mapping[str, Any]) -> None:
        self.writer.ensure_newline()
        request = ApprovalRequest(
            event_id=str(event.get("event_id") or event.get("approval_id") or ""),
            tool_name=str(event.get("name") or event.get("tool_name") or "tool"),
            arguments=_mapping(event.get("arguments")),
            risk=str(event.get("risk") or event.get("risk_level") or ""),
            operation=str(event.get("operation") or ""),
            source=str(event.get("approval_source") or "event"),
        )
        risk = f" · {request.risk}" if request.risk else ""
        operation = f" · {request.operation}" if request.operation else ""
        self.writer.line(
            self.writer.style(
                _APPROVAL_PROMPT.format(name=request.tool_name, risk=risk, operation=operation),
                "yellow",
            )
        )
        if not self.approval_broker.has_handler:
            if request.source == "approval_service":
                self.writer.line(
                    self.writer.dim("  -> 等待审批服务处理（可在 Atlas 桌面端确认）")
                )
                self.state.approvals.append((request, "pending"))
                return
            self.writer.line(self.writer.dim(_APPROVAL_DENY + "（未配置审批处理）"))
            self.state.approvals.append((request, "deny"))
            return
        decision = await self.approval_broker.decide(request)
        self.state.approvals.append((request, decision))
        if decision == "allow_session":
            self.writer.line(self.writer.style(_APPROVAL_ALLOW_SESSION, "green"))
        elif decision.startswith("allow"):
            self.writer.line(self.writer.style(_APPROVAL_ALLOW, "green"))
        else:
            self.writer.line(self.writer.style(_APPROVAL_DENY, "red"))

    def _on_approval_responded(self, event: Mapping[str, Any]) -> None:
        self.writer.ensure_newline()
        decision = _normalize_decision(event.get("choice") or event.get("outcome"))
        request = ApprovalRequest(
            event_id=str(event.get("event_id") or event.get("approval_id") or ""),
            tool_name=str(event.get("name") or "tool"),
            source="approval_service",
        )
        self.state.approvals.append((request, decision))
        if decision.startswith("allow"):
            self.writer.line(self.writer.style(_APPROVAL_ALLOW, "green"))
        else:
            self.writer.line(self.writer.style(_APPROVAL_DENY, "red"))

    def _on_usage(self, event: Mapping[str, Any]) -> None:
        usage = event.get("usage")
        if isinstance(usage, Mapping):
            self.state.usage.merge(usage)

    def _on_status(self, event: Mapping[str, Any]) -> None:
        status = str(event.get("status") or "")
        if not status or status == "running":
            return
        label = _STATUS_LABELS.get(status)
        if label is None or self._last_status == status:
            return
        self._last_status = status
        self.writer.ensure_newline()
        self.writer.line(self.writer.dim(f"· {label}"))

    def _on_error(self, event: Mapping[str, Any]) -> None:
        self.writer.ensure_newline()
        detail = str(event.get("detail") or event.get("reason") or "未知错误")
        category = str(event.get("category") or "").strip()
        text = f"{category}: {detail}" if category else detail
        self.state.errors.append(text)
        self.state.status = "error"
        self.state.ended_at = time.monotonic()
        self.writer.line(self.writer.style(_ERROR_LINE.format(detail=text), "red"))

    def _on_done(self, event: Mapping[str, Any]) -> None:
        self.writer.ensure_newline()
        model = event.get("model")
        if isinstance(model, str) and model:
            self.state.model = model
            self.state.usage.model = self.state.usage.model or model
        self.state.status = "done"
        self.state.ended_at = time.monotonic()
        if self.show_usage:
            self._print_footer()

    def _on_title(self, event: Mapping[str, Any]) -> None:
        title = event.get("title")
        if isinstance(title, str) and title.strip():
            self.state.title = title.strip()
            if self.show_notices:
                self._notice(f"· 会话标题：{title.strip()}")

    def _on_notice(self, event: Mapping[str, Any]) -> None:
        data = event.get("data")
        message = data.get("message") if isinstance(data, Mapping) else None
        if not isinstance(message, str) or not message.strip():
            return
        if self.show_notices:
            self._notice(f"· {_clip(message.strip(), 220)}")

    def _on_compaction(self, event: Mapping[str, Any]) -> None:
        data = event.get("data")
        before = _as_int(data.get("tokens_before")) if isinstance(data, Mapping) else None
        after = _as_int(data.get("tokens_after")) if isinstance(data, Mapping) else None
        if before is not None and after is not None:
            self._notice(f"· 上下文已压缩：{before} -> {after} tokens")
        else:
            self._notice("· 上下文已压缩")

    def _on_goal(self, event: Mapping[str, Any]) -> None:
        evaluation = event.get("evaluation")
        verdict = ""
        if isinstance(evaluation, Mapping):
            verdict = str(evaluation.get("verdict") or evaluation.get("decision") or "")
        suffix = f"：{verdict}" if verdict else ""
        self._notice(f"· 目标评估{suffix}")

    def _on_deliverable(self, event: Mapping[str, Any]) -> None:
        path = event.get("path") or event.get("name") or ""
        suffix = f"：{path}" if path else ""
        self._notice(f"· 交付物{suffix}")

    def _notice(self, text: str) -> None:
        if not self.show_notices:
            return
        self.writer.ensure_newline()
        self.writer.line(self.writer.dim(text))

    def _print_footer(self) -> None:
        status = self.state.status if self.state.status != "running" else "done"
        footer = self.state.usage.footer(
            status=status,
            elapsed=self.state.elapsed,
            tools=len(self.state.tool_calls),
        )
        self.writer.line(self.writer.dim(footer))
        self._footer_printed = True


# -- helpers ----------------------------------------------------------------


def _normalize_decision(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"allow_session", "allow-session", "allowed_session"}:
        return "allow_session"
    if text in {"allow", "allowed", "allowed-once", "allowed_once", "yes", "y", "approve"}:
        return "allow"
    return "deny"


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _subagent_view_id(event: Mapping[str, Any]) -> str | None:
    """Extract a stable child-agent identifier from normalized event shapes."""
    child_event = str(event.get("type") or "").startswith("subagent.")
    for key in ("subagent_id", "agent_id", "child_session_id"):
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    if child_event or event.get("is_subagent") is True:
        value = event.get("session_id")
        if value is not None and str(value).strip():
            return str(value).strip()
    data = event.get("data")
    if isinstance(data, Mapping):
        for key in ("subagent_id", "agent_id", "child_session_id"):
            value = data.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        if child_event or event.get("is_subagent") is True:
            value = data.get("session_id")
            if value is not None and str(value).strip():
                return str(value).strip()
    return None


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _format_arguments(arguments: Any) -> str:
    if not isinstance(arguments, Mapping) or not arguments:
        return ""
    parts: list[str] = []
    for key, value in arguments.items():
        name = str(key)
        if name.startswith("_approval_") or any(hint in name.lower() for hint in _SECRET_HINTS):
            rendered = "***"
        else:
            rendered = str(value).replace("\n", " ")
            rendered = _clip(rendered, 36)
        parts.append(f"{name}={rendered}")
        if len(parts) >= 3:
            break
    return _clip(", ".join(parts), 80)


def _content_excerpt(content: Any) -> str:
    if isinstance(content, str):
        return _clip(content.replace("\n", " ").strip(), 120)
    if isinstance(content, list):
        texts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, Mapping) and item.get("text")
        ]
        if texts:
            return _clip(" ".join(texts).replace("\n", " ").strip(), 120)
    return ""
