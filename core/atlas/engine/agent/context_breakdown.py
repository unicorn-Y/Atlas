# ported from hermes-agent@c9e076b agent/context_breakdown.py (MIT)
"""Live session context-window breakdown for UI surfaces.

Estimates system prompt tiers, tool schemas, and conversation history for the
category breakdown. Overall occupancy retains its provider-usage or estimate
provenance; category estimates are not exact tokenizer counts or gate authority.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional, Sequence

_SKILLS_BLOCK_RE = re.compile(r"<available_skills>.*?</available_skills>", re.DOTALL)
_SUBAGENT_TOOL_NAMES = frozenset({"delegate_task"})

# A category at zero tokens is dropped from the payload, which reads as "not
# configured" - true for MCP, memory and skills, and false for the
# conversation. Every session has one, so hiding the row at zero makes an empty
# transcript indistinguishable from a breakdown that never measured it (#87903).
#
# The membership rule, stated so a later addition argues from the same
# principle rather than from "this one felt important": a category belongs
# here when zero is a MEASUREMENT of something every session has, not the
# ABSENCE of something optional. "conversation" qualifies because a session
# cannot not have a transcript, so zero means "nothing said yet" and is worth
# showing. "mcp", "memory", "skills" and "subagent_definitions" do not: zero
# there means the user configured none, which is what dropping the row already
# communicates, and a permanent 0-token row would be noise on most hosts.
# "system_prompt" and "tool_definitions" are always present too but are never
# zero in practice, so adding them would buy nothing.
_ALWAYS_REPORTED = frozenset({"conversation"})

# id -> (dashboard color, /context glyph); declaration order is display order. The label is
# ``gateway.context.category.<id>`` resolved when the payload is built (never at import).
_CATEGORIES = {
    "system_prompt": ("var(--context-usage-system)", "■"),
    "tool_definitions": ("var(--context-usage-tools)", "▣"),
    "rules": ("var(--context-usage-rules)", "▩"),
    "skills": ("var(--context-usage-skills)", "▤"),
    "mcp": ("var(--context-usage-mcp)", "▥"),
    "subagent_definitions": ("var(--context-usage-subagents)", "▦"),
    "memory": ("var(--context-usage-memory)", "▧"),
    "conversation": ("var(--context-usage-conversation)", "▨"),
}


def _category_label(category_id: str) -> str:
    return {
        "system_prompt": "System prompt", "tool_definitions": "Tools", "rules": "Rules",
        "skills": "Skills", "mcp": "MCP", "subagent_definitions": "Subagents",
        "memory": "Memory", "conversation": "Conversation",
    }.get(category_id, category_id)
_FREE_GLYPH = "·"
_CONTEXT_SOURCES = frozenset({"local_estimate", "provider_usage", "provider_usage_plus_estimate"})
_GRID_COLUMNS = 20
_GRID_ROWS = 5  # 100 cells → 1 cell per percent of the context window
_DETAILS_TABLE_LIMIT = 15  # display cap only; the underlying data keeps everything

# Local rendering strings. This module started as a port from an upstream tree
# whose ``t()`` translation helper was never wired into Atlas, so every renderer
# raised NameError the moment the CLI / gateway asked for /context output. Keep
# the table templates here (Atlas has no runtime translation catalogue) and pick
# the language from the usual env knobs, defaulting to Atlas' Chinese UI.
_CONTEXT_STRINGS: dict[str, dict[str, str]] = {
    "zh": {
        "gateway.context.category_header": "按类别估算的上下文占用",
        "gateway.context.no_data_yet": "暂无数据。",
        "gateway.context.free_space": "剩余空间",
        "gateway.context.category_row": "{glyph} {label} {tokens} tokens {pct}%",
        "gateway.context.toolset_row": "{toolset} {count} 个工具 {tokens} tokens",
        "gateway.context.not_available": "不可用",
        "gateway.context.skill_row": "{name} {index_tokens} tokens {md_tokens} tokens",
        "gateway.context.and_more": "… 另有 {count} 项",
        "gateway.context.toolsets_title": "工具集",
        "gateway.context.skills_title": "技能",
        "gateway.context.window_line": "{mark}{used} / {max}（{pct}%）",
        "gateway.context.source_line": "来源：{source}",
        "gateway.context.hint_all": "运行 /context all 查看明细。",
        "gateway.context.source.local_estimate": "本地估算",
        "gateway.context.source.provider_usage": "提供方用量",
        "gateway.context.source.provider_usage_plus_estimate": "提供方用量 + 估算",
    },
    "en": {
        "gateway.context.category_header": "Estimated usage by category",
        "gateway.context.no_data_yet": "No data yet.",
        "gateway.context.free_space": "Free space",
        "gateway.context.category_row": "{glyph} {label} {tokens} tokens {pct}%",
        "gateway.context.toolset_row": "{toolset} {count} tools {tokens} tokens",
        "gateway.context.not_available": "n/a",
        "gateway.context.skill_row": "{name} {index_tokens} tokens {md_tokens} tokens",
        "gateway.context.and_more": "… and {count} more",
        "gateway.context.toolsets_title": "Toolsets",
        "gateway.context.skills_title": "Skills",
        "gateway.context.window_line": "{mark}{used} / {max} ({pct}%)",
        "gateway.context.source_line": "Source: {source}",
        "gateway.context.hint_all": "Run /context all for details.",
        "gateway.context.source.local_estimate": "local estimate",
        "gateway.context.source.provider_usage": "provider usage",
        "gateway.context.source.provider_usage_plus_estimate": "provider usage + estimate",
    },
}


def _context_language() -> str:
    for name in ("ATLAS_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "").strip().lower()
        if value:
            return "en" if value.startswith("en") else "zh"
    return "zh"


def t(key: str, **values: Any) -> str:
    """Format one local /context string; unknown keys fall back to the key."""
    catalogue = _CONTEXT_STRINGS[_context_language()]
    template = catalogue.get(key, _CONTEXT_STRINGS["en"].get(key, key))
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError):
        return template


def _chars_to_tokens(text: str) -> int:
    from atlas.engine.agent.model_metadata import estimate_tokens_rough
    return estimate_tokens_rough(text)


def _json_tokens(value: Any) -> int:
    return _chars_to_tokens(json.dumps(value, ensure_ascii=False)) if value else 0


def _bytes_to_tokens(size: Optional[int]) -> Optional[int]:
    from atlas.engine.agent.model_metadata import CHARS_PER_TOKEN
    return None if size is None else (int(size) + 3) // CHARS_PER_TOKEN


def _skills_block(stable: str) -> str:
    """The live ``<available_skills>`` block inside the stable tier, or ''."""
    m = _SKILLS_BLOCK_RE.search(stable)
    return m.group(0) if m else ""


def _split_tools(tools: Sequence[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    builtin: list[dict] = []
    mcp: list[dict] = []
    subagent: list[dict] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        name = str((fn if isinstance(fn, dict) else tool).get("name") or "")
        bucket = mcp if name.startswith("mcp_") else subagent if name in _SUBAGENT_TOOL_NAMES else builtin
        bucket.append(tool)
    return builtin, mcp, subagent


def _memory_blocks(agent: Any) -> tuple[str, str]:
    memory_block = user_block = ""
    store = getattr(agent, "_memory_store", None)
    try:
        if store is not None and getattr(agent, "_memory_enabled", True):
            memory_block = store.format_for_system_prompt("memory") or ""
        if store is not None and getattr(agent, "_user_profile_enabled", True):
            user_block = store.format_for_system_prompt("user") or ""
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        pass
    return memory_block, user_block


def _strip_blocks(text: str, *blocks: str) -> str:
    for block in blocks:
        if block:
            text = text.replace(block, "")
    return text.strip()


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part).strip()


def _as_int(value: Any) -> int:
    """Renderer-safe integer: a malformed payload row must never raise."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _rows(value: Any) -> list[dict[str, Any]]:
    """Only mapping rows are renderable; a stray string/None is dropped."""
    return [row for row in value if isinstance(row, dict)] if isinstance(value, (list, tuple)) else []


