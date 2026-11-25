"""Deterministic middle pruning of oversized tool results.

Behavior aligned with DSH ``compaction-tool-result-pruner``: a tool result whose
text exceeds ``threshold_chars`` keeps its first ``head_chars`` Unicode code
points and its last ``tail_chars``, with one fixed marker between them. Rich
content-block order is preserved and slicing is by code point, so a surrogate
pair is never split.

The implementation lives here once; ``ContextManager.prune_tool_results`` and
``ContextManager.microcompact`` call it instead of carrying their own copies.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"
DEFAULT_THRESHOLD_CHARS = 8192
DEFAULT_HEAD_CHARS = 4096
DEFAULT_TAIL_CHARS = 1024

_TEXT_BLOCK_TYPES = frozenset({"text", "input_text", "output_text"})


@dataclass(frozen=True, slots=True)
class PruneConfig:
    """Validated character budgets for one pruning pass."""

    threshold_chars: int = DEFAULT_THRESHOLD_CHARS
    head_chars: int = DEFAULT_HEAD_CHARS
    tail_chars: int = DEFAULT_TAIL_CHARS


@dataclass(slots=True)
class PruneOutcome:
    """Copy-on-write result of one pruning pass over a history."""

    messages: list[dict[str, Any]]
    pruned: int
    chars_before: int
    chars_after: int


def resolve_prune_config(
    config: Mapping[str, Any] | None = None,
    *,
    threshold_chars: int | None = None,
    head_chars: int | None = None,
    tail_chars: int | None = None,
) -> PruneConfig:
    """Resolve explicit overrides or a raw config mapping, rejecting impossible budgets."""
    raw = dict(config or {})
    threshold = max(1, int(threshold_chars if threshold_chars is not None
                           else raw.get("threshold_chars", DEFAULT_THRESHOLD_CHARS)))
    head = max(0, int(head_chars if head_chars is not None
                      else raw.get("head_chars", DEFAULT_HEAD_CHARS)))
    tail = max(0, int(tail_chars if tail_chars is not None
                      else raw.get("tail_chars", DEFAULT_TAIL_CHARS)))
    if head + len(PRUNE_MARKER) + tail > threshold:
        raise ValueError(
            "tool_result_prune.head_chars + marker + tail_chars must be at most threshold_chars"
        )
    return PruneConfig(threshold_chars=threshold, head_chars=head, tail_chars=tail)


def content_char_count(content: Any) -> int:
    """Count text code points across a string or rich content-block list."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, Mapping):
                text = part.get("text")
                if part.get("type") in _TEXT_BLOCK_TYPES and isinstance(text, str):
                    total += len(text)
            elif isinstance(part, str):
                total += len(part)
        return total
    return 0


def prune_content(content: Any, config: PruneConfig) -> Any | None:
    """Remove one middle span while preserving rich-block order and code points.

    Returns ``None`` when the content is within budget (nothing should change).
    """
    total = content_char_count(content)
    if total <= config.threshold_chars:
        return None
    removed_start = config.head_chars
    removed_end = total - config.tail_chars
    if isinstance(content, str):
        points = list(content)
        return "".join(points[:removed_start] + [PRUNE_MARKER] + points[removed_end:])
    pruned: list[Any] = []
    consumed = 0
    marker_inserted = False
    for part in content:
        if not isinstance(part, Mapping) or part.get("type") not in _TEXT_BLOCK_TYPES:
            pruned.append(part)
            continue
        text = part.get("text")
        if not isinstance(text, str):
            pruned.append(part)
            continue
        points = list(text)
        block_start = consumed
        block_end = block_start + len(points)
        head_end = min(len(points), max(0, removed_start - block_start))
        tail_start = min(len(points), max(0, removed_end - block_start))
        intersects = block_start < removed_end and block_end > removed_start
        marker = PRUNE_MARKER if intersects and not marker_inserted else ""
        if marker:
            marker_inserted = True
        replacement = "".join(points[:head_end]) + marker + "".join(points[tail_start:])
        if replacement:
            pruned.append({**part, "text": replacement})
        consumed = block_end
    if not marker_inserted:
        return None
    return pruned


def prune_history(
    history: Sequence[Mapping[str, Any]],
    config: PruneConfig | None = None,
    *,
    skip_marked_key: str = "middle_pruned",
) -> PruneOutcome:
    """Prune every oversized ``tool`` result from a copy of *history*.

    The caller's history is never mutated. A message already carrying
    ``skip_marked_key`` is left alone, which keeps repeated passes idempotent.
    """
    resolved = config or PruneConfig()
    messages = copy.deepcopy([dict(message) for message in history])
    chars_before = 0
    chars_after = 0
    pruned_count = 0
    for message in messages:
        content = message.get("content")
        measured = content_char_count(content)
        if message.get("role") != "tool":
            chars_after += measured
            continue
        chars_before += measured
        if measured == 0 or measured <= resolved.threshold_chars or message.get(skip_marked_key):
            chars_after += measured
            continue
        replacement = prune_content(content, resolved)
        if replacement is None:
            chars_after += measured
            continue
        message["content"] = replacement
        message[skip_marked_key] = True
        chars_after += content_char_count(replacement)
        pruned_count += 1
    return PruneOutcome(messages=messages, pruned=pruned_count,
                        chars_before=chars_before, chars_after=chars_after)


__all__ = [
    "DEFAULT_HEAD_CHARS",
    "DEFAULT_TAIL_CHARS",
    "DEFAULT_THRESHOLD_CHARS",
    "PRUNE_MARKER",
    "PruneConfig",
    "PruneOutcome",
    "content_char_count",
    "prune_content",
    "prune_history",
    "resolve_prune_config",
]
