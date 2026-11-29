"""Preserve MCP tool-result metadata across Atlas' normalization boundary.

MCP Apps servers attach the page to render in a tool result's ``_meta.ui``
(SEP-1865), and MCP itself reserves ``_meta`` on every result and content
block. Several Atlas adapters used to rebuild results from only a fixed set of
fields (``content`` / ``is_error``), which silently discarded:

* result-level ``_meta`` (the ``ui.resourceUri`` entry point),
* per-content-block ``_meta``,
* ``structuredContent``,
* presentation hints carried as ``outputContract.presentation_meta``,
* and any newer/unknown result field a server sends.

The helpers here are shared by :mod:`atlas.mcp.legacy_client` and
:mod:`atlas.mcp.client`. They only normalize values into JSON-compatible data;
they never invent fields and keep unknown keys intact. Meta is parsed as
untrusted server output, so depth is bounded.
"""

from __future__ import annotations

import base64
import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

#: Tool metadata is untrusted. Deeply nested payloads are truncated rather
#: than walked without bound.
MAX_META_DEPTH = 12

#: Result keys handled explicitly by the MCP call-result parsers.
STANDARD_RESULT_KEYS = frozenset({
    "content",
    "structuredContent",
    "structured_content",
    "isError",
    "is_error",
    "_meta",
    "meta",
    "resultType",
    "result_type",
})


def jsonable(value: Any, *, depth: int = 0) -> Any:
    """Return a JSON-compatible copy of *value* without dropping mapping keys."""
    if depth > MAX_META_DEPTH:
        return "[depth-limited]"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Mapping):
        return {
            str(key): jsonable(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [jsonable(item, depth=depth + 1) for item in value]
    if isinstance(value, (set, frozenset)):
        return [jsonable(item, depth=depth + 1) for item in sorted(value, key=str)]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return jsonable(dataclasses.asdict(value), depth=depth + 1)
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        try:
            dumped = dumper(by_alias=True, mode="json", exclude_none=True)
        except TypeError:
            try:
                dumped = dumper()
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                return str(value)
        return jsonable(dumped, depth=depth + 1)
    return str(value)


def object_mapping(value: Any) -> dict[str, Any] | None:
    """Read a mapping-like object as a plain dict, or ``None`` when unsupported.

    Deliberately avoids attribute probing beyond the documented value shapes:
    test doubles (``MagicMock``) must never leak synthetic attributes into a
    tool result.
    """
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {str(key): item for key, item in dataclasses.asdict(value).items()}
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        try:
            dumped = dumper(by_alias=True, mode="json", exclude_none=True)
        except TypeError:
            try:
                dumped = dumper()
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                return None
        if isinstance(dumped, Mapping):
            return {str(key): item for key, item in dumped.items()}
    # SimpleNamespace covers lightweight SDK-shaped fixtures without accepting
    # arbitrary objects (whose __dict__ may hold internals).
    if type(value).__name__ == "SimpleNamespace" and isinstance(
        getattr(value, "__dict__", None), dict,
    ):
        return {str(key): item for key, item in vars(value).items()}
    return None


def normalize_meta(value: Any) -> dict[str, Any] | None:
    """Normalize one ``_meta`` value into a JSON-compatible dict."""
    mapping = object_mapping(value)
    if mapping is None:
        return None
    return {str(key): jsonable(item) for key, item in mapping.items()}


def result_meta(value: Any) -> dict[str, Any] | None:
    """Return the result-level ``_meta`` from a mapping or SDK result object."""
    mapping = object_mapping(value)
    if mapping is not None:
        raw = mapping.get("_meta")
        if raw is None:
            raw = mapping.get("meta")
        return normalize_meta(raw)
    raw = getattr(value, "meta", None)
    if raw is None:
        raw = getattr(value, "_meta", None)
    return normalize_meta(raw)


def _is_mock_value(value: Any) -> bool:
    """True for unittest mock objects, which synthesize any attribute."""
    return type(value).__module__.startswith("unittest.mock")


def result_structured_content(value: Any) -> Any:
    """Return ``structuredContent`` from a mapping or SDK result object."""
    mapping = object_mapping(value)
    if mapping is not None:
        raw = mapping.get("structuredContent")
        if raw is None:
            raw = mapping.get("structured_content")
    else:
        raw = getattr(value, "structured_content", None)
        if raw is None:
            raw = getattr(value, "structuredContent", None)
    if raw is None or _is_mock_value(raw):
        return None
    # Only accept real structured JSON values / SDK models, never a test
    # double's synthetic attribute.
    if isinstance(raw, (Mapping, list, tuple, str, int, float, bool)):
        return jsonable(raw)
    if callable(getattr(raw, "model_dump", None)) or dataclasses.is_dataclass(raw):
        return jsonable(raw)
    return None


def result_extra_fields(
    value: Any, *, known: frozenset[str] = STANDARD_RESULT_KEYS,
) -> dict[str, Any]:
    """Return every non-standard field as JSON-compatible data."""
    mapping = object_mapping(value)
    if mapping is None:
        return {}
    return {
        str(key): jsonable(item)
        for key, item in mapping.items()
        if str(key) not in known
    }


def presentation_meta_from_fields(fields: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract an embedded ``outputContract.presentation_meta`` object."""
    for key in ("outputContract", "output_contract"):
        contract = object_mapping(fields.get(key))
        if contract is None:
            continue
        for meta_key in ("presentation_meta", "presentationMeta"):
            meta = normalize_meta(contract.get(meta_key))
            if meta:
                return meta
    for key in ("presentation_meta", "presentationMeta"):
        meta = normalize_meta(fields.get(key))
        if meta:
            return meta
    return None


def merge_content_meta(
    content: Sequence[dict[str, Any]],
    meta: Mapping[str, Any] | None,
    *,
    fallback: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Carry result-level meta on each content block.

    ``tool.completed`` exposes the MCP result to the conversation UI as its
    content-block list, not as the full result object. Promoting the
    result-level ``_meta`` onto the blocks is what makes ``_meta.ui`` visible
    to the plugin-page renderer. A block's own ``_meta`` wins on conflicts.
    """
    effective: dict[str, Any] = {}
    if fallback:
        effective.update({str(key): jsonable(item) for key, item in fallback.items()})
    if meta:
        effective.update({str(key): jsonable(item) for key, item in meta.items()})
    if not effective:
        return list(content)
    merged: list[dict[str, Any]] = []
    for block in content:
        copy = dict(block)
        existing = normalize_meta(copy.get("_meta"))
        copy["_meta"] = {**effective, **existing} if existing else dict(effective)
        merged.append(copy)
    return merged
