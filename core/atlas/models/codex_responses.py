"""Native ``codex_responses`` transport shaping for the OpenAI Responses API.

Atlas routes can declare ``api_mode = "codex_responses"`` (``routes.py`` and the provider
override already accept the value), but the direct transport never implemented the wire.
This module owns that wire as pure functions:

* ``build_codex_payload`` converts Atlas chat-style messages to ``input`` items with typed
  parts (``input_text``/``input_image`` for users, ``output_text`` for assistants). The
  ChatGPT Codex backend rejects a bare string ``content`` with HTTP 400, so typed parts are
  always emitted. ``store`` is false and ``reasoning.encrypted_content`` is always included.
* ``IssuerBoundReasoning`` remembers which endpoint/model minted each encrypted blob and
  refuses to replay a foreign blob (the backend seals it and answers 400).
* Harmony reserved tokens (``<|im_start|>`` and friends) are neutralised in every text
  field; inline data URLs outside the image whitelist downgrade to a text placeholder.
* ``parse_codex_response`` / ``parse_codex_stream_event`` return OpenAI-shaped results the
  router can normalize with its existing path.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

CODEX_BACKEND_BETA = "responses=experimental"
REASONING_INCLUDE = ("reasoning.encrypted_content",)
ALLOWED_IMAGE_MEDIA = frozenset({"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"})
IMAGE_OMITTED_PLACEHOLDER = "[image omitted: unsupported data URL]"
IMAGE_URL_OMITTED_PLACEHOLDER = "[image omitted: unsupported image URL]"
ASSISTANT_IMAGE_PLACEHOLDER = "[image omitted: assistant image replayed as text]"
EMPTY_TEXT_PLACEHOLDER = "(empty message)"
DEFAULT_MAX_OUTPUT_TOKENS = 8192

_MAX_ITEM_ID_LENGTH = 64
_HARMONY_CONTROL_RE = re.compile(r"<\|([^|\n]{0,64})\|>")
_FULLWIDTH_PIPE = "\uff5c"
_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_IMAGE_PART_TYPES = frozenset({"image_url", "input_image"})
_FILE_PART_TYPES = frozenset({"file", "input_file", "document", "pdf"})
_VIDEO_PART_TYPES = frozenset({"video", "video_url", "input_video"})
_EFFORT_MAP = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
    "ultra": "high",
}
_DISABLED_EFFORTS = frozenset({"none", "off", "disabled", "false", "0"})


def clean_harmony_text(text: str) -> str:
    """Replace reserved Harmony control tokens with legible fullwidth-bar lookalikes."""
    if not isinstance(text, str) or "<|" not in text:
        return text
    return _HARMONY_CONTROL_RE.sub(
        lambda match: f"<{_FULLWIDTH_PIPE}{match.group(1)}{_FULLWIDTH_PIPE}>",
        text,
    )


def is_codex_backend_url(base_url: str | None) -> bool:
    """True only for OpenAI's Codex backend (``chatgpt.com/backend-api/codex``)."""
    source = str(base_url or "").strip()
    if not source:
        return False
    try:
        parsed = urlparse(source)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")
    return (
        parsed.scheme == "https"
        and (host == "chatgpt.com" or host.endswith(".chatgpt.com"))
        and (path == "/backend-api/codex" or path.startswith("/backend-api/codex/"))
    )


def codex_issuer(base_url: str | None = None, provider: str | None = None) -> str:
    """Stable issuer identity for encrypted reasoning minted by this target."""
    provider_name = str(provider or "").strip().lower()
    if provider_name in {"openai-codex", "codex"} or is_codex_backend_url(base_url):
        return "codex_backend"
    source = str(base_url or "").strip()
    if source:
        try:
            parsed = urlparse(source)
        except ValueError:
            parsed = None
        if parsed is not None:
            host = (parsed.hostname or "").lower()
            if host == "api.x.ai" or host.endswith(".x.ai"):
                return "xai_responses"
            netloc = parsed.netloc.lower()
            path = parsed.path.rstrip("/")
            return f"other:{netloc}{path}"
        return f"other:{source.rstrip('/').lower()}"
    return provider_name or "other"


