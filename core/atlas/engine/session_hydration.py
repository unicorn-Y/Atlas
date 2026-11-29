"""SUP-G06: cold-resume hydration of a durable session history.

ZCode parity modules this ports (Apache-2.0):
``session-history-hydrator.ts`` (``hydrateMessageHistoryFromSession``),
``read-file-state-hydrator.ts`` (``hydrateReadFileStateFromSession``),
``tool-part-order.ts`` (``selectToolPartsForHistory``),
``tool-search-hydration.ts`` (``hydrateToolSearchContent``),
``file-part-hydration.ts`` (``filePartToContentBlock``), and
``message-history-usage.ts`` (``persistedTokenUsageBaseline``).

Atlas stores the same evidence in different shapes: transcript rows are
OpenAI-style dicts, read-file versions live in SessionDB metadata (written by
``atlas.fs.observation_policy``), and token usage lives in
``session_model_usage``.  Everything in this module is a pure projection over
persisted data except the ``*_from_session`` readers, which only read
SessionDB (plus an optional in-memory ``EditManager`` restore).
"""

from __future__ import annotations

import base64
import copy
import json
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "READ_FILE_TOOL_NAMES",
    "TOOL_SEARCH_TOOL_NAMES",
    "canonical_tool_part_order",
    "file_part_to_content_block",
    "hydrate_file_parts_in_message",
    "hydrate_message_history_from_session",
    "hydrate_read_file_state_from_session",
    "hydrate_session_history",
    "hydrate_tool_search_content",
    "hydrate_tool_search_state_from_session",
    "persisted_token_usage_baseline",
    "read_file_state_from_messages",
    "read_persisted_token_usage_baseline",
    "select_tool_parts_for_history",
    "tool_search_state_from_messages",
]

READ_FILE_TOOL_NAMES = frozenset(
    {
        "read",
        "read_file",
        "local_file",
        "filesystem__read_text_file",
    }
)
TOOL_SEARCH_TOOL_NAMES = frozenset(
    {
        "tool_search",
        "toolsearch",
        "local_tool_search",
        "localtoolsearch",
    }
)