def _glyph(cat: dict[str, Any]) -> str:
    return _CATEGORIES.get(str(cat.get("id") or ""), (None, "▪"))[1]


def context_display_source(compressor: Any) -> str:
    """Distinguish the built-in preflight display seed from a provider reading.

    Engines without the built-in real-usage ledger own their occupancy figure.
    A seed never updates that ledger, even if its number later matches real usage.
    """
    real = getattr(compressor, "last_real_prompt_tokens", None)
    shown = getattr(compressor, "last_prompt_tokens", 0) or 0
    return "local_estimate" if isinstance(real, (int, float)) and shown > 0 and shown != real else "provider_usage"


def context_usage_fields(compressor: Any) -> dict[str, Any]:
    """Current occupancy only; lifetime throughput is never a context fallback."""
    used = max(0, getattr(compressor, "last_prompt_tokens", 0) or 0)
    maximum = getattr(compressor, "context_length", 0) or 0
    if not used or not maximum:
        return {}
    used = min(used, maximum)
    source = context_display_source(compressor)
    return {"context_used": used, "context_max": maximum,
            "context_percent": max(0, min(100, round(used / maximum * 100))),
            "context_source": source, "context_estimated": source != "provider_usage"}


def compute_session_context_breakdown(agent: Any, messages: Optional[list[dict]] = None) -> dict[str, Any]:
    """Return a Cursor-style context usage breakdown for one live agent."""
    from atlas.engine.agent.model_metadata import estimate_messages_tokens_rough

    messages = messages or []
    prompt_builder = getattr(agent, "_build_system_prompt", None)
    system_prompt_text = str(prompt_builder(None) if callable(prompt_builder) else getattr(agent, "system_prompt", "") or "")
    skills_index = _skills_block(system_prompt_text)
    memory_block, user_block = _memory_blocks(agent)
    builtin_tools, mcp_tools, subagent_tools = _split_tools(list(getattr(agent, "tools", None) or []))
    tokens_by_id = {
        "system_prompt": _chars_to_tokens(_strip_blocks(system_prompt_text, skills_index, memory_block, user_block)),
        "tool_definitions": _json_tokens(builtin_tools),
        "rules": 0,
        "skills": _chars_to_tokens(skills_index),
        "mcp": _json_tokens(mcp_tools),
        "subagent_definitions": _json_tokens(subagent_tools),
        "memory": _chars_to_tokens(_join(memory_block, user_block)),
        "conversation": estimate_messages_tokens_rough(messages),
    }
    estimated_total = sum(tokens_by_id.values())

    comp = getattr(agent, "context_compressor", None)
    context_max = int(getattr(comp, "context_length", 0) or 0) if comp else 0
    measured_used = int(getattr(comp, "last_prompt_tokens", 0) or 0) if comp else 0
    context_used = measured_used if measured_used > 0 else estimated_total
    source = context_display_source(comp) if measured_used > 0 else "local_estimate"
    # A single prompt can never exceed the model window; any excess is estimate drift.
    if context_max:
        context_used = min(context_used, context_max)

    return {
        "categories": [
            {"color": color, "id": category_id, "label": _category_label(category_id), "tokens": tokens_by_id[category_id]}
            for category_id, (color, _glyph_) in _CATEGORIES.items()
            if tokens_by_id[category_id] > 0 or category_id in _ALWAYS_REPORTED
        ],
        "context_max": context_max,
        "context_percent": max(0, min(100, round(context_used / context_max * 100))) if context_max else 0,
        "context_used": context_used,
        "context_source": source,
        "context_estimated": source != "provider_usage",
        "estimated_total": estimated_total,
        "model": getattr(agent, "model", "") or "",
    }


