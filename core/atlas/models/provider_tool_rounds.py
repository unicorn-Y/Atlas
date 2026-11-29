"""Provider-executed builtin tool rounds (SUP-G04).

Some model providers execute builtin tools (Anthropic ``server_tool_use`` /
``web_search_tool_result``, Responses ``web_search_call``, GLM ``webReader`` …)
*inside* the model turn.  Those calls never reach Atlas's local
:class:`~atlas.engine.kernel.tools.ToolScheduler`: the provider returns the
call and its result in the same response stream.  The transcript still needs a
faithful, ordered record so the UI can render a card and a cold replay can
reconstruct it.

This module owns that record:

* :class:`ProviderToolRound` — one round with ``round_id``, ``provider``,
  ``tool``, ``status`` (``scheduled`` → ``started`` → ``result`` /
  ``interrupted``), ``providerExecuted`` metadata, bounded args/result
  summaries, insertion order and usage.
* :class:`ProviderToolRoundTracker` — observes normalized provider-tool
  events and emits ordered state transitions.  A round is emitted in card
  order even when the provider only reports a completed result.
* :func:`ordered_round_parts` / :func:`rounds_from_session_events` — cold
  replay: merge persisted part snapshots and return one ordered block per
  round.
* :func:`provider_tool_events_from_chunk` — recognize provider-executed tool
  blocks in a normalized model-stream chunk.  Ordinary client tool calls
  (``tool_calls`` / ``tool_use``) are deliberately *not* recognized: without an
  explicit provider marker the result is an empty list (safe no-op).

The timeline-facing helpers (:meth:`ProviderToolRound.as_timeline_event`)
produce the kernel's existing ``tool_preparing`` / ``tool_call`` /
``tool_result`` events, so the current frontend renders provider rounds with
the same Step cards and no App.tsx change.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

STATUS_SCHEDULED = "scheduled"
STATUS_STARTED = "started"
STATUS_RESULT = "result"
STATUS_INTERRUPTED = "interrupted"

TERMINAL_STATUSES = frozenset({STATUS_RESULT, STATUS_INTERRUPTED})

PART_TYPE = "provider_tool_round"
SESSION_EVENT_TYPE = "provider_tool_round"

#: Named card titles for provider builtin tools. GLM's Anthropic-compatible
#: gateway returns ``analyze_image``/``webReader`` calls whose result block has
#: no ``name``; the pair map below keeps the card named instead of falling back
#: to a generic ``server_tool_use``.
PROVIDER_TOOL_DISPLAY_NAMES: dict[str, str] = {
    "analyze_image": "图像分析",
    "analyzeimage": "图像分析",
    "webreader": "网页阅读",
    "web_reader": "网页阅读",
    "web_search": "网页搜索",
    "websearch": "网页搜索",
    "web_fetch": "网页抓取",
    "code_execution": "代码执行",
    "mcp_tool_use": "MCP 工具",
    "server_tool_use": "服务端工具",
}

_GLM_TOOL_ALIASES = {
    "webreader": "webReader",
    "web-reader": "webReader",
    "web_reader": "webReader",
    "analyzeimage": "analyze_image",
    "analyze-image": "analyze_image",
}


def canonical_provider_tool_name(name: Any, block_type: Any = "") -> str:
    """Provider builtin tool name with a named-card fallback.

    A real provider name wins. Only when the block carries no name (or repeats
    its block type) do we use the block type, and GLM spellings are normalized
    so ``webreader`` and ``webReader`` address the same card.
    """
    raw = str(name or "").strip()
    key = raw.lower()
    if key in _GLM_TOOL_ALIASES:
        return _GLM_TOOL_ALIASES[key]
    kind = str(block_type or "").strip()
    if not raw or raw == kind:
        return "provider_tool" if not kind else kind
    return raw


def provider_tool_display_name(name: Any) -> str:
    """Human-readable card title for a provider builtin tool."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    return PROVIDER_TOOL_DISPLAY_NAMES.get(raw.lower(), raw)

EVENT_SCHEDULED = "provider_tool_round_scheduled"
EVENT_STARTED = "provider_tool_round_started"
EVENT_RESULT = "provider_tool_round_result"
EVENT_INTERRUPTED = "provider_tool_round_interrupted"

_EVENT_TYPES = {
    STATUS_SCHEDULED: EVENT_SCHEDULED,
    STATUS_STARTED: EVENT_STARTED,
    STATUS_RESULT: EVENT_RESULT,
    STATUS_INTERRUPTED: EVENT_INTERRUPTED,
}

