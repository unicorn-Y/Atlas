# Ported from OpenHands/software-agent-sdk@c4b93299cf2b31c8b5d0b2c5a89965ccc5ff24f9: openhands-sdk/openhands/sdk/conversation/stuck_detector.py (MIT)
# SPDX-License-Identifier: MIT
"""Windowed action/observation loop detection with one corrective nudge.

OpenHands event classes are translated to compact Atlas records. Pairing by the
completed call avoids independently collected actions/results becoming misaligned
when readonly tools finish out of order. IDs and elapsed times are not equality
inputs. User input resets the detection window; summaries do not count as speech.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

MAX_EVENTS_TO_SCAN_FOR_STUCK_DETECTION = 20

#: Keys that carry call/receipt identity or timing rather than the request.
_VOLATILE_KEYS = frozenset({
    "id", "call_id", "tool_call_id", "request_id", "nonce", "timestamp", "started_at",
    "duration_ms", "duration_seconds", "created_at", "updated_at", "attempt", "retry",
    "execution_id", "pid", "output_path", "log_path", "receipt", "output_ref",
})

_VOLATILE_PATTERNS = (
    # UUIDs, content-addressed hashes, and epoch stamps identify one run, not the goal.
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<hex>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<timestamp>"),
    # Any remaining number is a candidate "tweak": line=41 -> line=42, offset 0 -> 10,
    # timeout 5 -> 6. They collapse to one shape so a chain of near-misses is visible.
    (re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)?"), "#"),
    (re.compile(r"\s+"), " "),
)


def _error_observation(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _error_observation(item) for key, item in value.items() if key not in {
            "execution_id", "pid", "elapsed", "elapsed_ms", "output_path", "log_path",
        }}
    if isinstance(value, (list, tuple)):
        return [_error_observation(item) for item in value]
    if isinstance(value, str):
        # Local execution appends fresh receipt identities to otherwise identical errors.
        return re.sub(r"(?m)^\s*(?:Full output:|Process:) [^\r\n]*(?:\r?\n|$)", "", value)
    return value


def _fingerprint(value: Any) -> str:
    def stable(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: stable(val) for key, val in item.items() if key not in {
                "id", "call_id", "tool_call_id", "duration_ms", "duration_seconds",
                "started_at", "timestamp", "metrics", "receipt", "output_ref",
            }}
        if isinstance(item, (list, tuple)):
            return [stable(val) for val in item]
        return item
    return hashlib.sha256(json.dumps(stable(value), sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _normalized_value(value: Any, key: str = "") -> Any:
    """Structural shape of one argument value, with volatile values collapsed.

    Two calls that differ only in a line number, an offset, a temp path suffix or
    a receipt id normalize to the same shape. That is exactly the "changed the
    arguments slightly and tried again" loop an exact-argument check misses.
    """
    if key in _VOLATILE_KEYS:
        return "<volatile>"
    if isinstance(value, dict):
        return {
            str(name): _normalized_value(item, str(name))
            for name, item in sorted(value.items())
            if str(name) not in _VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_normalized_value(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return "#"
    if isinstance(value, str):
        text = value
        for pattern, replacement in _VOLATILE_PATTERNS:
            text = pattern.sub(replacement, text)
        return text
    return str(value)


def _normalized_arguments(name: str, arguments: Any) -> str:
    return _fingerprint([name, _normalized_value(arguments)])


def _preview_arguments(arguments: Any, cap: int) -> str:
    """Bounded one-line rendering of the real arguments for a correction notice."""
    try:
        text = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(arguments)
    text = " ".join(text.split())
    return text if len(text) <= cap else f"{text[:cap]}… (+{len(text) - cap} chars)"


def _result_signature(result: Any, is_error: bool) -> str:
    """What the call produced, ignoring identities and timing.

    A tool loop is only unproductive when the result did not change. Keeping the
    result in the near-miss key is what protects legitimate retries and paging
    reads: a different page or a different error is progress, not a loop.
    """
    observation = _error_observation(result) if is_error else result
    return _fingerprint(observation)


class RepeatToolReminder:
    """Advisory reminders for repeated and near-repeated tool calls.

    ``observe`` advances three independent chains, matching DSH's escalation
    while adding a fingerprint tier:

    * exact: the same tool + byte-identical canonical arguments, at configured
      thresholds (gentle at the first threshold, detailed afterwards);
    * near-miss: the same tool, structurally identical arguments and an
      identical result, where the exact arguments differed at least twice. This
      is the "tweaked one number and got the same answer" loop;
    * failures: the same tool failing ``consecutive_failures`` times in a row,
      even when the arguments vary. A success of that tool ends the chain.

    All are advisory: a call is never blocked here. ``reset`` is called when
    the user interjects, because repetition across new instructions is not a
    loop.
    """

    THRESHOLDS = (3, 5, 8)
    NEAR_MISS_THRESHOLD = 4
    CONSECUTIVE_FAILURES = 4
    MARKER = "[repeat-tool-reminder]"

    def __init__(self, *, thresholds: tuple[int, ...] | list[int] | None = None,
                 include: tuple[str, ...] | list[str] = (),
                 exclude: tuple[str, ...] | list[str] = (),
                 arguments_preview_chars: int = 500,
                 near_miss_threshold: int = NEAR_MISS_THRESHOLD,
                 consecutive_failures: int = CONSECUTIVE_FAILURES) -> None:
        values = [int(value) for value in (thresholds if thresholds is not None else self.THRESHOLDS)]
        if not values or any(value < 2 for value in values) or len(set(values)) != len(values):
            raise ValueError("repeat-tool-reminder thresholds must be unique integers >= 2")
        if arguments_preview_chars < 1:
            raise ValueError("arguments_preview_chars must be an integer >= 1")
        if near_miss_threshold < 2:
            raise ValueError("near_miss_threshold must be an integer >= 2")
        if consecutive_failures < 2:
            raise ValueError("consecutive_failures must be an integer >= 2")
        self.thresholds = tuple(sorted(values))
        self.include = tuple(str(item) for item in include if str(item).strip())
        self.exclude = tuple(str(item) for item in exclude if str(item).strip())
        self.arguments_preview_chars = int(arguments_preview_chars)
        self.near_miss_threshold = int(near_miss_threshold)
        self.consecutive_failures = int(consecutive_failures)
        self._last_key: str | None = None
        self._count = 0
        self._notified: set[int] = set()
        self._near_key: str | None = None
        self._near_count = 0
        self._near_exact: list[str] = []
        self._near_previews: list[str] = []
        self._near_notified = False
        self._failure_tool = ""
        self._failure_count = 0
        self._failure_notified = False

    def tracked(self, name: str) -> bool:
        if self.include and not any(fnmatch.fnmatchcase(name, pattern) for pattern in self.include):
            return False
        return not any(fnmatch.fnmatchcase(name, pattern) for pattern in self.exclude)

    def reset(self) -> None:
        self._last_key = None
        self._count = 0
        self._notified.clear()
        self._reset_near()
        self._failure_tool = ""
        self._failure_count = 0
        self._failure_notified = False

    def _reset_near(self) -> None:
        self._near_key = None
        self._near_count = 0
        self._near_exact = []
        self._near_previews = []
        self._near_notified = False

    def observe(self, name: str, arguments: dict[str, Any], result: Any = None, *,
                is_error: bool = False) -> str | None:
        if not self.tracked(name):
            return None
        failure = self._observe_failure(name, arguments, is_error)
        exact = self._observe_exact(name, arguments)
        near = self._observe_near_miss(name, arguments, result, is_error)
        notice = failure or exact or near
        if not notice:
            return None
        if self.MARKER in notice:
            return notice
        return f"{self.MARKER} {notice}"

    def _observe_failure(
        self, name: str, arguments: dict[str, Any], is_error: bool,
    ) -> str | None:
        if not is_error:
            # Any success ends the failure chain: the tool works now, so an
            # earlier transient outage is no longer evidence of a loop.
            self._failure_tool = ""
            self._failure_count = 0
            self._failure_notified = False
            return None
        if name == self._failure_tool:
            self._failure_count += 1
        else:
            self._failure_tool = name
            self._failure_count = 1
            self._failure_notified = False
        if self._failure_count < self.consecutive_failures or self._failure_notified:
            return None
        self._failure_notified = True
        return (
            f"{name} has failed {self._failure_count} times in a row. Repeating the same "
            f"call will not produce new information.\n"
            f"- tool: {name}\n"
            f"- arguments: {_preview_arguments(arguments, self.arguments_preview_chars)}\n"
            "Inspect the last error's specific precondition instead: wrong path or "
            "permission, invalid arguments, or the wrong tool. If the blocker is outside "
            "your control, stop retrying and tell the user what is blocking. This is a "
            "reminder; the call is not blocked."
        )

    def _observe_exact(self, name: str, arguments: dict[str, Any]) -> str | None:
        key = _fingerprint([str(name), arguments])
        if key == self._last_key:
            self._count += 1
        else:
            self._last_key = key
            self._count = 1
            self._notified.clear()
        if self._count not in self.thresholds or self._count in self._notified:
            return None
        self._notified.add(self._count)
        if self._count == self.thresholds[0]:
            return (
                f"You are repeating the exact same tool call ({name}) with identical "
                "arguments. Analyze the previous result before calling again: if the task "
                "is not complete, try a different approach or different arguments instead "
                "of repeating the call. This is a reminder; the call is not blocked."
            )
        preview = _preview_arguments(arguments, self.arguments_preview_chars)
        return (
            "Repeated tool call detected:\n"
            f"- tool: {name}\n"
            f"- consecutive_calls: {self._count}\n"
            f"- arguments: {preview}\n"
            "The repeated calls are not making progress. Do not call this tool with these "
            "exact arguments again. Inspect the latest result and choose a different "
            "action, different arguments, or finish the task if enough evidence has been "
            "gathered."
        )

    def _observe_near_miss(self, name: str, arguments: dict[str, Any], result: Any,
                           is_error: bool) -> str | None:
        if result is None and not is_error:
            # Without the outcome there is no evidence that the tweaks changed
            # nothing, so near-identical arguments alone are not a loop.
            self._reset_near()
            return None
        near_key = _fingerprint([
            str(name), _normalized_arguments(name, arguments), _result_signature(result, is_error),
        ])
        exact = _fingerprint([str(name), arguments])
        if near_key == self._near_key:
            self._near_count += 1
        else:
            self._near_key = near_key
            self._near_count = 1
            self._near_exact = []
            self._near_previews = []
            self._near_notified = False
        self._near_exact.append(exact)
        self._near_previews.append(_preview_arguments(arguments, self.arguments_preview_chars))
        distinct = len(set(self._near_exact))
        # Identical arguments are the exact chain's job, and a single changed
        # call is normal adaptation. Two or more distinct shapes with one
        # unchanged result is the tweak-in-place loop.
        if self._near_notified or self._near_count < self.near_miss_threshold or distinct < 2:
            return None
        self._near_notified = True
        tried: list[str] = []
        for preview in self._near_previews:
            if preview not in tried:
                tried.append(preview)
        lines = [
            "Repeated near-identical tool call detected:",
            f"- tool: {name}",
            f"- consecutive_calls: {self._near_count}",
            "- only volatile values changed between these arguments, and the result was identical",
            "- tried arguments:",
            *[f"  {index}. {preview}" for index, preview in enumerate(tried[-4:], 1)],
            "Another minor variation of this call is not making progress. Do not repeat it "
            "with the same shape or with one number changed.",
            "Change strategy instead: inspect the latest result for the specific "
            "precondition that is still unmet, change the target or scope, use a different "
            "tool, or stop and report the concrete blocker. This is a reminder; the call is "
            "not blocked.",
        ]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class StuckDecision:
    action: str
    reason: str
    message: str


class StuckDetector:
    def __init__(self, *, action_observation: int = 4, action_error: int = 3,
                 monologue: int = 3, alternating_pattern: int = 6,
                 max_tool_dispatches: int = 200) -> None:
        self.action_observation = max(1, action_observation)
        self.action_error = max(1, action_error)
        self.monologue = max(1, monologue)
        self.alternating_pattern = max(4, alternating_pattern)
        self.events: deque[tuple[str, Any]] = deque(maxlen=max(
            MAX_EVENTS_TO_SCAN_FOR_STUCK_DETECTION, self.action_observation,
            self.action_error, self.monologue, self.alternating_pattern,
        ))
        self._nudged = False
        self._sequence = 0
        self._last_decision_sequence = -1
        self._after_nudge: deque[tuple[str, Any]] = deque(maxlen=self.events.maxlen)
        self.max_tool_dispatches = max(0, int(max_tool_dispatches))
        self.tool_dispatches = 0
        self._result_views: dict[tuple[str, str], tuple[int, str]] = {}

    def allow_tool_dispatch(self) -> bool:
        """Reserve one dispatch slot for this turn; call before handing off a tool."""
        if self.max_tool_dispatches and self.tool_dispatches >= self.max_tool_dispatches:
            return False
        self.tool_dispatches += 1
        return True

    def model_result_view(self, tool_name: str, arguments: Any, content: Any,
                          receipt: Any = None) -> tuple[Any, dict[str, Any]]:
        """Compact duplicate text only; multimodal/non-text content always passes through."""
        if not isinstance(content, str) or _contains_image_block(content):
            return content, {"duplicate": False, "receipt": receipt}
        key = (_fingerprint([tool_name, arguments]), _fingerprint(content))
        prior = self._result_views.get(key)
        if prior is None:
            self._result_views[key] = (1, str(receipt or ""))
            return content, {"duplicate": False, "receipt": receipt}
        count, first_receipt = prior
        self._result_views[key] = (count + 1, first_receipt)
        stub = f"[Repeated {tool_name} result; see earlier result (receipt {first_receipt or 'unavailable'}).]"
        return stub, {"duplicate": True, "receipt": receipt, "first_receipt": first_receipt}

    def _observe(self, kind: str, value: Any) -> None:
        event = (kind, value)
        self.events.append(event)
        if self._nudged:
            self._after_nudge.append(event)
        self._sequence += 1

    def observe_tool(self, name: str, arguments: dict[str, Any], result: Any,
                     *, is_error: bool = False) -> None:
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                pass
        if isinstance(result, dict):
            is_error = is_error or bool(result.get("error") or result.get("is_error"))
        observation = _error_observation(result) if is_error else result
        self._observe("tool", (_fingerprint([name, arguments]), _fingerprint(observation), is_error))

    def observe_message(self, text: str, *, role: str = "assistant") -> None:
        if role == "user":
            self.reset()
        elif role in {"assistant", "agent"}:
            self._observe("message", text)

    def reset(self) -> None:
        self.events.clear()
        self._after_nudge.clear()
        self._nudged = False
        self._sequence += 1
        self._last_decision_sequence = -1
        self.tool_dispatches = 0
        self._result_views.clear()

    def _reason(self, events: list[tuple[str, Any]]) -> str | None:
        pairs = [value for kind, value in events if kind == "tool"]
        n = self.action_observation
        latest_is_tool = bool(events and events[-1][0] == "tool")
        if latest_is_tool and len(pairs) >= n and all(p[:2] == pairs[-1][:2] for p in pairs[-n:]):
            return "repeated_call_result"
        n = self.action_error
        # OpenHands requires the same action and the same error observation.
        if latest_is_tool and len(pairs) >= n and all(
            p[0] == pairs[-1][0] and p[1] == pairs[-1][1] and p[2]
            for p in pairs[-n:]
        ):
            return "repeated_errors"
        n = self.monologue
        if len(events) >= n and all(kind == "message" for kind, _ in events[-n:]):
            return "monologue"
        n = self.alternating_pattern
        if latest_is_tool and len(pairs) >= n:
            window = pairs[-n:]
            if window[-1][:2] != window[-2][:2] and all(
                window[i][:2] == window[i - 2][:2] for i in range(2, n)
            ):
                return "alternating_loop"
        return None

    def check(self) -> StuckDecision | None:
        if self._last_decision_sequence == self._sequence:
            return None
        # A nudge is not a new model action: evaluate only subsequent activity.
        # For the same frozen loop, one more repeated pair/message is sufficient
        # to establish that the corrective instruction was ignored.
        reason = self._reason(list(self.events))
        if reason is None:
            return None
        if self._nudged and not self._after_nudge:
            return None
        self._last_decision_sequence = self._sequence
        if self._nudged:
            return StuckDecision("halt", reason, f"Stopped this turn because the agent repeated an unproductive pattern after correction ({reason}).")
        self._nudged = True
        self._after_nudge.clear()
        return StuckDecision("nudge", reason, f"An unproductive pattern was detected ({reason}). Review the last results, correct the arguments or choose a different approach. Do not repeat the same calls or continue reasoning without taking action.")

    def is_stuck(self) -> bool:
        return self._reason(list(self.events)) is not None


def _contains_image_block(value: Any) -> bool:
    if isinstance(value, dict):
        if str(value.get("type") or "").lower() in {"image", "image_url", "input_image"}:
            return True
        return any(_contains_image_block(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_image_block(item) for item in value)
    return False