class IssuerBoundReasoning:
    """Endpoint-scoped store of encrypted reasoning blobs.

    ``encrypted_content`` is sealed to the endpoint (and model) that minted it; replaying a
    foreign blob costs a hard 400 on the whole request. Keep the issuer next to the blob
    and only ever hand back an exact match. Capped FIFO with dedupe by content hash.
    """

    def __init__(self, cap: int = 256) -> None:
        self.cap = max(1, int(cap))
        self._items: dict[tuple[str, str], dict] = {}
        self._order: list[tuple[str, str]] = []

    def remember(self, issuer: str, blob) -> bool:
        """Store ``blob`` (dict or encrypted string) for ``issuer``; False when unusable."""
        if isinstance(blob, dict):
            encrypted = blob.get("encrypted_content")
            item = {
                key: copy.deepcopy(value) for key, value in blob.items() if not key.startswith("_")
            }
        else:
            encrypted = blob
            item = {"type": "reasoning", "encrypted_content": encrypted}
        if not isinstance(encrypted, str) or not encrypted:
            return False
        issuer_key = str(issuer or "")
        digest = hashlib.sha256(encrypted.encode("utf-8", "replace")).hexdigest()
        key = (issuer_key, digest)
        if key in self._items:
            return False
        item["type"] = str(item.get("type") or "reasoning")
        item["encrypted_content"] = encrypted
        self._items[key] = item
        self._order.append(key)
        while len(self._order) > self.cap:
            self._items.pop(self._order.pop(0), None)
        return True

    def replay_for(self, issuer: str) -> list[dict]:
        """Copies of every blob minted by exactly ``issuer`` (never another issuer's)."""
        issuer_key = str(issuer or "")
        return [
            copy.deepcopy(item)
            for (key_issuer, _digest), item in self._items.items()
            if key_issuer == issuer_key
        ]

    def forget(self, issuer: str | None = None) -> None:
        if issuer is None:
            self._items.clear()
            self._order.clear()
            return
        issuer_key = str(issuer or "")
        for key in [key for key in self._order if key[0] == issuer_key]:
            self._items.pop(key, None)
        self._order = [key for key in self._order if key[0] != issuer_key]

    def __len__(self) -> int:
        return len(self._items)


def _coerce_arguments(arguments) -> str:
    if isinstance(arguments, dict):
        return json.dumps(arguments, ensure_ascii=False)
    if isinstance(arguments, str):
        return arguments.strip() or "{}"
    if arguments is None:
        return "{}"
    return str(arguments)


def _sanitize_call_id(raw, *, index: int, name: str, arguments: str) -> str:
    candidate = str(raw or "").strip()
    candidate = re.sub(r"[^A-Za-z0-9_-]", "", candidate)
    if candidate and len(candidate) <= _MAX_ITEM_ID_LENGTH:
        return candidate
    seed = f"{name}\0{arguments}\0{index}".encode("utf-8", "replace")
    return f"call_{hashlib.sha256(seed).hexdigest()[:24]}"


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
            and str(part.get("type") or "") in {"text", "input_text", "output_text"}
        )
    return "" if content is None else str(content)


def _data_url_media_type(url: str) -> str:
    header = url[5:].split(",", 1)[0] if url.startswith("data:") else ""
    return header.split(";", 1)[0].strip().lower()


def _image_part(raw, *, role: str) -> dict | None:
    """Responses image part or a text placeholder for unsupported inputs."""
    if role == "assistant":
        return {"type": "output_text", "text": ASSISTANT_IMAGE_PLACEHOLDER}
    if isinstance(raw, dict):
        url = raw.get("url")
        detail = raw.get("detail")
    else:
        url = raw
        detail = None
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if url.startswith("data:"):
        if _data_url_media_type(url) not in ALLOWED_IMAGE_MEDIA or "," not in url:
            return {"type": "input_text", "text": IMAGE_OMITTED_PLACEHOLDER}
        part: dict = {"type": "input_image", "image_url": url}
        if isinstance(detail, str) and detail.strip():
            part["detail"] = detail.strip()
        return part
    if url.startswith(("https://", "http://")):
        part = {"type": "input_image", "image_url": url}
        if isinstance(detail, str) and detail.strip():
            part["detail"] = detail.strip()
        return part
    return {"type": "input_text", "text": IMAGE_URL_OMITTED_PLACEHOLDER}