def compute_context_details(agent: Any) -> dict[str, Any]:
    """Expanded per-skill / per-toolset cost listing for ``/context all``.

    Reuses the ``hermes prompt-size`` attribution (index-line bytes from the
    live skills block; schema bytes via the registry's tool→toolset map).
    """
    tools = list(getattr(agent, "tools", None) or [])
    toolsets: dict[str, list[Any]] = {}
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        name = str((fn if isinstance(fn, dict) else tool).get("name") or "")
        group = name.split("_", 1)[0] if "_" in name else "builtin"
        toolsets.setdefault(group, []).append(tool)
    return {
        "skills": [],
        "toolsets": [
            {
                "toolset": name,
                "tool_count": len(items),
                "schema_tokens": _json_tokens(items),
            }
            for name, items in sorted(toolsets.items())
        ],
    }


# ── /context rendering (CLI + gateway) ──────────────────────────────────────
# Pure text renderers over the payload above. The gateway skips the glyph grid
# (monospace is not guaranteed on messaging platforms).


def render_context_grid(payload: dict[str, Any]) -> list[str]:
    """Glyph grid: 100 cells, one per percent of the context window; categories
    fill in declaration order, the remainder is free space."""
    payload = payload if isinstance(payload, dict) else {}
    context_max = _as_int(payload.get("context_max"))
    total_cells = _GRID_COLUMNS * _GRID_ROWS
    cells: list[str] = []
    if context_max > 0:
        for cat in _rows(payload.get("categories")):
            tokens = _as_int(cat.get("tokens"))
            # never render a nonzero category as invisible
            n = round(tokens / context_max * total_cells) or (1 if tokens > 0 else 0)
            cells.extend([_glyph(cat)] * n)
        cells = cells[:total_cells]
    cells.extend([_FREE_GLYPH] * (total_cells - len(cells)))
    return [" ".join(cells[row * _GRID_COLUMNS:(row + 1) * _GRID_COLUMNS]) for row in range(_GRID_ROWS)]


