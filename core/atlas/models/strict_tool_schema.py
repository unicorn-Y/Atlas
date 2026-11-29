"""Anthropic first-party strict tool-schema shaping (SUP-H04).

The Messages API accepts ``strict: true`` only on its first-party endpoint and
only for a JSON-Schema subset. ZCode folds the unsupported keywords into the
tool description instead of sending constraints the API may reject; this module
implements the same bounded transformation.

This is deliberately a pure function: callers pass an OpenAI-shaped tool entry
and get an Anthropic-shaped one back.
"""

from __future__ import annotations

from typing import Any, Mapping
from urllib.parse import urlsplit

# Keywords accepted inside strict Anthropic input schemas. Everything else is
# folded into the description so the model still sees the constraint.
_STRICT_SCHEMA_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties", "items",
    "enum", "const", "anyOf", "description", "title",
})
_STRICT_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})


def is_anthropic_first_party(provider: str | None, base_url: str | None) -> bool:
    """True only for the direct Anthropic API (never third-party relays)."""
    if str(provider or "").strip().lower() != "anthropic":
        return False
    if not base_url:
        return True
    try:
        host = (urlsplit(str(base_url)).hostname or "").lower()
    except ValueError:
        return False
    return host == "api.anthropic.com" or host.endswith(".anthropic.com")


def _fold_schema(
    schema: Any, path: str = "input", notes: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Return a strict-eligible schema copy plus folded constraint notes."""
    notes = notes if notes is not None else []
    if not isinstance(schema, Mapping):
        return schema, notes
    folded: dict[str, Any] = {}
    for key, value in schema.items():
        key_str = str(key)
        if key_str == "properties" and isinstance(value, Mapping):
            folded[key_str] = {
                str(name): _fold_schema(child, f"{path}.{name}", notes)[0]
                for name, child in value.items()
            }
        elif key_str == "items":
            folded[key_str] = _fold_schema(value, f"{path}[]", notes)[0]
        elif key_str in {"anyOf", "oneOf", "allOf"} and isinstance(value, list):
            # oneOf/allOf are outside the strict subset; fold the branch list
            # into the description and keep anyOf where supported.
            if key_str == "anyOf":
                folded[key_str] = [_fold_schema(item, f"{path}|anyOf", notes)[0] for item in value]
            else:
                notes.append({"path": path, "keyword": key_str, "value": value})
        elif key_str == "additionalProperties":
            if value is False:
                folded[key_str] = False
            else:
                notes.append({"path": path, "keyword": key_str, "value": value})
        elif key_str in _STRICT_SCHEMA_KEYWORDS:
            if key_str == "type" and isinstance(value, str) and value not in _STRICT_TYPES:
                notes.append({"path": path, "keyword": key_str, "value": value})
            else:
                folded[key_str] = value
        else:
            notes.append({"path": path, "keyword": key_str, "value": value})
    return folded, notes


def fold_strict_schema(schema: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Public wrapper used by tests and other wire adapters."""
    folded, notes = _fold_schema(dict(schema))
    return folded if isinstance(folded, dict) else dict(schema), notes


def _notes_text(notes: list[dict[str, Any]]) -> str:
    if not notes:
        return ""
    lines = ["Schema constraints (enforced by Atlas, not the provider):"]
    for note in notes:
        value = note.get("value")
        lines.append(f"- {note['path']} {note['keyword']}: {value!r}")
    return "\n".join(lines)


def prepare_anthropic_tool(
    entry: Mapping[str, Any],
    *,
    provider: str | None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Shape one Anthropic tool entry, enabling ``strict`` when eligible."""
    result = dict(entry)
    if not is_anthropic_first_party(provider, base_url):
        return result
    schema = result.get("input_schema")
    if not isinstance(schema, Mapping):
        return result
    folded, notes = fold_strict_schema(schema)
    if notes:
        description = str(result.get("description") or "")
        note_text = _notes_text(notes)
        result["description"] = f"{description}\n\n{note_text}".strip() if description else note_text
    result["input_schema"] = folded
    result["strict"] = True
    return result


__all__ = [
    "fold_strict_schema",
    "is_anthropic_first_party",
    "prepare_anthropic_tool",
]