def _file_part(raw, *, role: str) -> dict | None:
    """Responses ``input_file`` part for a PDF/document payload.

    The Responses wire accepts a base64 ``file_data`` data URL or a remote
    ``file_url``; an assistant replay has no file part, so it becomes a short
    text placeholder. Anything that is not a PDF data URL / http(s) URL is
    omitted as text rather than forwarded as a block the API would reject.
    """
    if role == "assistant":
        return {"type": "output_text", "text": "[file omitted: replayed as text]"}
    if not isinstance(raw, dict):
        return None
    file = raw.get("file") if isinstance(raw.get("file"), dict) else raw
    filename = str(
        raw.get("filename") or raw.get("name") or file.get("filename")
        or file.get("name") or "document.pdf"
    )
    file_data = str(file.get("file_data") or "")
    file_url = str(file.get("file_url") or file.get("url") or "")
    if file_url.startswith("data:") and not file_data:
        file_data, file_url = file_url, ""
    if not file_data and not file_url:
        candidate = file.get("url") or file.get("data") or file.get("path") or ""
        if not isinstance(candidate, str):
            candidate = ""
        if candidate.startswith("data:"):
            file_data = candidate
        elif candidate.startswith(("https://", "http://")):
            file_url = candidate
    if file_data:
        media_type = _data_url_media_type(file_data)
        if media_type not in {"application/pdf", "application/x-pdf"} or "," not in file_data:
            return {"type": "input_text", "text": "[file omitted: unsupported data URL]"}
        return {"type": "input_file", "filename": filename, "file_data": file_data}
    if file_url.startswith(("https://", "http://")):
        return {"type": "input_file", "filename": filename, "file_url": file_url}
    return {"type": "input_text", "text": "[file omitted: unsupported file URL]"}


def content_to_parts(content, *, role: str) -> list[dict]:
    """Convert chat-style content to typed Responses parts (always a list, never a string)."""
    text_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, str):
        text = clean_harmony_text(content)
        return [{"type": text_type, "text": text}] if text.strip() else []
    parts: list[dict] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                text = clean_harmony_text(part)
                if text.strip():
                    parts.append({"type": text_type, "text": text})
                continue
            if not isinstance(part, dict):
                continue
            part_type = str(part.get("type") or "text")
            if part_type in _TEXT_PART_TYPES:
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append({"type": text_type, "text": clean_harmony_text(text)})
            elif part_type in _IMAGE_PART_TYPES:
                image = _image_part(part.get("image_url", part), role=role)
                if image is not None:
                    parts.append(image)
            elif part_type in _FILE_PART_TYPES:
                document = _file_part(part, role=role)
                if document is not None:
                    parts.append(document)
            elif part_type in _VIDEO_PART_TYPES:
                parts.append(
                    {"type": text_type, "text": f"[{part_type} omitted: unsupported content type]"}
                )
    elif content is not None:
        text = clean_harmony_text(str(content))
        if text.strip():
            parts.append({"type": text_type, "text": text})
    return parts


def _reasoning_payload(kwargs: dict) -> dict | None:
    configured = kwargs.get("reasoning_config")
    if kwargs.get("reasoning") is not None:
        configured = kwargs.get("reasoning")
    if not isinstance(configured, dict):
        return None
    effort = str(configured.get("effort") or "").strip().lower()
    if configured.get("enabled") is False or effort in _DISABLED_EFFORTS:
        return None
    if not effort:
        effort = "medium"
    payload_config = {"effort": _EFFORT_MAP.get(effort, "medium"), "summary": "auto"}
    return payload_config


