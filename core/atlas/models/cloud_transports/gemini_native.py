"""Google Gemini native ``generateContent`` facade for Atlas.

Atlas keeps OpenAI-shaped messages/tools internally; this module converts them
to the native Gemini payload (``contents[].parts``, ``systemInstruction``,
``generationConfig``, tool ``functionDeclarations``), sends it over real HTTPX,
and parses the response back into :class:`CloudCompletion`.

Protocol details that matter in practice:

* **Dual schema channels.** ``parametersJsonSchema`` / ``responseJsonSchema``
  carry full JSON Schema but exist only on the ``v1beta`` surface and newer
  models; older/unknown surfaces take the lossy OpenAPI subset
  (``parameters`` / ``responseSchema``). :func:`schema_channel` picks one, with
  an explicit override.
* **Thought signatures.** Gemini thinking models reject replayed function calls
  that lost their signature. :func:`replay_thought_signatures` preserves valid
  signatures and fills the documented
  :data:`SKIP_THOUGHT_SIGNATURE_VALIDATOR` sentinel for history minted by other
  providers.
* **Alternation.** ``contents`` must alternate user/model. Same-role neighbours
  merge, EXCEPT that a human text turn is never fused into a tool-result turn
  (Gemini reads the text as a continuation of the tool output and returns an
  empty candidate); the pair stays valid through a placeholder model turn.

No optional SDK is imported here and importing the module opens no socket.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import quote

from atlas.models.cloud_transports.common import (
    CloudCompletion,
    CloudTransportError,
    HttpResponse,
    default_http_post,
    iter_sse_json,
)

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
#: Published output ceiling shared by current Gemini text models; an omitted
#: cap would truncate on the API's much lower internal default.
GEMINI_DEFAULT_MAX_OUTPUT_TOKENS = 65_535
#: Documented sentinel for replayed calls whose thought signature is unknown
#: (history minted by another provider).
SKIP_THOUGHT_SIGNATURE_VALIDATOR = "skip_thought_signature_validator"
#: Stands in for an interrupted/empty turn so strict alternation stays valid.
INTERRUPTED_RESPONSE_PLACEHOLDER = "[The previous response was interrupted before it completed.]"
EMPTY_TURN_PLACEHOLDER = "(empty)"
SCHEMA_CHANNEL_JSON = "json_schema"
SCHEMA_CHANNEL_OPENAPI = "openapi"
SCHEMA_CHANNELS = (SCHEMA_CHANNEL_JSON, SCHEMA_CHANNEL_OPENAPI)
_FINISH_REASON_MAP = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "OTHER": "stop",
    "CONTINUATION": "length",
}
_TOOL_CHOICE_MODES = {"auto": "AUTO", "required": "ANY", "none": "NONE"}
_THINKING_KEYS = (
    ("thinkingBudget", "thinking_budget", (int, float), int),
    ("includeThoughts", "include_thoughts", bool, lambda value: value),
    ("thinkingLevel", "thinking_level", str, lambda value: value.strip().lower()),
)
#: Gemini's legacy ``parameters`` field accepts only this OpenAPI subset.
_OPENAPI_ALLOWED_KEYS = {
    "type", "format", "title", "description", "nullable", "enum", "maxItems", "minItems",
    "properties", "required", "minProperties", "maxProperties", "minLength", "maxLength",
    "pattern", "example", "anyOf", "default", "items", "minimum", "maximum",
}
_GEMINI_VERSION_RE = re.compile(r"^gemini-(\d+)(?:\.(\d+))?")


class GeminiNativeError(CloudTransportError):
    """A native Gemini request was rejected or returned an unusable payload."""


def gemini_model_name(model: str | None) -> str:
    name = str(model or "").strip()
    lowered = name.lower()
    if lowered.startswith("google/"):
        name = name[len("google/"):]
    if name.lower().startswith("models/"):
        name = name[len("models/"):]
    return name


def gemini_version(model: str | None) -> tuple[int, int]:
    """``(major, minor)`` of a Gemini id; ``(0, 0)`` when unversioned/non-Gemini."""
    match = _GEMINI_VERSION_RE.match(gemini_model_name(model).lower())
    return (int(match.group(1)), int(match.group(2) or 0)) if match else (0, 0)


def schema_channel(model: str | None, requested: Any = None) -> str:
    """Which JSON-schema channel to speak: ``json_schema`` or ``openapi``.

    ``requested`` overrides the model default (bool or channel name). Newer
    Gemini generations and the ``*-latest`` aliases accept full JSON Schema;
    older families take the OpenAPI subset.
    """
    if isinstance(requested, bool):
        return SCHEMA_CHANNEL_JSON if requested else SCHEMA_CHANNEL_OPENAPI
    if isinstance(requested, str):
        normalized = requested.strip().lower()
        if normalized in {"json_schema", "jsonschema", "parametersjsonschema", "responsejsonschema", "full", "v1beta"}:
            return SCHEMA_CHANNEL_JSON
        if normalized in {"openapi", "parameters", "responseschema", "subset", "v1", "v1alpha", "v1beta1"}:
            return SCHEMA_CHANNEL_OPENAPI
    name = gemini_model_name(model).lower()
    return SCHEMA_CHANNEL_JSON if gemini_version(name) >= (3, 0) or name.endswith("-latest") else SCHEMA_CHANNEL_OPENAPI


def schema_field(channel: str, *, response: bool = False) -> str:
    """Wire field name for the tool/response schema of one channel."""
    if channel == SCHEMA_CHANNEL_JSON:
        return "responseJsonSchema" if response else "parametersJsonSchema"
    if channel == SCHEMA_CHANNEL_OPENAPI:
        return "responseSchema" if response else "parameters"
    raise GeminiNativeError(f"unknown Gemini schema channel: {channel!r}")


# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------


def _coerce_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "") if isinstance(part, dict) and part.get("type", "text") == "text"
            else (part if isinstance(part, str) else "")
            for part in content
        )
    if isinstance(content, dict):
        return str(content.get("text") or "")
    return "" if content is None else str(content)


def _inline_data_part(part: Mapping[str, Any]) -> dict[str, Any] | None:
    image_url = part.get("image_url")
    url = image_url.get("url", "") if isinstance(image_url, dict) else ""
    if not isinstance(url, str) or not url.startswith("data:") or "," not in url:
        return None
    header, _, data = url.partition(",")
    media_type = header[5:].split(";")[0] if header.startswith("data:") else "image/jpeg"
    return {"inlineData": {"mimeType": media_type or "image/jpeg", "data": data}}


def _message_signature(message: Mapping[str, Any]) -> str | None:
    extra = message.get("extra_content")
    if not isinstance(extra, dict):
        return None
    signature = extra.get("google") or extra.get("thought_signature")
    if isinstance(signature, dict):
        signature = signature.get("thought_signature") or signature.get("thoughtSignature")
    return signature if isinstance(signature, str) and signature else None


def _parts_from_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append({"text": item})
            elif isinstance(item, dict):
                if item.get("type", "text") == "text":
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        parts.append({"text": text})
                elif item.get("type") == "image_url":
                    inline = _inline_data_part(item)
                    if inline is not None:
                        parts.append(inline)
                    else:
                        image_url = item.get("image_url")
                        url = image_url.get("url", "") if isinstance(image_url, dict) else ""
                        parts.append({"text": f"[Image: {url}]"})
                elif item.get("type") == "image" and isinstance(item.get("source"), dict):
                    source = item["source"]
                    if source.get("type") == "base64" and isinstance(source.get("data"), str):
                        parts.append({"inlineData": {
                            "mimeType": str(source.get("media_type") or "image/jpeg"),
                            "data": source["data"],
                        }})
                elif item.get("type") == "inline_data":
                    data = item.get("data")
                    if isinstance(data, str) and data:
                        parts.append({"inlineData": {
                            "mimeType": str(item.get("mime_type") or "application/pdf"),
                            "data": data,
                        }})
                elif item.get("type") in {"file", "document", "input_file"}:
                    inline = _inline_pdf_part(item)
                    if inline is not None:
                        parts.append(inline)
                    else:
                        file = item.get("file") if isinstance(item.get("file"), dict) else item
                        url = file.get("url") or file.get("file_url") or ""
                        parts.append({"text": f"[Document: {url or 'unsupported file'}]"})
        return parts
    text = _coerce_text(content)
    return [{"text": text}] if text else []


def _inline_pdf_part(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """One Gemini ``inlineData`` part for a PDF document part.

    Gemini's inline data carries the bytes, not a remote URL (remote files need
    the Files API URI), so only a ``data:application/pdf`` payload converts.
    Everything else is left to the visible text notice.
    """
    file = item.get("file") if isinstance(item.get("file"), dict) else item
    raw = str(
        file.get("url") or file.get("file_data") or file.get("data") or ""
    )
    if not raw.startswith("data:") or "," not in raw:
        return None
    header, _, data = raw.partition(",")
    media_type = header[5:].split(";", 1)[0].strip().lower()
    if ";base64" not in header.lower() or not data:
        return None
    if media_type not in {"application/pdf", "application/x-pdf"}:
        return None
    return {"inlineData": {"mimeType": "application/pdf", "data": data}}


def _parse_tool_arguments(arguments: Any) -> Any:
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except (json.JSONDecodeError, TypeError):
        return {"_raw": arguments}
    return parsed if isinstance(parsed, dict) else {"_value": parsed}


def _tool_call_signature(call: Mapping[str, Any]) -> str | None:
    extra = call.get("extra_content")
    if not isinstance(extra, dict):
        return None
    signature = extra.get("google") or extra.get("thought_signature")
    if isinstance(signature, dict):
        signature = signature.get("thought_signature") or signature.get("thoughtSignature")
    return signature if isinstance(signature, str) and signature else None


def _tool_call_part(call: Mapping[str, Any], *, include_ids: bool) -> dict[str, Any]:
    function = call.get("function") if isinstance(call.get("function"), dict) else {}
    gemini_call: dict[str, Any] = {
        "name": str(function.get("name") or ""),
        "args": _parse_tool_arguments(function.get("arguments")),
    }
    call_id = call.get("id") or call.get("call_id")
    if include_ids and isinstance(call_id, str) and call_id:
        gemini_call["id"] = call_id
    return {
        "functionCall": gemini_call,
        "thoughtSignature": _tool_call_signature(call) or SKIP_THOUGHT_SIGNATURE_VALIDATOR,
    }


def _looks_like_json_schema(node: Any) -> bool:
    if isinstance(node, dict):
        return any(
            (key == "$ref" and isinstance(value, str) and value.startswith("#/"))
            or _looks_like_json_schema(value)
            for key, value in node.items()
        )
    return isinstance(node, list) and any(_looks_like_json_schema(item) for item in node)


def _tool_result_part(
    message: Mapping[str, Any], tool_names: Mapping[str, str], *, include_ids: bool,
) -> dict[str, Any]:
    call_id = str(message.get("tool_call_id") or message.get("call_id") or "")
    name = tool_names.get(call_id) or str(message.get("name") or call_id or "tool")
    text = _coerce_text(message.get("content"))
    try:
        parsed = json.loads(text) if text.strip().startswith(("{", "[")) else None
    except json.JSONDecodeError:
        parsed = None
    structured = isinstance(parsed, dict) and not _looks_like_json_schema(parsed)
    response: dict[str, Any] = {"name": name, "response": parsed if structured else {"output": text}}
    if include_ids and call_id:
        response["id"] = call_id
    return {"functionResponse": response}


def _has_function_response(content: Mapping[str, Any]) -> bool:
    return any(
        isinstance(part, dict) and "functionResponse" in part for part in content.get("parts") or []
    )


def _merge_alternating(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge same-role neighbours, never fusing a tool result into a human turn."""
    merged: list[dict[str, Any]] = []
    for content in contents:
        previous = merged[-1] if merged else None
        same_role = previous is not None and previous.get("role") == content.get("role")
        if same_role and content.get("role") == "user" and _has_function_response(previous) != _has_function_response(content):
            same_role = False
            merged.append({"role": "model", "parts": [{"text": INTERRUPTED_RESPONSE_PLACEHOLDER}]})
        if same_role:
            merged[-1]["parts"].extend(content.get("parts") or [])
        else:
            merged.append({"role": content["role"], "parts": list(content.get("parts") or [])})
    return merged