_IMAGE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "image/avif",
        "image/heic",
        "image/bmp",
    }
)
_VIDEO_MIMES = frozenset({"video/mp4", "video/webm", "video/quicktime"})
_PDF_MIMES = frozenset({"application/pdf"})
_ORDER_KEYS = ("blockIndex", "block_index", "declarationIndex", "declaration_index", "index")
_FAILED_STATES = frozenset({"failed", "denied", "not_started", "unknown", "cancelled"})


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _metadata(message: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for key in ("display_metadata", "metadata"):
        metadata = message.get(key)
        if isinstance(metadata, Mapping):
            values.update(metadata)
    return values


def _message_calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    values = message.get("tool_calls")
    if not isinstance(values, list):
        values = _metadata(message).get("tool_calls")
    return [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []


def _call_id(call: Mapping[str, Any]) -> str:
    function = call.get("function")
    function = function if isinstance(function, Mapping) else {}
    return str(
        call.get("id")
        or call.get("callID")
        or call.get("callId")
        or call.get("tool_call_id")
        or function.get("id")
        or ""
    )


def _call_name(call: Mapping[str, Any]) -> str:
    function = call.get("function")
    function = function if isinstance(function, Mapping) else {}
    return str(call.get("name") or function.get("name") or "")


def _call_arguments(call: Mapping[str, Any]) -> dict[str, Any]:
    function = call.get("function")
    arguments = function.get("arguments") if isinstance(function, Mapping) else None
    if arguments is None:
        arguments = call.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except (TypeError, ValueError):
            arguments = None
    return dict(arguments) if isinstance(arguments, Mapping) else {}


def _message_tool_call_id(message: Mapping[str, Any]) -> str:
    value = message.get("tool_call_id")
    if value:
        return str(value)
    return str(_metadata(message).get("tool_call_id") or "")


def _message_tool_name(message: Mapping[str, Any]) -> str:
    for key in ("tool_name", "name"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("tool_name", "name"):
        value = _metadata(message).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _is_tool_search_name(name: Any) -> bool:
    return str(name or "").strip().lower().replace("-", "_") in TOOL_SEARCH_TOOL_NAMES


def _is_read_tool(name: Any) -> bool:
    return str(name or "").strip().lower() in READ_FILE_TOOL_NAMES


def _numeric_order(value: Mapping[str, Any]) -> int | None:
    for key in _ORDER_KEYS:
        candidate = value.get(key)
        if type(candidate) is int:
            return candidate
    return None


def select_tool_parts_for_history(parts: Iterable[Any]) -> list[dict[str, Any]]:
    """Canonical tool-part selection (ZCode ``selectToolPartsForHistory``).

    * duplicate call ids keep the **last** declaration (a later part is the
      authoritative snapshot after streaming deltas),
    * when every surviving part carries a numeric block index the list is
      sorted by it; otherwise declaration order is preserved,
    * non-object entries are ignored.
    """
    valid = [dict(item) for item in parts if isinstance(item, Mapping)]
    if not valid:
        return []
    last_index: dict[str, int] = {}
    for index, part in enumerate(valid):
        call_id = _call_id(part)
        if call_id:
            last_index[call_id] = index
    selected = [
        part
        for index, part in enumerate(valid)
        if not _call_id(part) or last_index.get(_call_id(part)) == index
    ]
    orders = [_numeric_order(part) for part in selected]
    if orders and all(order is not None for order in orders):
        selected = [
            part
            for _, part in sorted(
                zip(orders, selected),
                key=lambda item: (item[0], item[1].get("_order_hint", 0)),
            )
        ]
    return selected


def canonical_tool_part_order(messages: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return messages with canonical tool-call ordering and paired results.

    Uses the existing kernel repair projection (``normalize_tool_results``) so
    the one pairing contract is not re-implemented, then applies the tool-part
    selection order above.  Invalid histories are returned unchanged rather
    than dropping evidence; the kernel's repair pass still owns the tail.
    """
    from atlas.engine.kernel.repair import ToolHistoryError, normalize_tool_results

    source: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        item = copy.deepcopy(dict(message))
        if item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list):
            selected = select_tool_parts_for_history(item["tool_calls"])
            if selected:
                item["tool_calls"] = selected
        source.append(item)
    try:
        return normalize_tool_results(
            source,
            require_complete=False,
            drop_orphan_results=True,
        )
    except (ToolHistoryError, ValueError, TypeError, KeyError):
        return source


# ---------------------------------------------------------------------------
# File parts -> provider content blocks
# ---------------------------------------------------------------------------


def _mime_of(part: Mapping[str, Any]) -> str:
    for key in ("mime", "mimeType", "mime_type", "media_type", "mediaType"):
        value = part.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    for nested_key in ("file", "source"):
        nested = part.get(nested_key)
        if isinstance(nested, Mapping):
            for key in ("mime", "mimeType", "mime_type", "media_type"):
                value = nested.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip().lower()
    return ""


def _name_of(part: Mapping[str, Any]) -> str:
    for key in ("filename", "name", "fileName", "file_name", "title"):
        value = part.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value).name
    for nested_key in ("file", "source"):
        nested = part.get(nested_key)
        if isinstance(nested, Mapping):
            for key in ("filename", "name", "fileName", "path"):
                value = nested.get(key)
                if isinstance(value, str) and value.strip():
                    return Path(value).name
    return ""


def _data_url_of(part: Mapping[str, Any]) -> str:
    """Best-effort data URL / inline content for one file part."""
    candidates: list[Any] = [
        part.get("url"),
        part.get("data"),
        part.get("file_data"),
        part.get("content"),
        part.get("dataUrl"),
        part.get("data_url"),
    ]
    for nested_key in ("file", "source"):
        nested = part.get(nested_key)
        if isinstance(nested, Mapping):
            candidates.extend(
                [
                    nested.get("url"),
                    nested.get("data"),
                    nested.get("file_data"),
                ]
            )
            text = nested.get("text")
            if isinstance(text, Mapping):
                candidates.append(text.get("value"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            text = candidate.strip()
            if text.startswith(("data:", "http://", "https://", "atlas-attachment://")):
                return text
            if text:
                return text
    return ""


def _decode_text_data_url(value: str) -> str | None:
    if not value.startswith("data:"):
        return None
    header, separator, payload = value.partition(",")
    if not separator or "base64" not in header.lower():
        return None
    try:
        return base64.b64decode(payload).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return None


def file_part_to_content_block(part: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert one persisted file part to a provider content block.

    Already-provider-shaped blocks (``text`` / ``image_url`` / ``input_image``
    / ``video_url`` / ``input_video`` / OpenAI ``file``) pass through unchanged.
    ZCode-style file parts (``type: "file"`` with ``mime`` + ``data``/``url``)
    become image/video/file/text blocks; unknown types degrade to a visible
    text placeholder instead of disappearing from history.
    """
    if not isinstance(part, Mapping):
        return None
    block = dict(part)
    block_type = str(block.get("type") or "").strip().lower()
    if block_type == "text" and isinstance(block.get("text"), str):
        return block
    if block_type in {"image_url", "input_image", "video_url", "input_video"}:
        return block
    if block_type == "input_file":
        # Atlas persists both ``file`` and ``input_file`` provider blocks; both
        # are already valid wire shapes and must reach attachment resolution
        # untouched rather than becoming a placeholder.
        return block
    if block_type == "file" and (
        isinstance(block.get("file"), Mapping) or "file_data" in block or "file_id" in block
    ):
        return block

    mime = _mime_of(block)
    name = _name_of(block)
    data = _data_url_of(block)
    if not mime and not data:
        return None

    if mime in _IMAGE_MIMES or mime.startswith("image/"):
        if data:
            return {"type": "image_url", "image_url": {"url": data}}
        return {"type": "text", "text": f"[Attached image: {name or 'image'}]"}
    if mime in _VIDEO_MIMES or mime.startswith("video/"):
        if data:
            return {"type": "video_url", "video_url": {"url": data}}
        return {"type": "text", "text": f"[Attached video: {name or 'video'}]"}
    if mime in _PDF_MIMES:
        if data:
            return {
                "type": "file",
                "file": {
                    "filename": name or "document.pdf",
                    "file_data": data,
                },
            }
        return {"type": "text", "text": f"[Attached PDF: {name or 'document.pdf'}]"}
    if mime.startswith("text/"):
        text = block.get("text")
        if not isinstance(text, str):
            for key in ("content", "data", "file_data"):
                candidate = block.get(key)
                if (
                    isinstance(candidate, str)
                    and candidate
                    and not candidate.startswith(
                        ("data:", "http://", "https://", "atlas-attachment://")
                    )
                ):
                    text = candidate
                    break
        if not isinstance(text, str):
            text = _decode_text_data_url(data)
        return {
            "type": "text",
            "text": text if isinstance(text, str) else f"[Attached file: {name or mime}]",
        }

    label = name or mime or "file"
    return {"type": "text", "text": f"[Attached {mime or 'file'}: {label}]"}


def hydrate_file_parts_in_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """Project a message's file parts onto provider content blocks."""
    item = copy.deepcopy(dict(message))
    content = item.get("content")
    if isinstance(content, list):
        projected: list[Any] = []
        for block in content:
            if isinstance(block, Mapping):
                converted = file_part_to_content_block(block)
                projected.append(converted if converted is not None else copy.deepcopy(dict(block)))
            else:
                projected.append(copy.deepcopy(block))
        item["content"] = projected
    return item


# ---------------------------------------------------------------------------
# Tool-search content / announcement hydration
# ---------------------------------------------------------------------------


def hydrate_tool_search_content(value: Any) -> list[dict[str, Any]] | None:
    """Validate persisted ToolSearch content (ZCode ``hydrateToolSearchContent``).

    Accepts a JSON string or an already-decoded array of exactly:
    ``{"type": "text", "text": str}`` or
    ``{"type": "tool_reference", "toolName": str}``.  Returns ``None`` for the
    legacy/invalid shape so callers can keep the original tool result.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, list) or not value:
        return None
    output: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            return None
        item_type = item.get("type")
        if item_type == "text":
            if not isinstance(item.get("text"), str):
                return None
            output.append({"type": "text", "text": item["text"]})
        elif item_type == "tool_reference":
            name = item.get("toolName")
            if not isinstance(name, str) or not name.strip():
                return None
            output.append({"type": "tool_reference", "toolName": name.strip()})
        else:
            return None
    return output


def _tool_references_as_text(blocks: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "tool_reference":
            converted.append(
                {
                    "type": "text",
                    "text": f"[Tool available: {block.get('toolName')}]",
                }
            )
        else:
            converted.append(dict(block))
    return converted


def _hydrate_tool_search_message(message: dict[str, Any]) -> dict[str, Any]:
    if not _is_tool_search_name(_message_tool_name(message)):
        return message
    content = message.get("content")
    blocks = hydrate_tool_search_content(content)
    if blocks is not None:
        message["content"] = _tool_references_as_text(blocks)
    return message


def _tool_search_mode_from_name(name: str) -> str | None:
    text = name.lower()
    if "local" in text:
        return "local"
    if "native" in text:
        return "native"
    return None


def _json_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None
    return None


def tool_search_state_from_messages(messages: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Reconstruct tool-search announcement + discovered-tool state from history."""
    added: set[str] = set()
    removed: set[str] = set()
    readded: set[str] = set()
    discovered: dict[str, dict[str, Any]] = {}
    loaded: list[str] = []
    called = False
    mode: str | None = None

    def merge_announcement(value: Any) -> None:
        nonlocal called
        announcement = _json_dict(value)
        if announcement is None:
            return
        called = True
        for key, target in (
            ("addedNames", added),
            ("removedNames", removed),
            ("readdedNames", readded),
        ):
            values = announcement.get(key)
            if isinstance(values, list):
                target.update(str(item) for item in values if isinstance(item, str) and item)

    for message in messages:
        if not isinstance(message, Mapping):
            continue
        metadata = _metadata(message)
        merge_announcement(metadata.get("tool_search_announcement"))
        delivery = _json_dict(metadata.get("tool_search_delivery"))
        if isinstance(delivery, Mapping):
            merge_announcement(delivery.get("announcement"))
            discovered.update(
                {
                    str(name): dict(record)
                    for name, record in (delivery.get("tools") or {}).items()
                    if isinstance(name, str) and isinstance(record, Mapping)
                }
            )
        role = str(message.get("role") or "")
        if role == "assistant":
            for call in _message_calls(message):
                name = _call_name(call)
                if _is_tool_search_name(name):
                    called = True
                    mode = mode or _tool_search_mode_from_name(name) or "local"
                    call_id = _call_id(call)
                    if call_id and call_id not in loaded:
                        loaded.append(call_id)
        elif role in {"tool", "tool_result"}:
            name = _message_tool_name(message)
            if not _is_tool_search_name(name):
                continue
            called = True
            mode = mode or _tool_search_mode_from_name(name) or "local"
            content = message.get("content")
            payload = _json_dict(content)
            if payload is not None:
                tools = payload.get("tools")
                if isinstance(tools, Mapping):
                    for tool_name, record in tools.items():
                        if isinstance(tool_name, str) and tool_name:
                            discovered[tool_name] = (
                                dict(record) if isinstance(record, Mapping) else {}
                            )
                results = payload.get("results")
                if isinstance(results, list):
                    for result in results:
                        if isinstance(result, Mapping):
                            matches = result.get("matches")
                            if isinstance(matches, list):
                                added.update(
                                    str(item) for item in matches if isinstance(item, str) and item
                                )
            blocks = hydrate_tool_search_content(content)
            if blocks:
                added.update(
                    str(block.get("toolName"))
                    for block in blocks
                    if block.get("type") == "tool_reference" and block.get("toolName")
                )

    added.update(discovered)
    readded.intersection_update(added)
    return {
        "called": called,
        "mode": mode,
        "announcement": {
            "addedNames": sorted(added),
            "removedNames": sorted(removed - added),
            "readdedNames": sorted(readded),
        },
        "discovered": {name: discovered[name] for name in sorted(discovered)},
        "loadedToolCallIds": loaded,
    }


def hydrate_tool_search_state_from_session(
    home: str | os.PathLike[str],
    conversation_id: str,
    *,
    messages: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Restore the tool-search announcement and discovered-tool state.

    The durable transcript already carries every ``tool_search`` result; this
    read-side projection rebuilds the same announcement/discovery view a live
    process would hold (ZCode ``hydrateToolSearchContent`` +
    ``collectToolSearchHistory``).
    """
    from atlas.engine.session_sync import read_session_all_messages

    transcript = (
        list(messages)
        if messages is not None
        else read_session_all_messages(
            home,
            conversation_id,
        )
    )
    return tool_search_state_from_messages(transcript)


# ---------------------------------------------------------------------------
# Read-file state hydration
# ---------------------------------------------------------------------------


def _normalize_path(value: str, workspace: str | None) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute() and workspace:
        path = Path(workspace).expanduser() / path
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def _is_full_read(arguments: Mapping[str, Any]) -> bool:
    try:
        offset = int(arguments.get("offset") or 0)
    except (TypeError, ValueError):
        offset = 0
    limit = arguments.get("limit")
    if arguments.get("byte_offset") is not None or arguments.get("byte_limit") is not None:
        try:
            byte_offset = int(arguments.get("byte_offset") or 0)
        except (TypeError, ValueError):
            byte_offset = 0
        return byte_offset == 0 and arguments.get("byte_limit") is None
    return offset <= 1 and limit is None


def read_file_state_from_messages(
    messages: Iterable[Mapping[str, Any]],
    *,
    observations: Mapping[str, Any] | Callable[[str], Any] | None = None,
    workspace: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Project completed full-file reads from model history into read state.

    The result maps the canonical path to ``{path, version, read_at,
    source_tool, complete, call_id}``.  *observations* optionally supplies the
    durable version token already persisted by the read tool; without it the
    record still marks the file as read (version ``None``).
    """
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        for call in _message_calls(message):
            call_id = _call_id(call)
            if call_id:
                calls[call_id] = (_call_name(call), _call_arguments(call))

    state: dict[str, dict[str, Any]] = {}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if str(message.get("role") or "") not in {"tool", "tool_result"}:
            continue
        call_id = _message_tool_call_id(message)
        owner = calls.get(call_id)
        if owner is None:
            continue
        name, arguments = owner
        if not _is_read_tool(name):
            continue
        if str(name).lower() == "local_file" and str(arguments.get("action") or "read") != "read":
            continue
        path_value = arguments.get("path") or arguments.get("file_path")
        if not isinstance(path_value, str) or not path_value.strip():
            continue
        metadata = _metadata(message)
        if (
            message.get("is_error")
            or str(metadata.get("receipt_state") or "").lower() in _FAILED_STATES
        ):
            continue
        path = _normalize_path(path_value, workspace)
        version = None
        if callable(observations):
            try:
                version = observations(path)
            except Exception:  # noqa: BLE001 - an absent observation is not fatal
                version = None
        elif isinstance(observations, Mapping):
            version = observations.get(path)
        if version is None:
            for key in ("file_version", "version", "observation"):
                candidate = metadata.get(key)
                if isinstance(candidate, Mapping):
                    version = dict(candidate)
                    break
        timestamp = message.get("timestamp") or message.get("created_at")
        state[path] = {
            "path": path,
            "version": version,
            "read_at": timestamp,
            "source_tool": name,
            "complete": _is_full_read(arguments),
            "call_id": call_id,
        }
    return state


def hydrate_read_file_state_from_session(
    home: str | os.PathLike[str],
    conversation_id: str,
    edit_manager: Any = None,
    *,
    messages: Iterable[Mapping[str, Any]] | None = None,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Restore read-file state for a cold resume.

    Durable version tokens come from SessionDB (``record_file_observation``).
    When *edit_manager* is supplied, each complete read whose live file still
    matches its recorded version is restored into the editor's read snapshots,
    so a cold process can edit a previously-read file without a fake
    ``READ_REQUIRED`` refusal.  Stale files stay unread (the edit guard then
    asks for a fresh read exactly like ZCode's ``STALE_FILE`` path).
    """
    from atlas.engine.session_sync import read_session_model_messages

    transcript = (
        list(messages)
        if messages is not None
        else read_session_model_messages(
            home,
            conversation_id,
        )
    )
    if workspace is None and edit_manager is not None:
        workspace = str(getattr(edit_manager, "workspace", "") or "")
    records = read_file_state_from_messages(
        transcript,
        observations=lambda path: _read_observation(home, conversation_id, path),
        workspace=workspace,
    )
    restored = 0
    skipped = 0
    if edit_manager is not None:
        for record in records.values():
            if not record.get("complete") or not isinstance(record.get("version"), Mapping):
                continue
            try:
                if edit_manager.restore_read_state(record["path"], record["version"]):
                    restored += 1
                else:
                    skipped += 1
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                skipped += 1
    return {"files": records, "restored_count": restored, "skipped_stale_count": skipped}


def _read_observation(
    home: str | os.PathLike[str], conversation_id: str, path: str
) -> dict[str, Any] | None:
    from atlas.engine.session_sync import get_file_observation

    return get_file_observation(home, conversation_id, path)


# ---------------------------------------------------------------------------
# Persisted token usage baseline
# ---------------------------------------------------------------------------


def _positive_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _non_negative_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number >= 0 else 0


def _usage_from_mapping(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize one provider usage row; ``None`` when it carries no numbers."""
    input_tokens = _positive_int(
        row.get("input_tokens")
        if row.get("input_tokens") is not None
        else row.get("prompt_tokens")
        if row.get("prompt_tokens") is not None
        else row.get("inputTokens")
        if row.get("inputTokens") is not None
        else row.get("input")
    )
    output_tokens = _non_negative_int(
        row.get("output_tokens")
        if row.get("output_tokens") is not None
        else row.get("completion_tokens")
        if row.get("completion_tokens") is not None
        else row.get("outputTokens")
        if row.get("outputTokens") is not None
        else row.get("output")
    )
    total_tokens = _non_negative_int(
        row.get("total_tokens")
        if row.get("total_tokens") is not None
        else row.get("totalTokens")
        if row.get("totalTokens") is not None
        else row.get("total")
    )
    cache = row.get("cache")
    cache = cache if isinstance(cache, Mapping) else {}
    cache_read = _non_negative_int(
        row.get("cache_read_tokens")
        if row.get("cache_read_tokens") is not None
        else row.get("cacheReadTokens")
        if row.get("cacheReadTokens") is not None
        else cache.get("read")
    )
    cache_write = _non_negative_int(
        row.get("cache_write_tokens")
        if row.get("cache_write_tokens") is not None
        else row.get("cacheWriteTokens")
        if row.get("cacheWriteTokens") is not None
        else cache.get("write")
    )
    reasoning = _non_negative_int(
        row.get("reasoning_tokens")
        if row.get("reasoning_tokens") is not None
        else row.get("reasoningTokens")
    )
    if input_tokens <= 0 and output_tokens <= 0 and cache_read <= 0 and cache_write <= 0:
        return None
    context_usage = (
        input_tokens + output_tokens
        if output_tokens > 0
        else (total_tokens if total_tokens >= input_tokens else input_tokens)
    )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": reasoning,
        "context_usage_tokens": context_usage,
    }


def persisted_token_usage_baseline(usage: Any) -> dict[str, Any] | None:
    """Pure cold-resume usage baseline (ZCode ``persistedTokenUsageBaseline``).

    Accepts a single usage mapping, a list of per-call rows (the Atlas kernel
    shape), or ``{"usage": [...]}``.  The newest row with a positive input
    count is the current-context baseline; older rows are not summed into it.
    """
    if usage is None:
        return None
    if isinstance(usage, Mapping) and isinstance(usage.get("usage"), list):
        usage = usage["usage"]
    if isinstance(usage, Mapping):
        return _usage_from_mapping(usage)
    if isinstance(usage, (list, tuple)):
        for row in reversed(usage):
            if isinstance(row, Mapping):
                baseline = _usage_from_mapping(row)
                if baseline is not None and baseline["input_tokens"] > 0:
                    return baseline
        for row in reversed(usage):
            if isinstance(row, Mapping):
                baseline = _usage_from_mapping(row)
                if baseline is not None:
                    return baseline
        return None
    return None


def _session_lineage(db: Any, session_id: str) -> list[str]:
    try:
        rows = db._read_all(
            "WITH RECURSIVE lineage(id, depth) AS ("
            "  SELECT ?, 0"
            "  UNION ALL"
            "  SELECT s.parent_session_id, l.depth + 1 FROM sessions s"
            "  JOIN lineage l ON s.id = l.id"
            "  WHERE s.parent_session_id IS NOT NULL AND l.depth < 32"
            ") SELECT id FROM lineage",
            (str(session_id),),
        )
        return [str(row[0]) for row in rows if row and row[0]]
    except Exception:  # noqa: BLE001 - lineage is an optimization; single id is valid
        return [str(session_id)]


def read_persisted_token_usage_baseline(
    home: str | os.PathLike[str],
    conversation_id: str,
) -> dict[str, Any] | None:
    """Read the cold-start usage baseline from ``session_model_usage``.

    The returned mapping keeps both the latest call's context figures and the
    lineage totals, so a resumed run can show ``usage`` before its first model
    request instead of starting from an invisible zero.
    """
    from atlas.engine.session_sync import _open_db

    session_id = str(conversation_id or "").strip()
    if not session_id:
        return None
    with _open_db(home) as db:
        lineage = _session_lineage(db, session_id)
        placeholders = ",".join("?" for _ in lineage)
        last = db._read_one(
            "SELECT model, billing_provider, input_tokens, output_tokens, "
            "       cache_read_tokens, cache_write_tokens, reasoning_tokens, "
            "       api_call_count, last_seen "
            f"FROM session_model_usage WHERE session_id IN ({placeholders}) AND task = '' "
            "ORDER BY COALESCE(last_seen, 0) DESC, rowid DESC LIMIT 1",
            tuple(lineage),
        )
        totals = db._read_one(
            "SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
            "       COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0), "
            "       COALESCE(SUM(reasoning_tokens), 0), COALESCE(SUM(api_call_count), 0) "
            f"FROM session_model_usage WHERE session_id IN ({placeholders}) AND task = ''",
            tuple(lineage),
        )
        session_row = db._read_one(
            "SELECT model, billing_provider, input_tokens, output_tokens, "
            "       cache_read_tokens, cache_write_tokens, reasoning_tokens, api_call_count "
            "FROM sessions WHERE id = ?",
            (session_id,),
        )
    baseline_source: Mapping[str, Any] | None = dict(last) if last is not None else None
    if baseline_source is None or _positive_int(baseline_source.get("input_tokens")) <= 0:
        if session_row is not None and _positive_int(dict(session_row).get("input_tokens")) > 0:
            baseline_source = dict(session_row)
    baseline = _usage_from_mapping(baseline_source) if baseline_source is not None else None
    if baseline is None:
        return None
    total_values = tuple(totals) if totals is not None else (0, 0, 0, 0, 0, 0)
    baseline.update(
        {
            "total_input_tokens": _non_negative_int(total_values[0]),
            "total_output_tokens": _non_negative_int(total_values[1]),
            "total_cache_read_tokens": _non_negative_int(total_values[2]),
            "total_cache_write_tokens": _non_negative_int(total_values[3]),
            "total_reasoning_tokens": _non_negative_int(total_values[4]),
            "total_api_call_count": _non_negative_int(total_values[5]),
            "model": str((baseline_source or {}).get("model") or ""),
            "provider": str((baseline_source or {}).get("billing_provider") or ""),
            "source": "session_model_usage" if last is not None else "sessions",
        }
    )
    return baseline


# ---------------------------------------------------------------------------
# One-call cold-resume hydrator
# ---------------------------------------------------------------------------


def hydrate_message_history_from_session(
    messages: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Hydrate one restored model-history projection.

    Steps mirror ZCode's ``hydrateMessageHistoryFromSession``:
    dedupe/select tool parts, convert file parts to content blocks, validate
    persisted tool-search content, then write the canonical provider order
    (assistant call group → its results in call order).
    """
    hydrated: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        item = hydrate_file_parts_in_message(message)
        item = _hydrate_tool_search_message(item)
        hydrated.append(item)
    return canonical_tool_part_order(hydrated)


_RESUME_HYDRATION_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_RESUME_HYDRATION_LOCK = threading.RLock()


def hydrate_session_history(
    home: str | os.PathLike[str],
    conversation_id: str,
    *,
    messages: Iterable[Mapping[str, Any]] | None = None,
    edit_manager: Any = None,
    cache: bool = False,
) -> dict[str, Any]:
    """Cold-resume hydration aggregate used by the run entrypoint.

    Returns the hydrated model projection plus read-file state, tool-search
    announcement/discovered state and the persisted token-usage baseline.
    ``cache=True`` memoizes the result per process for the first run of a
    conversation (the following turns already hold the live state).
    """
    from atlas.engine.session_sync import read_session_model_messages

    key = (str(Path(home).expanduser().resolve()), str(conversation_id))
    if cache:
        with _RESUME_HYDRATION_LOCK:
            cached = _RESUME_HYDRATION_CACHE.get(key)
        if cached is not None:
            return cached
    raw_messages = list(messages) if messages is not None else None
    transcript = (
        raw_messages
        if raw_messages is not None
        else read_session_model_messages(
            home,
            conversation_id,
        )
    )
    hydrated = hydrate_message_history_from_session(transcript)
    result = {
        "messages": hydrated,
        "read_file_state": hydrate_read_file_state_from_session(
            home,
            conversation_id,
            edit_manager,
            messages=hydrated,
        ),
        "tool_search_state": (
            tool_search_state_from_messages(raw_messages)
            if raw_messages is not None
            else hydrate_tool_search_state_from_session(home, conversation_id)
        ),
        "token_usage_baseline": read_persisted_token_usage_baseline(home, conversation_id),
    }
    if cache:
        with _RESUME_HYDRATION_LOCK:
            _RESUME_HYDRATION_CACHE[key] = result
    return result