def _clean_structure(value):
    """Recursively clean Harmony tokens from string values (object keys stay untouched)."""
    if isinstance(value, str):
        return clean_harmony_text(value)
    if isinstance(value, list):
        return [_clean_structure(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean_structure(item) for key, item in value.items()}
    return value


def _responses_tools(tools) -> list[dict]:
    converted: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        schema = function.get("parameters")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        converted.append(
            {
                "type": "function",
                "name": name,
                "description": clean_harmony_text(str(function.get("description") or "")),
                "strict": bool(function.get("strict"))
                if isinstance(function.get("strict"), bool)
                else False,
                "parameters": _clean_structure(schema),
            }
        )
    return converted


def _reasoning_items_for_message(message: dict, issuer: str, seen: set[str]) -> list[dict]:
    items: list[dict] = []
    for item in message.get("codex_reasoning_items") or []:
        if not isinstance(item, dict):
            continue
        item_issuer = item.get("_issuer_kind", item.get("issuer"))
        if item_issuer != issuer:
            continue  # foreign or unstamped: never send it
        encrypted = item.get("encrypted_content")
        if not isinstance(encrypted, str) or not encrypted:
            continue
        digest = hashlib.sha256(encrypted.encode("utf-8", "replace")).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        wire = {
            key: copy.deepcopy(value)
            for key, value in item.items()
            if key not in {"_issuer_kind", "_issuer_model", "issuer"}
        }
        wire["type"] = str(wire.get("type") or "reasoning")
        items.append(wire)
    return items


def build_codex_payload(
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    kwargs: dict | None = None,
    *,
    provider: str | None = None,
    base_url: str | None = None,
) -> dict:
    """Build the Responses API request body for Atlas conversation messages."""
    options = dict(kwargs or {})
    issuer = str(
        options.get("issuer")
        or codex_issuer(
            base_url if base_url is not None else options.get("base_url"),
            provider if provider is not None else options.get("provider"),
        )
    )
    replay_reasoning = options.get("replay_reasoning") is not False
    memory = options.get("reasoning_memory")
    instructions: list[str] = []
    input_items: list[dict] = []
    seen_blobs: set[str] = set()
    memory_injected = False

    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        if role in {"system", "developer"}:
            text = _text_of(message.get("content"))
            if text.strip():
                instructions.append(clean_harmony_text(text))
            continue
        if role == "tool" or message.get("tool_call_id"):
            call_id = _sanitize_call_id(
                message.get("tool_call_id"),
                index=len(input_items),
                name="tool_output",
                arguments="",
            )
            output = clean_harmony_text(_text_of(message.get("content")))
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
            )
            continue
        if role == "assistant":
            if replay_reasoning:
                input_items.extend(_reasoning_items_for_message(message, issuer, seen_blobs))
                if not memory_injected and memory is not None:
                    for blob in memory.replay_for(issuer):
                        encrypted = blob.get("encrypted_content")
                        if not isinstance(encrypted, str) or not encrypted:
                            continue
                        digest = hashlib.sha256(encrypted.encode("utf-8", "replace")).hexdigest()
                        if digest in seen_blobs:
                            continue
                        seen_blobs.add(digest)
                        input_items.append(blob)
                    memory_injected = True
            parts = content_to_parts(message.get("content"), role="assistant")
            if parts:
                input_items.append({"type": "message", "role": "assistant", "content": parts})
            for index, call in enumerate(message.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(function.get("name") or "").strip()
                if not name:
                    continue
                arguments = _coerce_arguments(function.get("arguments", "{}"))
                arguments = clean_harmony_text(arguments)
                call_id = _sanitize_call_id(
                    call.get("call_id", call.get("id")),
                    index=index,
                    name=name,
                    arguments=arguments,
                )
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": call_id,
                        "name": name,
                        "arguments": arguments,
                    }
                )
            continue
        parts = content_to_parts(message.get("content"), role="user")
        if not parts:
            parts = [{"type": "input_text", "text": EMPTY_TEXT_PLACEHOLDER}]
        input_items.append({"type": "message", "role": "user", "content": parts})

    if memory is not None and not memory_injected and input_items:
        for blob in memory.replay_for(issuer):
            encrypted = blob.get("encrypted_content")
            if not isinstance(encrypted, str) or not encrypted:
                continue
            digest = hashlib.sha256(encrypted.encode("utf-8", "replace")).hexdigest()
            if digest in seen_blobs:
                continue
            seen_blobs.add(digest)
            input_items.insert(0, blob)

    payload: dict = {
        "model": model,
        "input": input_items,
        "store": False,
        "include": list(REASONING_INCLUDE),
    }
    if instructions:
        payload["instructions"] = clean_harmony_text("\n\n".join(instructions))
    response_tools = _responses_tools(tools if tools is not None else options.get("tools"))
    if response_tools and options.get("tool_choice") != "none":
        payload["tools"] = response_tools
        payload["tool_choice"] = "auto"
        payload["parallel_tool_calls"] = True
    reasoning = _reasoning_payload(options)
    if reasoning is not None:
        payload["reasoning"] = reasoning
    max_output = options.get("max_output_tokens", options.get("max_tokens"))
    if isinstance(max_output, int) and not isinstance(max_output, bool) and max_output > 0:
        payload["max_output_tokens"] = max_output
    for key in ("temperature", "top_p"):
        if options.get(key) is not None:
            payload[key] = options[key]
    response_format = options.get("response_format")
    if isinstance(response_format, dict):
        fmt_type = str(response_format.get("type") or "")
        if fmt_type == "json_schema":
            spec = response_format.get("json_schema")
            spec = spec if isinstance(spec, dict) else {}
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": str(spec.get("name") or "atlas_response"),
                    "schema": spec.get("schema") if isinstance(spec.get("schema"), dict) else {},
                    "strict": bool(spec.get("strict", True)),
                }
            }
        elif fmt_type == "json_object":
            payload["text"] = {"format": {"type": "json_object"}}
    if options.get("stream") is True:
        payload["stream"] = True
    return payload