def replay_thought_signatures(contents: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Copy of ``contents`` keeping valid thought signatures and filling the sentinel.

    Only ``functionCall`` parts need a signature for replay; a valid signature
    is preserved verbatim, and a missing one becomes
    :data:`SKIP_THOUGHT_SIGNATURE_VALIDATOR` (cross-provider history).
    """
    replayed: list[dict[str, Any]] = []
    for content in contents:
        parts: list[dict[str, Any]] = []
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            new_part = dict(part)
            if "functionCall" in new_part:
                signature = new_part.get("thoughtSignature")
                if not (isinstance(signature, str) and signature.strip()):
                    new_part["thoughtSignature"] = SKIP_THOUGHT_SIGNATURE_VALIDATOR
            parts.append(new_part)
        replayed.append({**dict(content), "parts": parts})
    return replayed


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------


def _sanitize_openapi_schema(schema: Any) -> dict[str, Any]:
    """Lossy Gemini-safe copy of a schema for the legacy ``parameters`` field."""
    if not isinstance(schema, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _OPENAPI_ALLOWED_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned[key] = {
                str(name): _sanitize_openapi_schema(sub) for name, sub in value.items() if isinstance(sub, dict)
            }
        elif key == "items":
            cleaned[key] = _sanitize_openapi_schema(value)
        elif key == "anyOf" and isinstance(value, list):
            cleaned[key] = [_sanitize_openapi_schema(item) for item in value if isinstance(item, dict)]
        else:
            cleaned[key] = value
    enum = cleaned.get("enum")
    if isinstance(enum, list) and cleaned.get("type") in {"integer", "number", "boolean"}:
        stringified = [str(item).lower() if isinstance(item, bool) else str(item) for item in enum]
        cleaned["enum"] = list(dict.fromkeys(stringified))
    required = cleaned.get("required")
    if isinstance(required, list):
        properties = cleaned.get("properties") if isinstance(cleaned.get("properties"), dict) else {}
        kept = [name for name in required if isinstance(name, str) and name in properties]
        if kept:
            cleaned["required"] = kept
        else:
            cleaned.pop("required", None)
    return cleaned


def _json_schema(schema: Any) -> dict[str, Any]:
    """Full JSON Schema copy for ``parametersJsonSchema`` (root ``$schema`` dropped)."""
    if not isinstance(schema, dict) or not schema:
        return {"type": "object", "properties": {}}
    copied = json.loads(json.dumps(schema, ensure_ascii=False))
    copied.pop("$schema", None)
    if copied.get("type") == "object" and "properties" not in copied:
        copied["properties"] = {}
    return copied


def _function_declaration(tool: Any, *, channel: str) -> dict[str, Any] | None:
    function = tool.get("function") if isinstance(tool, dict) else None
    if not isinstance(function, dict) or not function.get("name"):
        return None
    declaration: dict[str, Any] = {"name": str(function["name"])}
    if isinstance(function.get("description"), str) and function["description"]:
        declaration["description"] = function["description"]
    parameters = function.get("parameters")
    if isinstance(parameters, dict):
        field = schema_field(channel)
        declaration[field] = _json_schema(parameters) if field == "parametersJsonSchema" else _sanitize_openapi_schema(parameters)
    return declaration


def _translate_tools(tools: Iterable[Mapping[str, Any]] | None, *, channel: str) -> list[dict[str, Any]]:
    declarations = [
        declaration for declaration in (
            _function_declaration(tool, channel=channel) for tool in tools or []
        ) if declaration is not None
    ]
    return [{"functionDeclarations": declarations}] if declarations else []


def _translate_tool_choice(tool_choice: Any) -> dict[str, Any] | None:
    if isinstance(tool_choice, str) and tool_choice in _TOOL_CHOICE_MODES:
        return {"functionCallingConfig": {"mode": _TOOL_CHOICE_MODES[tool_choice]}}
    name = (tool_choice.get("function") or {}).get("name") if isinstance(tool_choice, dict) else None
    if isinstance(name, str) and name:
        return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}}
    return None


def _normalize_thinking_config(config: Any) -> dict[str, Any] | None:
    if not isinstance(config, dict):
        return None
    values = {key: config.get(key, config.get(alias)) for key, alias, _types, _norm in _THINKING_KEYS}
    normalized: dict[str, Any] = {}
    for key, _alias, types, norm in _THINKING_KEYS:
        value = values.get(key)
        if isinstance(value, types) and (value.strip() if isinstance(value, str) else True):
            normalized[key] = norm(value)
    return normalized or None


def _thinking_requests_headroom(config: Any) -> bool:
    normalized = _normalize_thinking_config(config) or {}
    if normalized.get("includeThoughts") is False:
        return False
    budget = normalized.get("thinkingBudget")
    has_level = "thinkingLevel" in normalized
    return bool(normalized) and not (isinstance(budget, int) and budget <= 0 and not has_level)


def _effective_max_output_tokens(max_tokens: Any, thinking_config: Any) -> int:
    try:
        requested = int(max_tokens)
    except (TypeError, ValueError):
        requested = 0
    if requested <= 0 or _thinking_requests_headroom(thinking_config):
        return max(requested, GEMINI_DEFAULT_MAX_OUTPUT_TOKENS)
    return requested


def _translate_response_format(response_format: Any, *, channel: str) -> dict[str, Any]:
    if not isinstance(response_format, dict) or response_format.get("type") not in {"json_object", "json_schema"}:
        return {}
    spec = response_format.get("json_schema") if response_format.get("type") == "json_schema" else None
    schema = spec.get("schema") if isinstance(spec, dict) else None
    if not isinstance(schema, dict):
        return {"responseMimeType": "application/json"}
    field = schema_field(channel, response=True)
    prepared = _json_schema(schema) if field == "responseJsonSchema" else _sanitize_openapi_schema(schema)
    return {"responseMimeType": "application/json", field: prepared}


# ---------------------------------------------------------------------------
# Payload builder
# ---------------------------------------------------------------------------


def build_generate_content_payload(
    model: str,
    messages: Iterable[Mapping[str, Any]] | None = None,
    tools: Iterable[Mapping[str, Any]] | None = None,
    system: Any = None,
    kwargs: Mapping[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Atlas/OpenAI inputs -> native ``generateContent`` payload.

    ``kwargs`` accepts ``temperature``, ``top_p``, ``max_tokens``,
    ``stop``/``stop_sequences``, ``thinking_config``/``thinkingConfig``,
    ``tool_choice``, ``response_format`` and ``schema_channel``.
    """
    options: dict[str, Any] = {**dict(kwargs or {}), **overrides}
    include_ids = gemini_version(model) >= (3, 0)
    channel = schema_channel(model, options.get("schema_channel", options.get("tools_as_json_schema")))
    system_texts: list[str] = []
    if isinstance(system, str) and system.strip():
        system_texts.append(system.strip())
    contents: list[dict[str, Any]] = []
    tool_names: dict[str, str] = {}
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "user")
        if role in {"system", "developer"}:
            text = _coerce_text(message.get("content")).strip()
            if text:
                system_texts.append(text)
            continue
        if role in {"tool", "function"}:
            contents.append({"role": "user", "parts": [_tool_result_part(message, tool_names, include_ids=include_ids)]})
            continue
        parts = _parts_from_content(message.get("content"))
        for call in message.get("tool_calls") or []:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = str(function.get("name") or "")
            call_id = call.get("id") or call.get("call_id")
            if isinstance(call_id, str) and call_id and name:
                tool_names[call_id] = name
            parts.append(_tool_call_part(call, include_ids=include_ids))
        if role == "assistant" and parts and "functionCall" not in parts[-1]:
            signature = _message_signature(message)
            if signature:
                parts[-1] = {**parts[-1], "thoughtSignature": signature}
        role_name = "model" if role == "assistant" else "user"
        contents.append({
            "role": role_name,
            "parts": parts or [{"text": EMPTY_TURN_PLACEHOLDER}],
        })

    contents = replay_thought_signatures(_merge_alternating(contents))
    request: dict[str, Any] = {"contents": contents}
    if system_texts:
        request["systemInstruction"] = {"role": "system", "parts": [{"text": "\n".join(system_texts)}]}

    gemini_tools = _translate_tools(tools, channel=channel)
    tool_config = _translate_tool_choice(options.get("tool_choice"))
    if gemini_tools:
        request["tools"] = gemini_tools
    if tool_config:
        request["toolConfig"] = tool_config

    thinking = options.get("thinking_config", options.get("thinkingConfig"))
    stop = options.get("stop_sequences", options.get("stop"))
    generation = [
        (key, value) for key, value in (
            ("temperature", options.get("temperature")),
            ("maxOutputTokens", _effective_max_output_tokens(
                options.get("max_tokens", options.get("maxOutputTokens")), thinking,
            )),
            ("topP", options.get("top_p")),
            ("stopSequences", list(stop) if isinstance(stop, list) else ([str(stop)] if stop else None)),
            ("thinkingConfig", _normalize_thinking_config(thinking)),
        ) if value is not None
    ]
    json_output = _translate_response_format(options.get("response_format"), channel=channel)
    forced_call = (tool_config or {}).get("functionCallingConfig", {}).get("mode") == "ANY"
    if json_output and (forced_call or (gemini_tools and gemini_version(model) < (3, 0))):
        # Forced function calling and pre-Gemini-3 tools cannot combine with
        # a JSON response mime type; tools win and JSON comes on a later turn.
        json_output = {}
    request["generationConfig"] = {**dict(generation), **json_output}
    return request


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def _candidate(payload: Mapping[str, Any]) -> dict[str, Any]:
    candidates = payload.get("candidates")
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    return first if isinstance(first, dict) else {}