#: Anthropic/Claude-Code style provider-executed tool blocks.
PROVIDER_TOOL_CALL_BLOCK_TYPES = frozenset({"server_tool_use", "mcp_tool_use"})
PROVIDER_TOOL_RESULT_BLOCK_TYPES = frozenset({
    "web_search_tool_result", "mcp_tool_result", "server_tool_result",
    "web_search_result", "provider_tool_result",
})
#: Responses API provider-executed item types.
PROVIDER_TOOL_ITEM_TYPES = frozenset({
    "web_search_call", "file_search_call", "computer_call", "code_interpreter_call",
    "image_generation_call", "mcp_call",
})

_STATUS_ALIASES = {
    "scheduled": STATUS_SCHEDULED,
    "queued": STATUS_SCHEDULED,
    "pending": STATUS_SCHEDULED,
    "announced": STATUS_SCHEDULED,
    "started": STATUS_STARTED,
    "start": STATUS_STARTED,
    "running": STATUS_STARTED,
    "in_progress": STATUS_STARTED,
    "searching": STATUS_STARTED,
    "generating": STATUS_STARTED,
    "result": STATUS_RESULT,
    "completed": STATUS_RESULT,
    "complete": STATUS_RESULT,
    "done": STATUS_RESULT,
    "success": STATUS_RESULT,
    "succeeded": STATUS_RESULT,
    "failed": STATUS_RESULT,
    "error": STATUS_RESULT,
    "interrupted": STATUS_INTERRUPTED,
    "cancelled": STATUS_INTERRUPTED,
    "canceled": STATUS_INTERRUPTED,
    "aborted": STATUS_INTERRUPTED,
}