def build_codex_headers(
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    session_id: str | None = None,
    stream: bool = False,
    codex_backend: bool | None = None,
    extra: dict | None = None,
) -> dict[str, str]:
    """Responses request headers; the Codex beta header only for the ChatGPT Codex backend."""
    backend = is_codex_backend_url(base_url) if codex_backend is None else bool(codex_backend)
    headers: dict[str, str] = {
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
    }
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    if backend:
        headers["OpenAI-Beta"] = CODEX_BACKEND_BETA
        if session_id:
            headers["session_id"] = str(session_id)
    for name, value in (extra or {}).items():
        header = str(name or "").strip()
        if (
            not header
            or value is None
            or header.lower()
            in {
                "authorization",
                "content-type",
                "accept",
                "openai-beta",
                "session_id",
            }
        ):
            continue
        headers[header] = str(value)
    return headers


def _field(obj, name: str, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_usage(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    prompt = raw.get("input_tokens", raw.get("prompt_tokens"))
    completion = raw.get("output_tokens", raw.get("completion_tokens"))
    prompt = int(prompt) if isinstance(prompt, (int, float)) and not isinstance(prompt, bool) else 0
    completion = (
        int(completion)
        if isinstance(completion, (int, float)) and not isinstance(completion, bool)
        else 0
    )
    total = raw.get("total_tokens")
    total = (
        int(total)
        if isinstance(total, (int, float)) and not isinstance(total, bool)
        else prompt + completion
    )
    details = raw.get("input_tokens_details") or raw.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "input_tokens": prompt,
        "output_tokens": completion,
    }
    if isinstance(cached, (int, float)) and not isinstance(cached, bool):
        usage["cache_read_input_tokens"] = int(cached)
    return usage


@dataclass
class CodexCompletion:
    """Normalized non-stream Responses result (OpenAI-shaped tool calls)."""

    text: str = ""
    usage: dict = field(default_factory=dict)
    tool_calls: list[dict] = field(default_factory=list)
    reasoning_items: list[dict] = field(default_factory=list)
    finish_reason: str = "stop"
    error: str | None = None
    response_id: str | None = None


def _response_error(payload) -> str:
    error = _field(payload, "error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("code")
        return str(message or "Responses API request failed")
    if error:
        return str(error)
    return str(_field(payload, "status") or "failed")


def parse_codex_response(
    payload,
    *,
    issuer: str | None = None,
    memory: IssuerBoundReasoning | None = None,
) -> CodexCompletion:
    """Normalize a Responses JSON body to text/usage/tool_calls/reasoning items."""
    status = str(_field(payload, "status") or "").strip().lower()
    result = CodexCompletion(response_id=str(_field(payload, "id") or "") or None)
    if status in {"failed", "cancelled"}:
        result.finish_reason = "failed"
        result.error = _response_error(payload)
        return result
    usage = _normalize_usage(_field(payload, "usage"))
    result.usage = usage
    text_parts: list[str] = []
    output = _field(payload, "output")
    for item in output if isinstance(output, list) else []:
        item_type = str(_field(item, "type") or "")
        if item_type == "message":
            content = _field(item, "content")
            for part in content if isinstance(content, list) else []:
                part_type = str(_field(part, "type") or "")
                if part_type in {"output_text", "text", "refusal"}:
                    text = _field(part, "text")
                    if isinstance(text, str) and text:
                        text_parts.append(text)
                elif part_type == "refusal":
                    refusal = _field(part, "refusal")
                    if isinstance(refusal, str) and refusal:
                        text_parts.append(refusal)
        elif item_type in {"reasoning", "compaction"}:
            encrypted = _field(item, "encrypted_content")
            if isinstance(encrypted, str) and encrypted:
                blob = {"type": item_type, "encrypted_content": encrypted}
                summary = _field(item, "summary")
                if isinstance(summary, list):
                    blob["summary"] = copy.deepcopy(summary)
                result.reasoning_items.append(blob)
                if memory is not None and issuer:
                    memory.remember(issuer, blob)
        elif item_type in {"function_call", "custom_tool_call"}:
            function = _field(item, "function") if item_type == "custom_tool_call" else None
            name = str(
                (_field(function, "name") if function is not None else _field(item, "name")) or "",
            )
            arguments = (
                _field(function, "arguments")
                if function is not None
                else _field(
                    item,
                    "arguments",
                    _field(item, "input", "{}"),
                )
            )
            arguments = _coerce_arguments(arguments)
            call_id = str(_field(item, "call_id") or _field(item, "id") or "")
            result.tool_calls.append(
                {
                    "id": call_id,
                    "call_id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            )
    text = "".join(text_parts).strip()
    if not text:
        output_text = _field(payload, "output_text")
        if isinstance(output_text, str):
            text = clean_harmony_text(output_text.strip())
    result.text = text
    if result.tool_calls:
        result.finish_reason = "tool_calls"
    elif status in {"incomplete", "queued", "in_progress"}:
        result.finish_reason = "incomplete"
    else:
        result.finish_reason = "stop"
    return result


@dataclass
class CodexStreamEvent:
    """One decoded Responses SSE event."""

    kind: str = "ignored"  # text_delta | text_done | item_started | item_done | completed | incomplete | failed
    text: str = ""
    item: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    response: dict = field(default_factory=dict)
    error: str | None = None


def parse_codex_stream_event(event) -> CodexStreamEvent:
    """Decode one ``data:`` JSON event from a Responses stream."""
    if not isinstance(event, dict):
        return CodexStreamEvent()
    event_type = str(event.get("type") or "")
    if event_type == "response.output_text.delta":
        delta = event.get("delta")
        return CodexStreamEvent(kind="text_delta", text=delta if isinstance(delta, str) else "")
    if event_type == "response.output_text.done":
        text = event.get("text")
        return CodexStreamEvent(kind="text_done", text=text if isinstance(text, str) else "")
    if event_type == "response.output_item.added":
        item = event.get("item")
        return CodexStreamEvent(kind="item_started", item=item if isinstance(item, dict) else {})
    if event_type == "response.output_item.done":
        item = event.get("item")
        return CodexStreamEvent(kind="item_done", item=item if isinstance(item, dict) else {})
    if event_type == "response.completed":
        response = event.get("response")
        response = response if isinstance(response, dict) else {}
        return CodexStreamEvent(
            kind="completed",
            response=response,
            usage=_normalize_usage(response.get("usage")),
        )
    if event_type == "response.incomplete":
        response = event.get("response")
        response = response if isinstance(response, dict) else {}
        return CodexStreamEvent(
            kind="incomplete",
            response=response,
            usage=_normalize_usage(response.get("usage")),
        )
    if event_type in {"response.failed", "error"}:
        response = event.get("response")
        message = event.get("message") or event.get("error")
        if isinstance(response, dict):
            message = response.get("error", message)
        if isinstance(message, dict):
            message = message.get("message") or message.get("code")
        return CodexStreamEvent(kind="failed", error=str(message or "Responses stream failed"))
    return CodexStreamEvent()
