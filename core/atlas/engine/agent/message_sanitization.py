"""Message and tool-payload sanitization helpers (pure; wire-copy safe).

The identity helpers at the top were ported for SessionDB call/result pairing.
The repair helpers below cover the four highest-frequency 400/dead-turn classes:
tool names a strict endpoint rejects, truncated/invalid JSON tool arguments,
interrupted tool-call sequences with no result, and image parts a text-only
model refuses. Every function here returns copies — stored history keeps its
bytes, so a replay never re-sends a value that was only repaired for one wire.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_SURROGATE_RE = re.compile(r'[\ud800-\udfff]')


def _sanitize_surrogates(text: str) -> str:
    return text if text.isascii() else _SURROGATE_RE.sub('\ufffd', text)


def _tc_field(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def _expand_tool_id_variants(values: tuple[Any, ...]) -> frozenset[str]:
    """Return every wire spelling of a tool-call identifier and its aliases."""
    variants: set[str] = set()
    for raw in values:
        value = raw.strip() if isinstance(raw, str) else ""
        if value:
            variants.add(value)
            variants.update(part for part in (item.strip() for item in value.split("|")) if part)
    return frozenset(variants)


def tool_call_id_variants(tool_call: Any) -> frozenset[str]:
    """Return all pairing-id variants carried by a tool-call entry."""
    return _expand_tool_id_variants(
        tuple(_tc_field(tool_call, key) for key in ("call_id", "id", "response_item_id"))
    )


def tool_result_id_variants(tool_call_id: Any) -> frozenset[str]:
    """Return all matching variants for a role=tool ``tool_call_id``."""
    return _expand_tool_id_variants((tool_call_id,))


def coalesce_tool_call_id(tool_call: Any) -> str:
    for raw in (_tc_field(tool_call, "call_id"), _tc_field(tool_call, "id")):
        value = raw.strip() if isinstance(raw, str) else ""
        if value:
            return value.split("|", 1)[0].strip() or value
    return ""


# ---------------------------------------------------------------------------
# Tool-name coercion
# ---------------------------------------------------------------------------
# OpenAI / Anthropic / Responses all bound ``function.name`` to this pattern;
# one poisoned stored name (a shell command a weak model put in ``name``) 400s
# every later request on a strict endpoint.
_VALID_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INVALID_TOOL_NAME_FALLBACK = "invalid_tool_call"


def coerce_tool_name(name: Any, taken: Iterable[str] = ()) -> tuple[str, dict[str, str]]:
    """Coerce a *replayed* tool/function name to ``^[A-Za-z0-9_-]{1,64}$``.

    Returns ``(wire_name, rename_map)``. Valid names are returned as-is
    (identity — prompt-cache safe); invalid runs collapse to ``_`` and the
    result is cut at 64; empty/all-invalid become ``invalid_tool_call``.
    A name already present in ``taken`` (or produced by an earlier rename in
    this batch) gets a deterministic ``_2``/``_3`` suffix, never a random one.
    The rename map is ``{original_name: wire_name}`` (empty for identity) so a
    caller can map model-emitted names back to the registry.

    Never apply this to live tool *definitions* — schema names must match the
    dispatch registry; this is for names replayed from stored history.
    """
    taken_set = {str(item) for item in (taken or ()) if isinstance(item, str)}
    original = name if isinstance(name, str) else ""
    if original and _VALID_TOOL_NAME_RE.fullmatch(original):
        base = original
    else:
        cleaned = re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9_-]", "_", original.strip())).strip("_")
        base = cleaned[:64] or _INVALID_TOOL_NAME_FALLBACK
    candidate = base
    if candidate in taken_set:
        suffix_number = 2
        while True:
            suffix = f"_{suffix_number}"
            candidate = base[: 64 - len(suffix)] + suffix
            if candidate not in taken_set:
                break
            suffix_number += 1
    if candidate == original:
        return candidate, {}
    rename_map = {original: candidate} if original else {}
    return candidate, rename_map


# ---------------------------------------------------------------------------
# JSON tool-argument repair
# ---------------------------------------------------------------------------
_JSON_CLOSERS = {"{": "}", "[": "]"}


def _loads_ok(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except (json.JSONDecodeError, TypeError, ValueError):
        return False


def _escape_invalid_chars_in_json_strings(raw: str) -> str:
    """Escape literal control chars (0x00-0x1F) inside JSON string values as
    ``\\uXXXX`` (for local-model output mixing control chars with other
    malformations)."""
    out: list[str] = []
    in_string = False
    i = 0
    while i < len(raw):
        ch = raw[i]
        if in_string and ch == "\\" and i + 1 < len(raw):
            out.append(raw[i:i + 2])
            i += 2
            continue
        if ch == '"':
            in_string = not in_string
        out.append(f"\\u{ord(ch):04x}" if in_string and ord(ch) < 0x20 else ch)
        i += 1
    return "".join(out)


def _rebalance_json_closers(raw: str) -> str | None:
    """Close a JSON prefix's open braces/brackets in stack order, ignoring
    delimiters inside string values (``{"code": "}"}`` keeps one open brace).
    A closer that matches a deeper opener gets the missing inner closers
    inserted before it. ``None`` when the text ends inside an unterminated
    string — that content is unrecoverable and must not be guessed."""
    out: list[str] = []
    stack: list[str] = []
    in_string = False
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if in_string:
            if ch == "\\":
                out.append(raw[i:i + 2])
                i += 2
                continue
            if ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in _JSON_CLOSERS:
            stack.append(ch)
        elif ch in "}]" and ch in (_JSON_CLOSERS[opener] for opener in stack):
            while _JSON_CLOSERS[stack[-1]] != ch:
                out.append(_JSON_CLOSERS[stack.pop()])
            stack.pop()
        out.append(ch)
        i += 1
    if in_string:
        return None
    return "".join(out) + "".join(_JSON_CLOSERS[ch] for ch in reversed(stack))


def repair_tool_call_arguments(raw: Any) -> tuple[str, bool]:
    """Repair malformed tool-call argument JSON; ``("{}", True)`` if unrepairable.

    Fixes truncation, trailing commas, Python ``None``, literal control chars
    and misnested closers while leaving valid JSON byte-identical (second tuple
    element is ``False`` then). Never raises: a request must be able to go out
    even when the model produced garbage — the handler will reject the empty
    object and the model gets another turn.
    """
    if not isinstance(raw, str):
        return "{}", True
    stripped = raw.strip()
    if not stripped or stripped == "None":
        return "{}", True

    # Valid JSON is returned untouched (prompt/cache bytes preserved).
    try:
        json.loads(stripped)
        return raw, False
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    # Pass 0: strict=False accepts literal control chars inside strings (the
    # most common local-model case); re-serialise to wire-valid JSON.
    try:
        reserialised = json.dumps(json.loads(stripped, strict=False), separators=(",", ":"))
    except (json.JSONDecodeError, TypeError, ValueError):
        reserialised = None
    if reserialised is not None:
        return reserialised, reserialised != raw

    # Passes 2-4: strip trailing commas, close unclosed structures, trim excess
    # closers (bounded). Bracket counting is string-aware.
    fixed = re.sub(r",\s*([}\]])", r"\1", stripped)
    fixed = _rebalance_json_closers(fixed) or fixed
    for _ in range(50):
        if _loads_ok(fixed) or not (
            (fixed.endswith("}") and fixed.count("}") > fixed.count("{"))
            or (fixed.endswith("]") and fixed.count("]") > fixed.count("["))
        ):
            break
        fixed = fixed[:-1]
    if _loads_ok(fixed):
        logger.warning("repaired malformed tool_call arguments: %.80s -> %.80s", stripped, fixed)
        return fixed, True

    # Pass 5: escape control chars inside strings, then retry.
    escaped = _escape_invalid_chars_in_json_strings(fixed)
    if escaped != fixed and _loads_ok(escaped):
        logger.warning("repaired control-char tool_call arguments: %.80s -> %.80s", stripped, escaped)
        return escaped, True

    logger.warning("unrepairable tool_call arguments — replaced with empty object (was: %.200s)", stripped)
    return "{}", True


# ---------------------------------------------------------------------------
# Interrupted tool sequences
# ---------------------------------------------------------------------------
_INTERRUPTED_TOOL_RESULT = "[tool result unavailable: the call was interrupted]"


def close_interrupted_tool_sequence(messages: Any) -> list[dict]:
    """Close assistant tool calls that never received a result.

    A transcript that goes ``assistant(tool_calls) -> user`` (or ends) without
    every ``tool_call_id`` answered is rejected by strict providers (Gemini,
    Claude) or answered with a hallucinated continuation. Synthetic ``role:
    tool`` stubs are inserted right after the call's (possibly partial) result
    run so pairing is complete and alternation holds. Pure: returns a copy and
    never mutates ``messages``.
    """
    source = messages if isinstance(messages, list) else []
    out: list[Any] = [dict(message) if isinstance(message, dict) else message for message in source]
    index = 0
    while index < len(out):
        message = out[index]
        tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
        if not (isinstance(message, dict) and message.get("role") == "assistant"
                and isinstance(tool_calls, list) and tool_calls):
            index += 1
            continue
        call_ids = [
            cid for cid in (coalesce_tool_call_id(tc) for tc in tool_calls if isinstance(tc, dict)) if cid
        ]
        if not call_ids:
            index += 1
            continue
        cursor = index + 1
        answered: set[str] = set()
        while cursor < len(out) and isinstance(out[cursor], dict) and out[cursor].get("role") == "tool":
            answered.update(tool_result_id_variants(out[cursor].get("tool_call_id")))
            cursor += 1
        missing = [cid for cid in call_ids if not (tool_result_id_variants(cid) & answered)]
        if missing:
            stubs = [
                {"role": "tool", "tool_call_id": cid, "content": _INTERRUPTED_TOOL_RESULT}
                for cid in missing
            ]
            out[cursor:cursor] = stubs
            index = cursor + len(stubs)
            continue
        index += 1
    return out


# ---------------------------------------------------------------------------
# Image parts refused by a text-only model
# ---------------------------------------------------------------------------
_IMAGE_PART_TYPES = frozenset({"image_url", "image", "input_image"})
_IMAGE_PLACEHOLDER = "[image omitted: this model does not accept image input]"

#: Provider error bodies (lowercased substring) meaning "image/multimodal input
#: unsupported". The turn then strips images and retries text-only instead of
#: cascading into compression or wedging on retries.
_IMAGE_REJECTION_PHRASES: tuple[str, ...] = (
    "only 'text' content type is supported", "only text content type is supported",
    "image_url is not supported", "image content is not supported",
    "multimodal is not supported", "multimodal content is not supported", "multimodal input is not supported",
    "vision is not supported", "vision input is not supported",
    "does not support images", "does not support image input", "does not support multimodal",
    "does not support vision", "model does not support image",
    "unexpected item type in content",
    "image_url'. expected",
    "unknown variant `image_url`, expected `text`", "unknown variant image_url, expected text",
    "no endpoints found that support image input",
    "is not a multimodal model",
    "failed to decode image",
)
_IMAGE_REJECTION_STATUSES = frozenset({400, 404, 413, 415, 422})


def _is_image_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    return part.get("type") in _IMAGE_PART_TYPES or "image_url" in part or "image" in part


def _image_part_bytes(part: dict) -> int:
    """Approximate payload size of an image part (decoded bytes for base64)."""
    for key in ("b64_json", "data", "base64", "image_base64"):
        value = part.get(key)
        if isinstance(value, str) and value:
            return len(value) * 3 // 4
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        image_url = image_url.get("url")
    if isinstance(image_url, str):
        encoded = image_url.split(",", 1)[1] if image_url.startswith("data:") and "," in image_url else image_url
        return len(encoded) * 3 // 4 if image_url.startswith("data:") else len(encoded.encode("utf-8"))
    image = part.get("image")
    if isinstance(image, str):
        return len(image) * 3 // 4
    try:
        return len(json.dumps(part, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def strip_images_from_messages(messages: Any, max_image_bytes: int | None = None) -> list[dict]:
    """Wire copy with image parts replaced by a text placeholder.

    ``max_image_bytes`` limits the strip to oversized payloads (an endpoint
    that accepts small images but rejects large ones); ``None`` strips every
    image part. Messages are never removed: dropping a tool row orphans its
    ``tool_call_id`` and an empty user turn breaks alternation — both are 400s.
    """
    source = messages if isinstance(messages, list) else []
    out: list[dict] = []
    for message in source:
        if not isinstance(message, dict):
            out.append(message)
            continue
        wire = dict(message)
        content = wire.get("content")
        if isinstance(content, list):
            parts: list[Any] = []
            changed = False
            for part in content:
                if _is_image_part(part) and (
                    max_image_bytes is None or _image_part_bytes(part) > int(max_image_bytes)
                ):
                    parts.append({"type": "text", "text": _IMAGE_PLACEHOLDER})
                    changed = True
                else:
                    parts.append(part)
            if changed:
                wire["content"] = parts if parts else _IMAGE_PLACEHOLDER
        out.append(wire)
    return out


def looks_like_image_content_rejection(status: Any, error_text: Any) -> bool:
    """True when a provider response says image/multimodal input is unsupported."""
    try:
        code = int(status) if status is not None and str(status).strip().isdigit() else status
    except (TypeError, ValueError):
        code = status
    if code is not None and code not in _IMAGE_REJECTION_STATUSES:
        return False
    body = str(error_text or "").lower()
    return any(phrase in body for phrase in _IMAGE_REJECTION_PHRASES)


def maybe_strip_images_on_rejection(
    messages: Any, status: Any, error_text: Any, max_image_bytes: int | None = None,
) -> list[dict]:
    """Retried wire copy: stripped when the response is an image rejection, else a copy."""
    if looks_like_image_content_rejection(status, error_text):
        return strip_images_from_messages(messages, max_image_bytes=max_image_bytes)
    source = messages if isinstance(messages, list) else []
    return [dict(message) if isinstance(message, dict) else message for message in source]