def _prompt_block(payload: Mapping[str, Any]) -> str | None:
    feedback = payload.get("promptFeedback")
    reason = feedback.get("blockReason") if isinstance(feedback, dict) else None
    if not reason:
        return None
    detail = feedback.get("blockReasonMessage")
    return detail if isinstance(detail, str) and detail.strip() else f"blockReason={reason}"


def _usage_counts(usage: Mapping[str, Any]) -> dict[str, int]:
    count = lambda key: int(usage.get(key) or 0)  # noqa: E731 - terse value accessor
    prompt = count("promptTokenCount")
    visible = count("candidatesTokenCount")
    thoughts = count("thoughtsTokenCount")
    return {
        "prompt_tokens": prompt,
        "completion_tokens": visible + thoughts,
        "total_tokens": count("totalTokenCount") or (prompt + visible + thoughts),
        "cache_read_input_tokens": count("cachedContentTokenCount"),
        "reasoning_tokens": thoughts,
    }


def parse_generate_content_response(payload: Mapping[str, Any]) -> CloudCompletion:
    """Native ``generateContent`` JSON -> :class:`CloudCompletion`."""
    if not isinstance(payload, Mapping):
        raise GeminiNativeError("Gemini native response is not a JSON object")
    blocked = _prompt_block(payload)
    if blocked:
        raise GeminiNativeError(
            f"Gemini blocked this prompt ({blocked})", code="gemini_prompt_blocked", body=json.dumps(dict(payload))[:2000],
        )
    candidate = _candidate(payload)
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_details: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    for index, part in enumerate((candidate.get("content") or {}).get("parts") or []):
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        signature = part.get("thoughtSignature")
        if isinstance(text, str):
            if part.get("thought") is True:
                reasoning_parts.append(text)
                detail: dict[str, Any] = {"type": "thinking", "thinking": text}
                if isinstance(signature, str) and signature:
                    detail["signature"] = signature
                reasoning_details.append(detail)
            elif text:
                text_parts.append(text)
            continue
        function_call = part.get("functionCall")
        if isinstance(function_call, dict) and function_call.get("name"):
            call_id = function_call.get("id")
            if not (isinstance(call_id, str) and call_id):
                call_id = f"call_{index}_{function_call['name']}"
            extra = {"google": {"thought_signature": signature}} if isinstance(signature, str) and signature else None
            tool_call: dict[str, Any] = {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": str(function_call["name"]),
                    "arguments": json.dumps(function_call.get("args") or {}, ensure_ascii=False),
                },
            }
            if extra is not None:
                tool_call["extra_content"] = extra
            tool_calls.append(tool_call)
    finish_reason = _FINISH_REASON_MAP.get(str(candidate.get("finishReason") or "").upper(), "stop")
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"
    usage = _usage_counts(payload.get("usageMetadata") or {})
    return CloudCompletion(
        text="".join(text_parts),
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=finish_reason,
        reasoning_content="".join(reasoning_parts) or None,
        reasoning_details=reasoning_details,
        raw=dict(payload),
    )