def _field(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _bounded_text(value: Any, limit: int = 800) -> str:
    """Stable, single-line, size-bounded summary suitable for a persisted part."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list, tuple)):
        try:
            text = json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)
        except (TypeError, ValueError, RuntimeError):
            text = str(value)
    else:
        text = str(value)
    text = " ".join(text.split())
    return text[:limit]


def _usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, (str, int, float, bool)) or item is None:
            result[str(key)] = item
    return result


def _result_is_error(value: Any) -> bool:
    if isinstance(value, Mapping):
        block_type = str(value.get("type") or "")
        if block_type.endswith("_error") or block_type in {"error", "tool_error"}:
            return True
        if value.get("is_error") is True or value.get("error"):
            return True
        content = value.get("content")
        if isinstance(content, Mapping) and str(content.get("type") or "").endswith("_error"):
            return True
    return False


@dataclass(slots=True)
class ProviderToolRound:
    """One provider-executed builtin tool call and its state."""

    round_id: str
    provider: str
    tool: str
    status: str = STATUS_SCHEDULED
    provider_executed: bool = True
    args_summary: str = ""
    result_summary: str = ""
    order: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    #: The provider's own block/item id (``srvtoolu_…``, ``ws_…`` …).
    provider_tool_id: str = ""
    #: Human-readable card title (GLM ``analyze_image``/``webReader``).
    display_name: str = ""
    is_error: bool = False
    reason: str = ""
    attempt_id: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def as_part(self) -> dict[str, Any]:
        """Durable part snapshot with the required ``providerExecuted`` metadata."""
        return {
            "type": PART_TYPE,
            "round_id": self.round_id,
            "provider": self.provider,
            "tool": self.tool,
            "status": self.status,
            "providerExecuted": True,
            "provider_executed": True,
            "args": self.args_summary,
            "result": self.result_summary,
            "args_summary": self.args_summary,
            "result_summary": self.result_summary,
            "order": int(self.order),
            "usage": dict(self.usage),
            "provider_tool_id": self.provider_tool_id,
            "display_name": self.display_name or provider_tool_display_name(self.tool),
            "card_title": self.display_name or provider_tool_display_name(self.tool),
            "is_error": bool(self.is_error),
            "reason": self.reason,
            "attempt_id": self.attempt_id,
        }

    def as_dict(self) -> dict[str, Any]:
        """Alias used by persistence and tests."""
        return self.as_part()

    def as_event(self) -> dict[str, Any]:
        """Canonical kernel event for this round state."""
        part = self.as_part()
        return {
            "type": _EVENT_TYPES.get(self.status, EVENT_RESULT),
            "round_id": self.round_id,
            "provider": self.provider,
            "tool": self.tool,
            "display_name": self.display_name or provider_tool_display_name(self.tool),
            "status": self.status,
            "providerExecuted": True,
            "provider_executed": True,
            "order": int(self.order),
            "usage": dict(self.usage),
            "round": part,
        }

    def as_timeline_event(self) -> dict[str, Any]:
        """Existing timeline-compatible event (renders without frontend change)."""
        part = self.as_part()
        if self.status == STATUS_SCHEDULED:
            return {
                "type": "tool_preparing",
                "index": int(self.order),
                "attempt": 1,
                "attempt_id": self.attempt_id,
                "call_id": self.round_id,
                "name": self.tool,
                "display_name": self.display_name or provider_tool_display_name(self.tool),
                "chars": len(self.args_summary),
                "preview": self.args_summary[-200:],
                "provider_executed": True,
                "provider": self.provider,
                "provider_tool_round": part,
            }
        if self.status == STATUS_STARTED:
            arguments: dict[str, Any] = {
                "provider": self.provider,
                "provider_executed": True,
            }
            if self.args_summary:
                arguments["input"] = self.args_summary
            return {
                "type": "tool_call",
                "id": self.round_id,
                "name": self.tool,
                "display_name": self.display_name or provider_tool_display_name(self.tool),
                "arguments": arguments,
                "provider_executed": True,
                "provider": self.provider,
                "provider_tool_round": part,
            }
        # Result and interrupted both settle the Step card.  ``execution.state``
        # is the existing field the timeline reads to paint completed/cancelled.
        state = "cancelled" if self.status == STATUS_INTERRUPTED else (
            "failed" if self.is_error else "completed"
        )
        text = self.result_summary
        if not text:
            text = "provider tool round interrupted" if self.status == STATUS_INTERRUPTED else ""
        return {
            "type": "tool_result",
            "id": self.round_id,
            "name": self.tool,
                "display_name": self.display_name or provider_tool_display_name(self.tool),
            "content": [{"type": "text", "text": text}],
            "is_error": bool(self.is_error or self.status == STATUS_INTERRUPTED),
            "data": {
                "state": state,
                "duration_ms": 0,
                "provider_executed": True,
                "providerExecuted": True,
                "provider": self.provider,
                "provider_tool_status": self.status,
                "usage": dict(self.usage),
            },
            "provider_executed": True,
            "provider": self.provider,
            "provider_tool_round": part,
        }


@dataclass(slots=True)
class ProviderToolRoundTransition:
    """One observed state change, carrying the full round snapshot."""

    round: ProviderToolRound
    previous_status: str | None = None

    @property
    def status(self) -> str:
        return self.round.status

    def as_event(self) -> dict[str, Any]:
        event = self.round.as_event()
        event["previous_status"] = self.previous_status
        return event


class ProviderToolRoundTracker:
    """Ordered state machine for provider-executed tool rounds.

    One tracker is normally created per model attempt.  Provider event ids are
    namespaced with ``id_namespace`` so two retries that reuse the same
    provider-local id cannot collapse into one persisted round.
    """

    def __init__(
        self,
        *,
        provider: str = "",
        attempt_id: str = "",
        id_namespace: str = "",
    ) -> None:
        self.provider = str(provider or "")
        self.attempt_id = str(attempt_id or "")
        self.id_namespace = str(id_namespace or "")
        self._rounds: dict[str, ProviderToolRound] = {}
        self._order: list[str] = []
        self._next_order = 0
        self._anonymous = 0

    def __len__(self) -> int:
        return len(self._order)

    def has_open_rounds(self) -> bool:
        return any(not self._rounds[round_id].terminal for round_id in self._order)

    def get(self, round_id: str) -> ProviderToolRound | None:
        return self._rounds.get(str(round_id or ""))

    def rounds(self) -> list[ProviderToolRound]:
        return [self._rounds[round_id] for round_id in self._order]

    def parts(self) -> list[dict[str, Any]]:
        return [round_.as_part() for round_ in self.rounds()]

    def _key(self, event: Mapping[str, Any]) -> str:
        raw = str(
            event.get("round_id")
            or event.get("id")
            or event.get("tool_use_id")
            or event.get("call_id")
            or ""
        ).strip()
        if not raw:
            self._anonymous += 1
            raw = f"round-{self._anonymous}"
        return f"{self.id_namespace}{raw}" if self.id_namespace else raw

    def _new_round(self, key: str, event: Mapping[str, Any]) -> ProviderToolRound:
        raw_id = str(
            event.get("round_id")
            or event.get("id")
            or event.get("tool_use_id")
            or event.get("call_id")
            or ""
        ).strip()
        tool = canonical_provider_tool_name(
            event.get("tool") or event.get("name"), event.get("block_type"),
        )
        round_ = ProviderToolRound(
            round_id=key,
            provider=str(event.get("provider") or self.provider or ""),
            tool=tool,
            status=STATUS_SCHEDULED,
            args_summary=_bounded_text(
                event.get("arguments", event.get("args", event.get("input")))
            ),
            result_summary="",
            order=self._next_order,
            usage=_usage(event.get("usage")),
            provider_tool_id=raw_id,
            display_name=provider_tool_display_name(tool),
            is_error=False,
            attempt_id=self.attempt_id,
        )
        self._next_order += 1
        self._rounds[key] = round_
        self._order.append(key)
        return round_

    @staticmethod
    def _normalized_status(event: Mapping[str, Any]) -> str | None:
        raw = event.get("event", event.get("phase", event.get("status", "")))
        if isinstance(raw, str) and raw.strip().lower() == "delta":
            return "delta"
        normalized = _STATUS_ALIASES.get(str(raw or "").strip().lower())
        return normalized

    def observe(self, event: Mapping[str, Any] | None) -> list[ProviderToolRoundTransition]:
        """Apply one normalized provider event; return ordered transitions.

        Unknown/malformed events are ignored.  Repeated events for a terminal
        round never produce a second result, so a retry/duplicate block cannot
        replay the card twice.
        """
        if not isinstance(event, Mapping):
            return []
        # A provider-executed round without any provider identity is not
        # classifiable as provider-executed; leave it alone (safe no-op).
        if not str(event.get("provider") or self.provider or "").strip():
            return []
        status = self._normalized_status(event)
        if status is None:
            return []
        key = self._key(event)
        round_ = self._rounds.get(key)
        arguments = event.get("arguments", event.get("args", event.get("input")))
        result = event.get("result", event.get("content", event.get("output")))
        usage = _usage(event.get("usage"))

        if status == "delta":
            if round_ is None:
                return []
            if arguments not in (None, ""):
                round_.args_summary = _bounded_text(
                    f"{round_.args_summary}{arguments}" if round_.args_summary else arguments
                )
            if usage:
                round_.usage.update(usage)
            return []

        if status == STATUS_SCHEDULED:
            if round_ is not None:
                if arguments not in (None, ""):
                    round_.args_summary = _bounded_text(arguments)
                return []
            round_ = self._new_round(key, {**event, "arguments": arguments})
            return [ProviderToolRoundTransition(round_, None)]

        if status == STATUS_STARTED:
            transitions: list[ProviderToolRoundTransition] = []
            if round_ is None:
                round_ = self._new_round(key, {**event, "arguments": arguments})
                transitions.append(ProviderToolRoundTransition(round_, None))
            previous = round_.status
            if round_.terminal:
                return transitions
            if arguments not in (None, ""):
                round_.args_summary = _bounded_text(arguments)
            if usage:
                round_.usage.update(usage)
            if previous != STATUS_STARTED:
                round_.status = STATUS_STARTED
                transitions.append(ProviderToolRoundTransition(round_, previous))
            return transitions

        if status == STATUS_RESULT:
            transitions = []
            if round_ is None:
                round_ = self._new_round(key, {**event, "arguments": arguments})
                transitions.append(ProviderToolRoundTransition(round_, None))
            if round_.terminal:
                return transitions
            previous = round_.status
            if previous == STATUS_SCHEDULED:
                round_.status = STATUS_STARTED
                transitions.append(ProviderToolRoundTransition(round_, previous))
                previous = STATUS_STARTED
            if arguments not in (None, ""):
                round_.args_summary = _bounded_text(arguments)
            if result is not None:
                round_.result_summary = _bounded_text(result)
            round_.is_error = bool(event.get("is_error")) or _result_is_error(result)
            if usage:
                round_.usage.update(usage)
            round_.status = STATUS_RESULT
            transitions.append(ProviderToolRoundTransition(round_, previous))
            return transitions

        # STATUS_INTERRUPTED
        transitions = []
        if round_ is None:
            round_ = self._new_round(key, {**event, "arguments": arguments})
            transitions.append(ProviderToolRoundTransition(round_, None))
        if round_.terminal:
            return transitions
        previous = round_.status
        round_.status = STATUS_INTERRUPTED
        round_.is_error = True
        round_.reason = str(event.get("reason") or "interrupted")
        if result is not None and not round_.result_summary:
            round_.result_summary = _bounded_text(result)
        if not round_.result_summary:
            round_.result_summary = round_.reason
        transitions.append(ProviderToolRoundTransition(round_, previous))
        return transitions

    def settle_interrupted(self, reason: str = "cancelled") -> list[ProviderToolRoundTransition]:
        """Settle every non-terminal round once; never emits a duplicate."""
        transitions: list[ProviderToolRoundTransition] = []
        for round_id in self._order:
            round_ = self._rounds[round_id]
            if round_.terminal:
                continue
            previous = round_.status
            round_.status = STATUS_INTERRUPTED
            round_.is_error = True
            round_.reason = str(reason or "cancelled")
            if not round_.result_summary:
                round_.result_summary = round_.reason
            transitions.append(ProviderToolRoundTransition(round_, previous))
        return transitions


class ProviderStreamDeduper:
    """Buffer streamed text until a provider tool round confirms or clears it.

    ZCode's stream path holds SSE text frames while a provider-executed tool
    call is still unconfirmed, then releases them (or drops the rendered copy)
    once the tool block arrives. Atlas streams text immediately, so GLM
    ``webReader``/``analyze_image`` users saw the call header and the result
    summary twice — once as markdown and once as the tool card.

    The deduper is deliberately fail-open:

    * only text beginning with ``**`` is buffered; normal answers pass straight
      through;
    * a buffer longer than :attr:`buffer_chars`, a text block boundary, or the
      end of the stream always flushes it unchanged;
    * the only drop is a confirmed structural duplicate (a call-event while the
      buffer is the provider's rendered call header, or a result-event while the
      buffer is that call's ``**Output:**`` summary).

    It returns text pieces plus a ``suppressed`` flag for provider events, so
    the caller keeps owning provider-event framing.
    """

    buffer_chars = 4096

    def __init__(self, provider: str = "") -> None:
        self.provider = str(provider or "")
        self._pending: str = ""
        self._dropping: bool = False
        #: A rendered-looking text block ended before its tool round arrived;
        #: keep the buffer until the next event confirms or clears it.
        self._boundary_pending: bool = False

    @staticmethod
    def _maybe_rendered(text: str) -> bool:
        trimmed = text.lstrip()
        if not trimmed.startswith("**"):
            return False
        for marker in (_RENDERED_CALL_PREFIX, _RENDERED_SUMMARY_PREFIX):
            if marker.startswith(trimmed) or trimmed.startswith(marker):
                return True
        # Still short enough to become one of the markers.
        return len(trimmed) < 24 and "\n" not in trimmed

    def _flush(self) -> list[str]:
        if not self._pending:
            return []
        text = self._pending
        self._pending = ""
        return [text]

    def push_text(self, text: Any) -> list[str]:
        """Feed one text delta; return pieces to emit now (possibly empty)."""
        piece = str(text or "")
        if not piece:
            return []
        if self._dropping:
            return []
        released: list[str] = []
        if self._boundary_pending:
            # A new text block started before the previous block's rendered
            # copy was confirmed: it was a normal answer, release it.
            self._boundary_pending = False
            released = self._flush()
        self._pending += piece
        if len(self._pending) >= self.buffer_chars or not self._maybe_rendered(self._pending):
            released.extend(self._flush())
        return released

    def _event_kind(self, event: Mapping[str, Any]) -> str:
        block_type = str(event.get("block_type") or "")
        phase = str(event.get("event") or event.get("status") or "").strip().lower()
        if block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES and phase in {
            "scheduled", "started", "delta", "",
        }:
            return "call" if phase in {"scheduled", "started"} else "delta"
        if block_type in PROVIDER_TOOL_RESULT_BLOCK_TYPES or phase == "result":
            return "result"
        return ""

    def observe_provider_event(
        self, event: Mapping[str, Any] | None,
    ) -> tuple[list[str], bool]:
        """Confirm/drop buffered text for one provider-tool event.

        Returns ``(text_pieces, suppressed)``. When ``suppressed`` is true the
        caller still emits the provider event itself; the rendered text copy is
        gone.
        """
        if not isinstance(event, Mapping):
            return [], False
        kind = self._event_kind(event)
        if kind == "delta":
            return [], False
        if kind == "call":
            self._boundary_pending = False
            if self._pending.lstrip().startswith(_RENDERED_CALL_PREFIX):
                self._pending = ""
                self._dropping = True
                return [], True
            return self._flush(), False
        if kind == "result":
            self._boundary_pending = False
            tool = canonical_provider_tool_name(
                event.get("name") or event.get("tool"), event.get("block_type"),
            )
            if _rendered_summary_match(self._pending, tool):
                self._pending = ""
                return [], True
            return self._flush(), False
        return [], False

    def text_boundary(self) -> list[str]:
        """A provider text block ended; hold rendered-looking text for confirmation."""
        self._dropping = False
        if self._pending and self._maybe_rendered(self._pending):
            self._boundary_pending = True
            return []
        return self._flush()

    def release_unconfirmed(self) -> list[str]:
        """An unrelated block started: the held text was not a tool copy."""
        self._boundary_pending = False
        return self._flush()

    def finish(self) -> list[str]:
        """Stream finished: never leave buffered text behind."""
        self._dropping = False
        self._boundary_pending = False
        return self._flush()


def timeline_event_for_part(part: Mapping[str, Any]) -> dict[str, Any] | None:
    """Rebuild the existing timeline event from a persisted part (cold replay)."""
    if not isinstance(part, Mapping):
        return None
    round_ = ProviderToolRound(
        round_id=str(part.get("round_id") or ""),
        provider=str(part.get("provider") or ""),
        tool=str(part.get("tool") or "provider_tool"),
        status=str(part.get("status") or STATUS_RESULT),
        args_summary=str(part.get("args") or ""),
        result_summary=str(part.get("result") or ""),
        order=int(part.get("order") or 0),
        usage=dict(part.get("usage") or {}),
        provider_tool_id=str(part.get("provider_tool_id") or ""),
        is_error=bool(part.get("is_error")),
        reason=str(part.get("reason") or ""),
        attempt_id=str(part.get("attempt_id") or ""),
    )
    return round_.as_timeline_event()


def ordered_round_parts(parts: Iterable[Any]) -> list[dict[str, Any]]:
    """Cold replay: collapse part snapshots into one ordered block per round.

    Persisted streams may contain several snapshots for one round (scheduled,
    started, result).  The later snapshot wins, while the first-seen position
    preserves the provider's round order.  Entries without a ``round_id`` or
    with a different ``type`` are ignored.
    """
    status_rank = {
        STATUS_SCHEDULED: 0,
        STATUS_STARTED: 1,
        STATUS_RESULT: 2,
        STATUS_INTERRUPTED: 2,
    }
    merged: dict[str, dict[str, Any]] = {}
    seen_order: dict[str, int] = {}
    insertion = 0
    for raw in parts or []:
        if not isinstance(raw, Mapping):
            continue
        part = dict(raw)
        part_type = part.get("type")
        if part_type not in (None, "", PART_TYPE):
            continue
        round_id = str(part.get("round_id") or "").strip()
        if not round_id:
            continue
        if round_id in merged:
            current = merged[round_id]
            incoming_status = str(part.get("status") or "")
            current_status = str(current.get("status") or "")
            # A cold replay may receive snapshots out of order.  Never regress
            # a round from result/interrupted back to started/scheduled.
            if status_rank.get(incoming_status, -1) < status_rank.get(current_status, -1):
                continue
            current.update(part)
            current["providerExecuted"] = True
            current["provider_executed"] = True
            continue
        part.setdefault("status", STATUS_RESULT)
        part["providerExecuted"] = True
        part["provider_executed"] = True
        merged[round_id] = part
        seen_order[round_id] = insertion
        insertion += 1

    def sort_key(item: tuple[str, dict[str, Any]]) -> tuple[int, int]:
        round_id, part = item
        try:
            order = int(part.get("order"))
        except (TypeError, ValueError):
            order = seen_order[round_id]
        return order, seen_order[round_id]

    return [part for _, part in sorted(merged.items(), key=sort_key)]


def ordered_block_replay(parts: Iterable[Any]) -> list[dict[str, Any]]:
    """Alias for :func:`ordered_round_parts` matching the upstream replay name."""
    return ordered_round_parts(parts)


def rounds_from_session_events(rows: Iterable[Any]) -> list[dict[str, Any]]:
    """Cold replay a session journal: ``provider_tool_round`` rows → ordered parts."""
    parts: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("event_type") or "") != SESSION_EVENT_TYPE:
            continue
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, Mapping):
            continue
        part = payload.get("part")
        if not isinstance(part, Mapping) and payload.get("type") == PART_TYPE:
            part = payload
        if isinstance(part, Mapping):
            parts.append(dict(part))
    return ordered_round_parts(parts)


def _append_provider_event(
    events: list[dict[str, Any]],
    value: Any,
    *,
    default_event: str = STATUS_STARTED,
    provider: str = "",
) -> None:
    if isinstance(value, (list, tuple)):
        for item in value:
            _append_provider_event(events, item, default_event=default_event, provider=provider)
        return
    if not isinstance(value, Mapping):
        return
    block_type = str(value.get("type") or "")
    if block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES:
        events.append({
            "event": STATUS_STARTED,
            "id": str(value.get("id") or ""),
            "name": canonical_provider_tool_name(value.get("name"), block_type),
            "arguments": value.get("input") if value.get("input") is not None else {},
            "provider": str(value.get("provider") or provider or ""),
            "block_type": block_type,
        })
        return
    if block_type in PROVIDER_TOOL_RESULT_BLOCK_TYPES or (
        value.get("tool_use_id") and "content" in value
    ):
        result = value.get("content") if "content" in value else value
        events.append({
            "event": STATUS_RESULT,
            "id": str(value.get("tool_use_id") or value.get("id") or ""),
            "name": canonical_provider_tool_name(value.get("name"), block_type),
            "result": result,
            "is_error": _result_is_error(value) or _result_is_error(result),
            "provider": str(value.get("provider") or provider or ""),
            "block_type": block_type,
        })
        return
    event = value.get("event", value.get("phase", value.get("status")))
    normalized = _STATUS_ALIASES.get(str(event or "").strip().lower())
    if normalized is None and default_event:
        normalized = _STATUS_ALIASES.get(default_event, STATUS_STARTED)
    if normalized is None:
        return
    events.append({
        "event": "delta" if str(event or "").strip().lower() == "delta" else normalized,
        "id": str(value.get("id") or value.get("tool_use_id") or value.get("call_id") or ""),
        "name": str(value.get("name") or value.get("tool") or ""),
        "arguments": value.get("arguments", value.get("args", value.get("input"))),
        "result": value.get("result", value.get("content", value.get("output"))),
        "provider": str(value.get("provider") or provider or ""),
        "usage": value.get("usage"),
        "is_error": value.get("is_error"),
        "reason": value.get("reason"),
    })


#: The provider's rendered copy of a builtin-tool call/result starts with this
#: globe marker (GLM ``webReader``/``analyze_image``). The summary copy uses a
#: plain bold label plus ``**Output:**``.
_RENDERED_CALL_PREFIX = "**🌐"
_RENDERED_SUMMARY_PREFIX = "**Output:**"
_SDK_KNOWN_SERVER_TOOL_NAMES = frozenset({
    "web_fetch", "web_search", "code_execution", "text_editor_code_execution",
    "bash_code_execution", "tool_search_tool_regex", "tool_search_tool_bm25", "advisor",
})


def _provider_call_block(block: Mapping[str, Any]) -> bool:
    block_type = str(block.get("type") or "")
    return block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES


def _provider_result_block(block: Mapping[str, Any], previous: Any = None) -> bool:
    block_type = str(block.get("type") or "")
    if block_type in PROVIDER_TOOL_RESULT_BLOCK_TYPES:
        return True
    # The legacy provider format ends with a bare ``tool_result``. A local
    # tool_result block has the same shape, so only accept it directly after a
    # provider-executed call.
    return block_type == "tool_result" and isinstance(previous, Mapping) and _provider_call_block(previous)


def _rendered_summary_match(text: str, tool_name: str) -> bool:
    if not tool_name:
        return False
    trimmed = text.lstrip()
    if not trimmed.startswith(_RENDERED_SUMMARY_PREFIX):
        return False
    rest = trimmed[len(_RENDERED_SUMMARY_PREFIX):].lstrip()
    return rest.startswith(f"**{tool_name}_result_summary:**")


def suppress_provider_rendered_text(blocks: Iterable[Any]) -> list[Any]:
    """Drop markdown blocks that duplicate a provider-executed tool card.

    Providers that run builtin tools server-side (GLM ``analyze_image`` /
    ``webReader``) also render a markdown copy of the call header and the
    result summary into the assistant text. Keeping both renders makes the
    model see the tool twice and repeats the card in the transcript.

    Only structural neighbours are considered, mirroring the provider contract:

    * a text block that starts with ``**🌐`` immediately followed by a provider
      tool call block is the call-header copy;
    * a text block between a provider call and its paired provider result is
      the legacy result copy;
    * a text block immediately after a provider result whose
      ``**<tool>_result_summary:**`` label matches the paired call is the
      new-format summary copy.

    Any other text block (including a model answer that starts with
    ``**Output:**``) is preserved. The input is not mutated.
    """
    items = [block for block in blocks if isinstance(block, Mapping)]
    call_names: dict[str, str] = {}
    for block in items:
        if _provider_call_block(block):
            block_id = str(block.get("id") or "")
            if block_id:
                call_names[block_id] = str(block.get("name") or "")
    result_tool: dict[int, str] = {}
    for index, block in enumerate(items):
        previous = items[index - 1] if index else None
        if not _provider_result_block(block, previous):
            continue
        tool_use_id = str(block.get("tool_use_id") or block.get("id") or "")
        result_tool[index] = call_names.get(tool_use_id, str(block.get("name") or ""))
    kept: list[Any] = []
    for index, block in enumerate(items):
        if str(block.get("type") or "") == "text":
            text = str(block.get("text") or "")
            previous = items[index - 1] if index else None
            following = items[index + 1] if index + 1 < len(items) else None
            if (
                text.lstrip().startswith(_RENDERED_CALL_PREFIX)
                and following is not None
                and _provider_call_block(following)
            ):
                continue
            if (
                previous is not None
                and _provider_call_block(previous)
                and following is not None
                and _provider_result_block(following, previous)
            ):
                continue
            if (
                previous is not None
                and index - 1 in result_tool
                and _rendered_summary_match(text, result_tool[index - 1])
            ):
                continue
        kept.append(block)
    return kept


def provider_tool_events_from_chunk(chunk: Any) -> list[dict[str, Any]]:
    """Extract provider-executed tool events from one normalized stream chunk.

    Recognized locations (all optional and additive):

    * ``chunk.provider_tool_events`` — canonical list emitted by Atlas routers.
    * ``choice.delta.provider_tool_calls`` / ``provider_tool_results``.
    * ``choice.message.provider_tool_calls`` / ``provider_tool_results`` for
      synthetic non-stream chunks.
    * direct ``server_tool_use`` / ``mcp_tool_use`` / ``*_tool_result`` blocks
      inside ``delta.content`` or a message ``content`` list.

    Anything else — in particular ordinary ``tool_calls`` or ``tool_use`` —
    returns ``[]``: provider metadata is required, so a missing marker is a
    safe no-op rather than a misclassified local tool call.
    """
    try:
        events: list[dict[str, Any]] = []
        provider = str(_field(chunk, "provider") or "")
        top_events = _field(chunk, "provider_tool_events")
        if isinstance(top_events, list):
            _append_provider_event(
                events, top_events, default_event=STATUS_STARTED, provider=provider,
            )
        choices = _field(chunk, "choices") or []
        if isinstance(choices, (list, tuple)):
            for choice in choices:
                payload = _field(choice, "delta") or _field(choice, "message") or {}
                for key in ("provider_tool_calls", "provider_tool_results"):
                    values = _field(payload, key)
                    if isinstance(values, list):
                        default = (
                            STATUS_STARTED if key == "provider_tool_calls"
                            else STATUS_RESULT
                        )
                        _append_provider_event(
                            events, values, default_event=default, provider=provider,
                        )
                content = _field(payload, "content")
                if isinstance(content, list):
                    _append_provider_event(
                        events, content, default_event=STATUS_STARTED, provider=provider,
                    )
        return events
    except (AttributeError, TypeError, ValueError, KeyError, RuntimeError):
        # Recognition must never break a model stream.
        return []


def provider_tool_event_from_item(item: Any, *, provider: str = "") -> dict[str, Any] | None:
    """Normalize a Responses-API provider tool item (e.g. ``web_search_call``)."""
    if not isinstance(item, Mapping):
        return None
    item_type = str(item.get("type") or "")
    if item_type not in PROVIDER_TOOL_ITEM_TYPES:
        return None
    status = str(item.get("status") or "").strip().lower()
    event = STATUS_RESULT if status in {
        "completed", "complete", "failed", "cancelled", "canceled",
    } else STATUS_STARTED
    action = item.get("action")
    arguments: Any = action
    if isinstance(action, Mapping):
        arguments = {
            key: value for key, value in action.items()
            if isinstance(value, (str, int, float, bool)) or value is None
        }
    result = item.get("result") if item.get("result") is not None else item.get("output")
    return {
        "event": event,
        "id": str(item.get("id") or item.get("call_id") or ""),
        "name": item_type,
        "arguments": arguments,
        "result": result,
        "is_error": status in {"failed", "cancelled", "canceled"},
        "provider": provider,
        "usage": item.get("usage"),
        "reason": status if status in {"failed", "cancelled", "canceled"} else "",
    }


__all__ = [
    "STATUS_SCHEDULED",
    "STATUS_STARTED",
    "STATUS_RESULT",
    "STATUS_INTERRUPTED",
    "TERMINAL_STATUSES",
    "PART_TYPE",
    "SESSION_EVENT_TYPE",
    "EVENT_SCHEDULED",
    "EVENT_STARTED",
    "EVENT_RESULT",
    "EVENT_INTERRUPTED",
    "PROVIDER_TOOL_CALL_BLOCK_TYPES",
    "PROVIDER_TOOL_RESULT_BLOCK_TYPES",
    "PROVIDER_TOOL_ITEM_TYPES",
    "PROVIDER_TOOL_DISPLAY_NAMES",
    "ProviderToolRound",
    "ProviderStreamDeduper",
    "ProviderToolRoundTransition",
    "ProviderToolRoundTracker",
    "canonical_provider_tool_name",
    "provider_tool_display_name",
    "provider_tool_events_from_chunk",
    "provider_tool_event_from_item",
    "suppress_provider_rendered_text",
    "timeline_event_for_part",
    "ordered_round_parts",
    "ordered_block_replay",
    "rounds_from_session_events",
]
