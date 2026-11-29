"""Context-composition preview and query (SUP-G02).

ZCode classifies the prompt into eleven fine categories, folds them into seven
coarse buckets, previews what the *next* request would contain, and answers a
query with either the recorded request composition or a draft preview. Atlas
only had a post-hoc eight-bucket breakdown rendered in the desktop panel.

This module keeps the composition policy pure:

* :data:`FINE_CATEGORIES` / :data:`COARSE_CATEGORIES` and the mapping between
  them are the single source of category identity.
* :func:`classify_context_composition` renders both views from already-counted
  section text.
* :func:`preview_context_composition` simulates one next request from prompt
  parts (system, instructions, memory, tools, files, conversation).
* :func:`query_context_composition` prefers the recorded composition and falls
  back to the draft with an explicit ``source``.
* :func:`record_context_composition` keeps a bounded recorded copy per session.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any, Mapping

__all__ = [
    "COARSE_CATEGORIES",
    "FINE_CATEGORIES",
    "FINE_TO_COARSE",
    "classify_context_composition",
    "composition_from_breakdown",
    "preview_context_composition",
    "query_context_composition",
    "record_context_composition",
    "recorded_context_composition",
]

#: ZCode's fine categories, in stable display order.
FINE_CATEGORIES: tuple[str, ...] = (
    "system_prompt",
    "developer_instructions",
    "project_instructions",
    "user_instructions",
    "memory",
    "environment",
    "tool_definitions",
    "skills",
    "file_references",
    "session_references",
    "conversation",
)

#: The seven product-facing buckets.
COARSE_CATEGORIES: tuple[str, ...] = (
    "system",
    "instructions",
    "memory",
    "environment",
    "tools",
    "files",
    "conversation",
)

FINE_TO_COARSE: dict[str, str] = {
    "system_prompt": "system",
    "developer_instructions": "instructions",
    "project_instructions": "instructions",
    "user_instructions": "instructions",
    "memory": "memory",
    "environment": "environment",
    "tool_definitions": "tools",
    "skills": "tools",
    "file_references": "files",
    "session_references": "files",
    "conversation": "conversation",
}

_COARSE_LABELS = {
    "system": "System prompt",
    "instructions": "Instructions",
    "memory": "Memory",
    "environment": "Environment",
    "tools": "Tools & skills",
    "files": "Files & sessions",
    "conversation": "Conversation",
}

_RECORDED: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_RECORDED_LOCK = threading.Lock()
_MAX_RECORDED = 128


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n\n".join(_text_of(item) for item in value)
    if isinstance(value, Mapping):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _tokens(text: str) -> int:
    if not text:
        return 0
    from atlas.engine.agent.model_metadata import estimate_tokens_rough

    return int(estimate_tokens_rough(text))


def classify_context_composition(
    sections: Mapping[str, Any],
    *,
    model_window: int = 0,
    source: str = "draft-preview",
) -> dict[str, Any]:
    """Render fine + coarse token attribution from section text.

    Unknown keys raise ``ValueError`` so a new prompt section cannot silently
    disappear from the preview (the same failure mode a missing translation
    used to have). Values may be strings or JSON-serializable mappings.
    """
    if not isinstance(sections, Mapping):
        raise TypeError("sections must be a mapping of fine category -> content")
    unknown = [str(key) for key in sections if key not in FINE_TO_COARSE]
    if unknown:
        raise ValueError("unknown context category: " + ", ".join(sorted(unknown)))
    fine_tokens: dict[str, int] = {}
    fine_chars: dict[str, int] = {}
    for name in FINE_CATEGORIES:
        text = _text_of(sections.get(name))
        fine_tokens[name] = _tokens(text)
        fine_chars[name] = len(text)
    coarse_tokens = {name: 0 for name in COARSE_CATEGORIES}
    for name, tokens in fine_tokens.items():
        coarse_tokens[FINE_TO_COARSE[name]] += tokens
    total = sum(fine_tokens.values())
    window = max(0, int(model_window or 0))
    return {
        "version": 1,
        "source": str(source or "draft-preview"),
        "fine": [
            {"id": name, "coarse": FINE_TO_COARSE[name],
             "tokens": fine_tokens[name], "chars": fine_chars[name]}
            for name in FINE_CATEGORIES
        ],
        "coarse": [
            {"id": name, "label": _COARSE_LABELS[name], "tokens": coarse_tokens[name]}
            for name in COARSE_CATEGORIES
        ],
        "total_tokens": total,
        "model_window": window,
        "window_percent": round(total / window * 100) if window else 0,
        "estimated": True,
    }


def preview_context_composition(
    *,
    system: Any = "",
    developer_instructions: Any = "",
    project_instructions: Any = "",
    user_instructions: Any = "",
    memory: Any = "",
    environment: Any = "",
    tool_definitions: Any = "",
    skills: Any = "",
    file_references: Any = "",
    session_references: Any = "",
    conversation: Any = "",
    model_window: int = 0,
) -> dict[str, Any]:
    """Simulate the composition of the next request."""
    return classify_context_composition({
        "system_prompt": system,
        "developer_instructions": developer_instructions,
        "project_instructions": project_instructions,
        "user_instructions": user_instructions,
        "memory": memory,
        "environment": environment,
        "tool_definitions": tool_definitions,
        "skills": skills,
        "file_references": file_references,
        "session_references": session_references,
        "conversation": conversation,
    }, model_window=model_window, source="draft-preview")


def query_context_composition(
    *,
    recorded: Mapping[str, Any] | None = None,
    draft: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the recorded composition when present, else the draft preview.

    ``recorded`` is never silently refreshed: a caller can see ``recorded`` is
    false and knows the numbers are a simulation, which is the distinction the
    desktop's post-hoc breakdown could not express.
    """
    if isinstance(recorded, Mapping) and recorded.get("fine"):
        return {**dict(recorded), "recorded": True, "stale": False}
    if isinstance(draft, Mapping) and draft.get("fine"):
        return {**dict(draft), "recorded": False, "stale": True}
    return {
        "version": 1,
        "source": "unavailable",
        "fine": [],
        "coarse": [],
        "total_tokens": 0,
        "model_window": 0,
        "window_percent": 0,
        "estimated": True,
        "recorded": False,
        "stale": True,
    }