# ---------------------------------------------------------------------------
# HTTP seams
# ---------------------------------------------------------------------------


def generate_content_url(base_url: str | None, model: str, *, stream: bool = False) -> str:
    """Provider URL for one native call; Vertex native bases need no branching."""
    base = str(base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
    bare = gemini_model_name(model)
    method = "streamGenerateContent" if stream else "generateContent"
    suffix = "?alt=sse" if stream else ""
    return f"{base}/models/{quote(bare, safe='.-_')}:{method}{suffix}"


def build_gemini_headers(
    api_key: str | None = None,
    *,
    access_token: str | None = None,
    token_provider: Callable[[], str] | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Auth headers: provider/access token -> Bearer, API key -> ``x-goog-api-key``."""
    headers = {"content-type": "application/json", "accept": "application/json"}
    if token_provider is not None:
        token = token_provider()
        if not isinstance(token, str) or not token.strip():
            raise GeminiNativeError("Gemini token provider returned an empty access token")
        headers["authorization"] = f"Bearer {token.strip()}"
    elif isinstance(access_token, str) and access_token.strip():
        headers["authorization"] = f"Bearer {access_token.strip()}"
    elif isinstance(api_key, str) and api_key.strip():
        headers["x-goog-api-key"] = api_key.strip()
    else:
        raise GeminiNativeError(
            "Gemini native transport requires an API key or a Vertex access token; neither was provided."
        )
    headers.update({str(key): str(value) for key, value in (extra_headers or {}).items()})
    return headers


def send_generate_content(
    base_url: str | None,
    model: str,
    payload: Mapping[str, Any],
    *,
    api_key: str | None = None,
    access_token: str | None = None,
    token_provider: Callable[[], str] | None = None,
    headers: Mapping[str, str] | None = None,
    http_post: Callable[..., HttpResponse] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """One native ``generateContent`` request over real HTTPX (or an injected post)."""
    url = generate_content_url(base_url, model)
    request_headers = build_gemini_headers(
        api_key, access_token=access_token, token_provider=token_provider, extra_headers=headers,
    )
    post = http_post or default_http_post
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = post(url, headers=request_headers, body=body, timeout=timeout)
    if int(response.status_code) >= 400:
        raise GeminiNativeError(
            f"Gemini native request failed (HTTP {response.status_code}): {response.text[:2000]}",
            status_code=int(response.status_code), body=response.text, code="gemini_http_error",
        )
    data = response.json()
    if not isinstance(data, dict):
        raise GeminiNativeError("Gemini native response is not a JSON object")
    return data


def stream_generate_content(
    base_url: str | None,
    model: str,
    payload: Mapping[str, Any],
    *,
    api_key: str | None = None,
    access_token: str | None = None,
    token_provider: Callable[[], str] | None = None,
    headers: Mapping[str, str] | None = None,
    http_stream: Callable[..., Iterator[dict[str, Any]]] | None = None,
    timeout: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream native events as parsed JSON dicts (``alt=sse``)."""
    url = generate_content_url(base_url, model, stream=True)
    request_headers = build_gemini_headers(
        api_key, access_token=access_token, token_provider=token_provider,
        extra_headers={**dict(headers or {}), "accept": "text/event-stream"},
    )
    stream = http_stream or iter_sse_json
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    yield from stream(url, headers=request_headers, body=body, timeout=timeout)