def render_context_category_lines(payload: dict[str, Any]) -> list[str]:
    """Render the 'Estimated usage by category' table as plain-text lines."""
    payload = payload if isinstance(payload, dict) else {}
    categories = _rows(payload.get("categories"))
    context_max = _as_int(payload.get("context_max"))
    estimated_total = _as_int(payload.get("estimated_total"))
    denom = context_max or estimated_total

    lines = [t("gateway.context.category_header")]
    if not categories:
        return [*lines, t("gateway.context.no_data_yet")]
    free_label = t("gateway.context.free_space")
    width = max(len(free_label), *(len(str(cat.get("label") or cat.get("id") or "")) for cat in categories))
    for cat in categories:
        tokens, label = _as_int(cat.get("tokens")), str(cat.get("label") or cat.get("id") or "")
        lines.append(t("gateway.context.category_row", glyph=_glyph(cat), label=f"{label:<{width}}",
                       tokens=f"{tokens:>9,}", pct=f"{tokens / denom * 100 if denom else 0.0:>5.1f}"))
    if context_max > 0:
        free = max(0, context_max - estimated_total)
        lines.append(t("gateway.context.category_row", glyph=_FREE_GLYPH, label=f"{free_label:<{width}}",
                       tokens=f"{free:>9,}", pct=f"{free / context_max * 100:>5.1f}"))
    return lines


def _toolset_row(group: dict[str, Any]) -> str:
    return t("gateway.context.toolset_row", toolset=f"{str(group.get('toolset') or ''):<24}",
             count=f"{_as_int(group.get('tool_count')):>3}",
             tokens=f"{_as_int(group.get('schema_tokens')):>8,}")


def _skill_row(entry: dict[str, Any]) -> str:
    name = str(entry.get("name") or "")
    if len(name) > 28:
        name = name[:27] + "…"
    md = entry.get("skill_md_tokens")
    md_str = f"~{_as_int(md):>8,}" if md is not None else f"{t('gateway.context.not_available'):>8}"
    return t("gateway.context.skill_row", name=f"{name:<28}",
             index_tokens=f"{_as_int(entry.get('index_tokens')):>6,}", md_tokens=md_str)


def _table(lines: list[str], title: str, rows: list[dict[str, Any]], fmt) -> None:
    """Append a titled, display-capped table (blank-separated from a preceding one)."""
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        return
    if lines:
        lines.append("")
    lines.append(title)
    lines.extend(fmt(row) for row in rows[:_DETAILS_TABLE_LIMIT])
    if len(rows) > _DETAILS_TABLE_LIMIT:
        lines.append(t("gateway.context.and_more", count=len(rows) - _DETAILS_TABLE_LIMIT))


def render_context_details_lines(details: dict[str, Any]) -> list[str]:
    """Render the expanded ``/context all`` per-skill / per-toolset tables."""
    details = details if isinstance(details, dict) else {}
    lines: list[str] = []
    _table(lines, t("gateway.context.toolsets_title"), _rows(details.get("toolsets")), _toolset_row)
    _table(lines, t("gateway.context.skills_title"), _rows(details.get("skills")), _skill_row)
    return lines


def render_context_breakdown_lines(
    payload: dict[str, Any],
    *,
    details: Optional[dict[str, Any]] = None,
    grid: bool = True,
) -> list[str]:
    """Full /context view. ``grid`` prepends the glyph grid (CLI; the gateway
    keeps its own gauge); ``details`` appends the expanded listings."""
    payload = payload if isinstance(payload, dict) else {}
    lines: list[str] = [*render_context_grid(payload), ""] if grid else []
    lines.extend(render_context_category_lines(payload))

    context_max = _as_int(payload.get("context_max"))
    if context_max > 0:
        used, pct = _as_int(payload.get("context_used")), _as_int(payload.get("context_percent"))
        mark = "~" if payload.get("context_estimated") else ""
        lines.extend(["", t("gateway.context.window_line", mark=mark, used=f"{used:,}", max=f"{context_max:,}", pct=pct)])
        source = payload.get("context_source")
        if source:
            source_key = str(source)
            # Known keys get a translated label; an unknown source is shown
            # verbatim instead of being turned into a missing catalogue key.
            source_label = (t(f"gateway.context.source.{source_key}")
                            if source_key in _CONTEXT_SOURCES else source_key)
            lines.append(t("gateway.context.source_line", source=source_label))

    if details is None:
        lines.extend(["", t("gateway.context.hint_all")])
    elif detail_lines := render_context_details_lines(details):
        lines.extend(["", *detail_lines])
    return lines