def composition_from_breakdown(breakdown: Mapping[str, Any]) -> dict[str, Any]:
    """Map the legacy eight-bucket breakdown onto the eleven-category view."""
    mapping = {
        "system_prompt": "system_prompt",
        "rules": "project_instructions",
        "conversation": "conversation",
        "tool_definitions": "tool_definitions",
        "subagent_definitions": "tool_definitions",
        "skills": "skills",
        "mcp": "tool_definitions",
        "memory": "memory",
    }
    sections: dict[str, Any] = {}
    categories = breakdown.get("categories") if isinstance(breakdown, Mapping) else None
    for row in categories or []:
        if not isinstance(row, Mapping):
            continue
        target = mapping.get(str(row.get("id") or ""))
        if target is None:
            continue
        # Token counts already exist; represent them as JSON text of the right
        # rough size so the shared estimator produces the same number.
        tokens = max(0, int(row.get("tokens") or 0))
        sections[target] = sections.get(target, "") + ("x" * (tokens * 4))
    result = classify_context_composition(
        sections,
        model_window=int(breakdown.get("context_max") or 0) if isinstance(breakdown, Mapping) else 0,
        source=str((breakdown or {}).get("context_source") or "recorded") if isinstance(breakdown, Mapping) else "recorded",
    )
    result["recorded"] = True
    result["stale"] = False
    return result


def record_context_composition(session_id: str, composition: Mapping[str, Any]) -> None:
    """Keep the latest recorded composition for one session (bounded LRU)."""
    key = str(session_id or "").strip()
    if not key or not isinstance(composition, Mapping):
        return
    with _RECORDED_LOCK:
        _RECORDED[key] = dict(composition)
        _RECORDED.move_to_end(key)
        while len(_RECORDED) > _MAX_RECORDED:
            _RECORDED.popitem(last=False)


def recorded_context_composition(session_id: str) -> dict[str, Any] | None:
    key = str(session_id or "").strip()
    with _RECORDED_LOCK:
        value = _RECORDED.get(key)
        if value is None:
            return None
        _RECORDED.move_to_end(key)
        return dict(value)