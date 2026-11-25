"""Bounded post-exhaustion and output truncation recovery decisions.

These helpers only make policy decisions. The kernel remains the sole retry,
budget, routing, event and usage authority and is responsible for executing them.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from enum import StrEnum
from typing import Any


class TruncationKind(StrEnum):
    THINKING_EXHAUSTED = "thinking_exhausted"
    WINDOW_FULL = "window_full"
    CONTINUE_TEXT = "continue_text"
    RETRY_TOOL_CALL = "retry_tool_call"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class TruncationDecision:
    kind: TruncationKind
    boosted_output_cap: int | None = None
    reason: str = ""


def classify_truncation(
    *,
    finish_reason: str,
    content: str | None,
    has_tool_calls: bool,
    reasoning: str | None = None,
    prompt_tokens: int | None = None,
    context_tokens: int | None = None,
    continuation_count: int = 0,
    tool_retry_count: int = 0,
    requested_cap: int | None = None,
    model_output_limit: int | None = None,
    repeated_fraction: float = 0.0,
    content_filtered: bool = False,
) -> TruncationDecision:
    """Classify a length-truncated response without performing another model call."""
    if finish_reason.lower() not in {"length", "max_tokens"}:
        return TruncationDecision(TruncationKind.STOP, reason="not_output_limited")
    if content_filtered:
        return TruncationDecision(TruncationKind.STOP, reason="content_filter_attributed")
    if not has_tool_calls and content and repeated_fraction >= 0.5:
        return TruncationDecision(TruncationKind.STOP, reason="repetition_dominated")
    if not has_tool_calls and not (content or "").strip() and (reasoning or "").strip():
        return TruncationDecision(
            TruncationKind.THINKING_EXHAUSTED, reason="thinking_budget_exhausted"
        )
    if not has_tool_calls and content and _thinking_only(content):
        return TruncationDecision(
            TruncationKind.THINKING_EXHAUSTED, reason="thinking_budget_exhausted"
        )
    if (
        prompt_tokens is not None
        and context_tokens is not None
        and context_tokens - prompt_tokens < 100
    ):
        return TruncationDecision(TruncationKind.WINDOW_FULL, reason="less_than_100_tokens_remain")
    if has_tool_calls:
        if tool_retry_count >= 4:
            return TruncationDecision(TruncationKind.STOP, reason="tool_retry_limit")
        boosted = _boost_cap(requested_cap or 4096, tool_retry_count + 1, model_output_limit)
        return TruncationDecision(TruncationKind.RETRY_TOOL_CALL, boosted, "incomplete_tool_call")
    if continuation_count >= 4:
        return TruncationDecision(TruncationKind.STOP, reason="text_continuation_limit")
    return TruncationDecision(TruncationKind.CONTINUE_TEXT, reason="text_truncated")


def block_length_truncated_tool_calls(
    tool_calls: list[dict[str, Any]], finish_reason: str | None
) -> list[dict[str, Any]]:
    """Fail closed for every tool delta cut off by the provider output limit.

    Transport JSON repair is useful for malformed complete calls, but a syntactically
    repairable prefix is not proof that the provider finished its intended arguments.
    The caller should return these records as normal tool errors; never dispatch them.
    """
    if str(finish_reason or "").lower() not in {"length", "max_tokens"}:
        return tool_calls
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        args = call.get("args")
        call["arg_error"] = (
            f"The arguments for {call.get('name') or 'this tool'} were truncated by the output "
            "token limit. The incomplete call was not run; resend it with smaller arguments."
        )
        call["truncated"] = True
        call["arg_diag"] = {
            **(call.get("arg_diag") if isinstance(call.get("arg_diag"), dict) else {}),
            "finish_reason": str(finish_reason),
            "argument_chars": len(json.dumps(args, ensure_ascii=False, default=str))
            if args is not None
            else None,
            "arguments_present": args is not None,
            "malformed": bool(call.get("arg_diag")),
        }
    return tool_calls


def _thinking_only(text: str) -> bool:
    import re

    clean = re.sub(r"<(think|thinking|reasoning)[^>]*>.*?</\1\s*>", "", text, flags=re.I | re.S)
    clean = re.sub(r"<(think|thinking|reasoning)[^>]*>.*$", "", clean, flags=re.I | re.S)
    return not clean.strip() and bool(re.search(r"<(think|thinking|reasoning)[^>]*>", text, re.I))


def _boost_cap(cap: int, retry_number: int, model_limit: int | None) -> int:
    boosted = min(max(cap * (2**retry_number), cap), max(32768, cap * 2))
    if model_limit is not None:
        boosted = min(boosted, model_limit)
    return max(cap, boosted)


def collapse_continuation_trail(messages: list[dict[str, Any]], start: int = 0) -> str:
    """Replace marked continuation fragments/nudges with one assistant fragment."""
    retained: list[dict[str, Any]] = []
    fragments: list[str] = []
    for message in messages[start:]:
        if message.get("_length_continuation_fragment"):
            if isinstance(message.get("content"), str):
                fragments.append(message["content"])
        elif not message.get("_length_continuation_nudge"):
            retained.append(message)
    partial = _collapse_repeated_fragments("".join(fragments))
    messages[start:] = retained
    if partial:
        messages.append(
            {
                "role": "assistant",
                "content": partial,
                "finish_reason": "length",
                "_length_continuation_fragment": True,
            }
        )
    return partial


def _collapse_repeated_fragments(text: str) -> str:
    """Remove adjacent exact duplicate suffixes caused by repeated continuation output."""
    if len(text) < 2:
        return text
    prefix = [0] * len(text)
    for index in range(1, len(text)):
        matched = prefix[index - 1]
        while matched and text[index] != text[matched]:
            matched = prefix[matched - 1]
        if text[index] == text[matched]:
            matched += 1
        prefix[index] = matched
    period = len(text) - prefix[-1]
    return text[:period] if period < len(text) and len(text) % period == 0 else text


class ContinuationDeduper:
    """Suppress the longest overlap at a response boundary without rewriting history."""

    def __init__(self, prior_text: str = "") -> None:
        self._next: list[dict[str, int]] = [{}]
        self._link: list[int] = [-1]
        self._length: list[int] = [0]
        self._last = 0
        for char in prior_text:
            self._extend_index(char)
        self._suffixes = set()
        state = self._last
        while state > 0:
            self._suffixes.add(state)
            state = self._link[state]
        self._state = 0
        self._matched = 0
        self._overlap = 0
        self._pending: list[str] = []
        self._resolved = not prior_text

    def feed(self, delta: str, *, final: bool = False) -> str:
        """Hold only the ambiguous prefix and release new text once the boundary is known."""
        if self._resolved:
            return delta
        self._pending.append(delta)
        for char in delta:
            following = self._next[self._state].get(char)
            if following is None:
                final = True
                break
            self._state = following
            self._matched += 1
            if self._state in self._suffixes:
                self._overlap = self._matched
        if not final:
            return ""
        self._resolved = True
        emitted = "".join(self._pending)[self._overlap :]
        self._pending.clear()
        self._next.clear()
        self._link.clear()
        self._length.clear()
        self._suffixes.clear()
        return emitted

    def _extend_index(self, char: str) -> None:
        """Add one committed character to the suffix automaton in amortized O(1)."""
        current = len(self._next)
        self._next.append({})
        self._length.append(self._length[self._last] + 1)
        self._link.append(0)
        parent = self._last
        while parent >= 0 and char not in self._next[parent]:
            self._next[parent][char] = current
            parent = self._link[parent]
        if parent >= 0:
            target = self._next[parent][char]
            if self._length[parent] + 1 != self._length[target]:
                clone = len(self._next)
                self._next.append(self._next[target].copy())
                self._length.append(self._length[parent] + 1)
                self._link.append(self._link[target])
                while parent >= 0 and self._next[parent].get(char) == target:
                    self._next[parent][char] = clone
                    parent = self._link[parent]
                self._link[target] = self._link[current] = clone
        self._last = current


def recovery_ladder_eligible(
    *,
    enabled_cycles: int,
    transient: bool,
    delivered_text: str,
    fallback_exhausted: bool,
    retries_exhausted: bool,
) -> bool:
    """Whether the final recovery ladder may be offered; execution uses the kernel retry path."""
    return (
        enabled_cycles > 0
        and transient
        and not delivered_text.strip()
        and fallback_exhausted
        and retries_exhausted
    )


def recovery_wait_seconds(cycle: int, retry_after: float | None = None) -> float:
    """Bounded 15/30/60 second ladder waits; honor Retry-After up to 120 seconds."""
    if retry_after is not None:
        return max(0.0, min(float(retry_after), 120.0))
    return min(15.0 * (2 ** max(0, cycle - 1)), 60.0)


def final_recovery_delay(
    *,
    cycles: int,
    used: int,
    transient: bool,
    delivered_text: str,
    attempts_left: int,
    wait_left: float,
    retry_after: float | None,
) -> float | None:
    """Admit a last-resort retry only when the existing ledger can pay its full delay."""
    if used >= min(5, max(0, cycles)) or attempts_left <= 0:
        return None
    if not recovery_ladder_eligible(
        enabled_cycles=cycles,
        transient=transient,
        delivered_text=delivered_text,
        fallback_exhausted=True,
        retries_exhausted=True,
    ):
        return None
    if retry_after is not None and retry_after > 120:
        return None
    delay = recovery_wait_seconds(used + 1, retry_after)
    return delay if 0 <= delay <= wait_left else None
