"""Anthropic Messages wire shaping for Atlas's direct transport.

Pure functions only: no network, no credentials, no router import. The router builds a
payload with :func:`build_anthropic_payload`, feeds the result through the files-API
rewrite, and sends it with headers from :func:`build_headers`. Everything a request can
get wrong on the Anthropic wire without asking the provider is handled here:

* the Claude family matrix (adaptive thinking for 4.6+, no manual ``thinking`` block and
  no sampling params for 4.7+, the ``between_tools`` off shape for Sonnet 5.5, mandatory
  thinking for Opus 5.5/Fable, ``xhigh`` -> ``max`` on pre-4.7 adaptive models, manual
  budgets capped at ``max_tokens - 1`` for legacy models);
* message hygiene (tool-id charset, orphan/duplicate tool blocks, role merging, leading
  user turn, blank text scrub, cache_control breakpoint migration, verbatim
  ``redacted_thinking`` replay);
* endpoint classification, thinking replay policy, and the endpoint x beta declaration
  table (``context-1m`` only on the direct Anthropic API for 1M models);
* session-scoped signature rejection memory.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from urllib.parse import urlparse

ANTHROPIC_VERSION = "2023-06-01"
CONTENT_TYPE_JSON = "application/json"

INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"
FINE_GRAINED_TOOL_STREAMING_BETA = "fine-grained-tool-streaming-2025-05-14"
CONTEXT_1M_BETA = "context-1m-2025-08-07"
OAUTH_BETAS = ("claude-code-20250219", "oauth-2025-04-20")

MAX_CACHE_BREAKPOINTS = 4
TOOL_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")
TOOL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_THINKING_TYPES = frozenset(("thinking", "redacted_thinking"))
_CACHEABLE_TYPES = frozenset(("text", "tool_use"))
_EMPTY_TEXT = "(empty)"
_THINKING_REMOVED = "(Thinking removed)"
_EMPTY_USER_TEXT = "(empty message)"
_EMPTY_TOOL_OUTPUT = "(no output)"

THINKING_BUDGET = {
    "minimal": 1024,
    "low": 4000,
    "medium": 8000,
    "high": 16000,
    "xhigh": 32000,
    "max": 32000,
}
ADAPTIVE_EFFORT_MAP = {
    "ultra": "max",
    "max": "max",
    "xhigh": "xhigh",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "minimal": "low",
}
THINKING_OFF = frozenset({"off", "none", "disabled", "false", "0"})
MANDATORY_THINKING_SUBSTRINGS = (
    "claude-opus-5-5",
    "claude-opus-5.5",
    "claude-fable",
    "claude-mythos",
)
BETWEEN_TOOLS_OFF_SUBSTRINGS = ("claude-sonnet-5-5", "claude-sonnet-5.5")

# Longest substring wins; unknown Claude ids get the highest current ceiling.
_OUTPUT_CEILINGS = {
    "claude-fable": 128_000,
    "claude-sonnet-5": 128_000,
    "claude-opus-5": 128_000,
    "claude-opus-4-8": 128_000,
    "claude-opus-4-7": 128_000,
    "claude-opus-4-6": 128_000,
    "claude-sonnet-4-6": 64_000,
    "claude-opus-4-5": 64_000,
    "claude-sonnet-4-5": 64_000,
    "claude-haiku-4-5": 64_000,
    "claude-opus-4": 32_000,
    "claude-sonnet-4": 64_000,
    "claude-3-7-sonnet": 128_000,
}
_DEFAULT_OUTPUT_CEILING = 8192

_CLAUDE_VERSION_RE = re.compile(
    r"claude[-_.](opus|sonnet|haiku|fable|mythos)[-_.](\d+)(?:[-_.](\d{1,2})(?=$|[-_.]))?",
    re.IGNORECASE,
)
_CLAUDE_VERSION_LAST_RE = re.compile(
    r"claude[-_.]?3(?:[-_.](\d+))?[-_.](opus|sonnet|haiku)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ClaudeGeneration:
    """Parsed Claude family/version (``claude-opus-4-7`` -> ``("opus", 4, 7)``)."""

    family: str
    major: int
    minor: int

    @property
    def version(self) -> tuple[int, int]:
        return self.major, self.minor


def claude_generation(model: str | None) -> ClaudeGeneration | None:
    """Family and semantic version for a Claude model id, else None.

    Snapshot dates (``claude-opus-4-20250514``) stay ``4.0``: the minor component is capped
    at two digits so an eight-digit stamp is not parsed as a minor version.
    """
    if not isinstance(model, str) or "claude" not in model.lower():
        return None
    match = _CLAUDE_VERSION_RE.search(model.strip())
    if match:
        return ClaudeGeneration(
            match.group(1).lower(), int(match.group(2)), int(match.group(3) or 0)
        )
    legacy = _CLAUDE_VERSION_LAST_RE.search(model.strip())
    if legacy:
        return ClaudeGeneration(legacy.group(2).lower(), 3, int(legacy.group(1) or 0))
    return None


@dataclass(frozen=True)
class ThinkingPolicy:
    """How one model wants its reasoning switch expressed."""

    mode: str  # "adaptive" | "manual" | "none"
    supports_xhigh: bool
    forbids_sampling: bool
    mandatory: bool
    between_tools_off: bool
    off_shape: str  # "disabled" | "between_tools" | "omit"

    @property
    def adaptive(self) -> bool:
        return self.mode == "adaptive"

    @property
    def manual(self) -> bool:
        return self.mode == "manual"

    @property
    def accepts_disable(self) -> bool:
        return self.mode == "adaptive" and not self.mandatory and not self.between_tools_off


def _is_kimi_family(model: str | None) -> bool:
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    if not name:
        return False
    if "kimi" in name or "moonshot" in name:
        return True
    return name == "k3" or name.startswith(("k3-", "k3.", "k3_"))


def _matches(model: str, substrings: tuple[str, ...]) -> bool:
    lowered = model.lower()
    return any(value in lowered for value in substrings)


def thinking_policy(model: str | None, provider: str | None = None) -> ThinkingPolicy:
    """Classify ``model`` into the adaptive / manual / none thinking contract.

    Unknown Claude ids default to the modern adaptive contract: a version allowlist would
    silently send tomorrow's model down the legacy path. Non-Claude Anthropic-compatible
    models keep manual thinking because that is the shape their endpoints implement.
    """
    name = str(model or "")
    generation = claude_generation(name)
    is_claude_name = "claude" in name.lower() or (provider or "").strip().lower() in {
        "anthropic",
        "claude",
    }
    if generation is None and not is_claude_name:
        if _is_kimi_family(name):
            return ThinkingPolicy(
                mode="adaptive",
                supports_xhigh=True,
                forbids_sampling=False,
                mandatory=False,
                between_tools_off=False,
                off_shape="omit",
            )
        return ThinkingPolicy(
            mode="manual",
            supports_xhigh=False,
            forbids_sampling=False,
            mandatory=False,
            between_tools_off=False,
            off_shape="omit",
        )

    version = generation.version if generation is not None else (9, 0)
    family = generation.family if generation is not None else ""
    if family == "haiku" and version < (5, 5):
        return ThinkingPolicy(
            mode="none",
            supports_xhigh=False,
            forbids_sampling=version >= (4, 7),
            mandatory=False,
            between_tools_off=False,
            off_shape="omit",
        )
    if generation is not None and version < (4, 6):
        return ThinkingPolicy(
            mode="manual",
            supports_xhigh=False,
            forbids_sampling=False,
            mandatory=False,
            between_tools_off=False,
            off_shape="omit",
        )
    mandatory = _matches(name, MANDATORY_THINKING_SUBSTRINGS)
    between_tools = _matches(name, BETWEEN_TOOLS_OFF_SUBSTRINGS)
    off_shape = "between_tools" if between_tools else ("omit" if mandatory else "disabled")
    return ThinkingPolicy(
        mode="adaptive",
        supports_xhigh=version >= (4, 7),
        forbids_sampling=version >= (4, 7),
        mandatory=mandatory,
        between_tools_off=between_tools,
        off_shape=off_shape,
    )


def _output_ceiling(model: str) -> int:
    lowered = model.lower().replace(".", "-")
    best = max((key for key in _OUTPUT_CEILINGS if key in lowered), key=len, default=None)
    return _OUTPUT_CEILINGS[best] if best else _DEFAULT_OUTPUT_CEILING


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    resolved = int(value)
    return resolved if resolved > 0 else None


def _effort_of(reasoning) -> str:
    if not isinstance(reasoning, dict):
        return ""
    return str(reasoning.get("effort") or "").strip().lower()


def _reasoning_disabled(reasoning) -> bool:
    if not isinstance(reasoning, dict):
        return False
    return reasoning.get("enabled") is False or _effort_of(reasoning) in THINKING_OFF


def apply_thinking_policy(
    payload: dict,
    model: str,
    reasoning=None,
    *,
    provider: str | None = None,
) -> dict:
    """Apply the family matrix to an already built payload (mutated and returned).

    Always removes any pre-existing ``thinking``/``output_config`` first so a manual block
    can never leak onto a 4.7+ model, and strips non-default sampling params for 4.7+.
    """
    policy = thinking_policy(model, provider)
    payload.pop("thinking", None)
    payload.pop("output_config", None)
    if policy.mode == "none":
        _strip_sampling(payload, policy)
        return payload
    if _reasoning_disabled(reasoning):
        if policy.off_shape == "between_tools":
            payload["thinking"] = {"type": "between_tools"}
        elif policy.off_shape == "disabled":
            payload["thinking"] = {"type": "disabled"}
        _strip_sampling(payload, policy)
        return payload
    effort = _effort_of(reasoning)
    if not effort:
        _strip_sampling(payload, policy)
        return payload
    if policy.adaptive:
        adaptive_effort = ADAPTIVE_EFFORT_MAP.get(effort, "medium")
        if adaptive_effort == "xhigh" and not policy.supports_xhigh:
            adaptive_effort = "max"
        payload["thinking"] = {"type": "adaptive", "display": "summarized"}
        payload["output_config"] = {"effort": adaptive_effort}
    elif policy.manual:
        max_tokens = _positive_int(payload.get("max_tokens")) or _output_ceiling(model)
        budget = THINKING_BUDGET.get(effort, 8000)
        payload["max_tokens"] = max_tokens
        payload["thinking"] = {
            "type": "enabled",
            "budget_tokens": max(1, min(budget, max_tokens - 1)),
        }
        # Anthropic requires temperature=1 while manual thinking is enabled.
        payload["temperature"] = 1
    _strip_sampling(payload, policy)
    return payload


def _strip_sampling(payload: dict, policy: ThinkingPolicy) -> None:
    if policy.forbids_sampling:
        for key in ("temperature", "top_p", "top_k"):
            payload.pop(key, None)


def _text_block(text: str, cache_control: dict | None = None) -> dict:
    block: dict = {"type": "text", "text": text}
    if isinstance(cache_control, dict):
        block["cache_control"] = copy.deepcopy(cache_control)
    return block


def _block_type(block) -> str:
    return str(block.get("type") or "") if isinstance(block, dict) else ""


def _cache_control_of(block) -> dict | None:
    if isinstance(block, dict) and isinstance(block.get("cache_control"), dict):
        return block["cache_control"]
    return None


def _part_to_blocks(part) -> list[dict]:
    """Convert one OpenAI-style content part to Anthropic blocks (possibly empty)."""
    if part is None:
        return []
    if isinstance(part, str):
        return [_text_block(part)] if part else []
    if not isinstance(part, dict):
        return [_text_block(str(part))]
    part_type = str(part.get("type") or "text")
    cache_control = _cache_control_of(part)
    if part_type in {"text", "input_text", "output_text"}:
        text = part.get("text")
        if not isinstance(text, str):
            return []
        # Keep blank text blocks here: _scrub_blank_text drops them later, after
        # _take_cache_markers has preserved any breakpoint they carried.
        block = _text_block(text, cache_control)
        if isinstance(part.get("citations"), list) and part["citations"]:
            block["citations"] = copy.deepcopy(part["citations"])
        return [block]
    if part_type == "image":
        source = part.get("source")
        if isinstance(source, dict):
            block = {"type": "image", "source": copy.deepcopy(source)}
            if cache_control is not None:
                block["cache_control"] = copy.deepcopy(cache_control)
            return [block]
        return []
    if part_type in {"image_url", "input_image"}:
        return _image_blocks(part.get("image_url"), cache_control)
    if part_type == "thinking":
        block = {"type": "thinking", "thinking": str(part.get("thinking") or "")}
        if part.get("signature") is not None:
            block["signature"] = str(part["signature"])
        return [block]
    if part_type == "redacted_thinking":
        return [copy.deepcopy(part)]
    if part_type in {"document", "file"}:
        return _document_blocks(part, cache_control)
    if part_type == "tool_use":
        return [copy.deepcopy(part)]
    if part_type == "tool_result":
        return [copy.deepcopy(part)]
    return []


def _document_blocks(part: dict, cache_control: dict | None) -> list[dict]:
    """Convert a tool-result PDF part to an Anthropic ``document`` block.

    The projection layer emits ``{"type": "document", "source": {...}}`` for a
    native PDF route; an OpenAI-style ``file`` part is accepted too so a
    ``read_file`` PDF envelope can share the same code. A source Atlas cannot
    express (plain path, unsupported media type) becomes a visible text notice
    rather than a block the provider would reject.
    """
    if str(part.get("type") or "") == "document":
        source = part.get("source")
        if isinstance(source, dict) and source.get("type") in {"base64", "url"}:
            block = {"type": "document", "source": copy.deepcopy(source)}
            if cache_control is not None:
                block["cache_control"] = copy.deepcopy(cache_control)
            return [block]
    raw_file = part.get("file")
    file = raw_file if isinstance(raw_file, dict) else part
    url = str(
        file.get("url") or file.get("file_url") or file.get("file_data") or file.get("data") or ""
    )
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0].strip().lower()
        if ";base64" in header.lower() and data and media_type in {
            "application/pdf", "application/x-pdf",
        }:
            block = {
                "type": "document",
                "source": {
                    "type": "base64", "media_type": "application/pdf", "data": data,
                },
            }
            if cache_control is not None:
                block["cache_control"] = copy.deepcopy(cache_control)
            return [block]
    elif url.startswith(("https://", "http://")):
        block = {"type": "document", "source": {"type": "url", "url": url}}
        if cache_control is not None:
            block["cache_control"] = copy.deepcopy(cache_control)
        return [block]
    return [_text_block("[PDF tool result omitted: unsupported document source]", cache_control)]


def _image_blocks(raw, cache_control: dict | None) -> list[dict]:
    if isinstance(raw, dict):
        url = str(raw.get("url") or "")
    elif isinstance(raw, str):
        url = raw
    else:
        return []
    if not url:
        return []
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0].strip().lower()
        if ";base64" not in header.lower() or not data:
            return [_text_block("[image omitted: invalid base64 data URL]", cache_control)]
        if media_type == "image/jpg":
            media_type = "image/jpeg"
        if media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
            return [_text_block("[image omitted: unsupported image format]", cache_control)]
        block = {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
        if cache_control is not None:
            block["cache_control"] = copy.deepcopy(cache_control)
        return [block]
    if url.startswith(("https://", "http://")):
        block = {"type": "image", "source": {"type": "url", "url": url}}
        if cache_control is not None:
            block["cache_control"] = copy.deepcopy(cache_control)
        return [block]
    return [_text_block("[image omitted: unsupported image URL]", cache_control)]


def _content_to_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [_text_block(content)] if content.strip() else []
    if isinstance(content, list):
        blocks: list[dict] = []
        for part in content:
            blocks.extend(_part_to_blocks(part))
        return blocks
    if isinstance(content, dict):
        return _part_to_blocks(content)
    if content is None:
        return []
    return [_text_block(str(content))]


def _parse_tool_arguments(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _system_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [_text_block(content)] if content.strip() else []
    if isinstance(content, list):
        blocks = []
        for part in content:
            if isinstance(part, str):
                if part.strip():
                    blocks.append(_text_block(part))
            elif isinstance(part, dict) and str(part.get("type") or "text") == "text":
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    blocks.append(_text_block(text, _cache_control_of(part)))
        return blocks
    return []


def _convert_messages(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    system: list[dict] = []
    converted: list[dict] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if role in {"system", "developer"}:
            system.extend(_system_blocks(content))
            continue
        if role == "tool" or message.get("tool_call_id"):
            tool_content = content
            if isinstance(tool_content, list):
                inner = _content_to_blocks(tool_content) or [_text_block(_EMPTY_TOOL_OUTPUT)]
            elif isinstance(tool_content, str):
                inner = tool_content or _EMPTY_TOOL_OUTPUT
            else:
                inner = (
                    _EMPTY_TOOL_OUTPUT if tool_content in (None, {}) else json.dumps(tool_content)
                )
            block = {
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": inner,
            }
            if isinstance(message.get("cache_control"), dict):
                block["cache_control"] = copy.deepcopy(message["cache_control"])
            if converted and converted[-1].get("role") == "user":
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        blocks: list[dict] = []
        if role == "assistant":
            for detail in message.get("reasoning_details") or []:
                if not isinstance(detail, dict):
                    continue
                detail_type = str(detail.get("type") or "")
                if detail_type == "thinking":
                    block = {"type": "thinking", "thinking": str(detail.get("thinking") or "")}
                    if detail.get("signature") is not None:
                        block["signature"] = str(detail["signature"])
                    blocks.append(block)
                elif detail_type == "redacted_thinking":
                    blocks.append(copy.deepcopy(detail))
            blocks.extend(_content_to_blocks(content))
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "input": _parse_tool_arguments(function.get("arguments", "{}")),
                    }
                )
            if not blocks:
                blocks = [_text_block(_EMPTY_TEXT)]
        else:
            blocks = _content_to_blocks(content)
        if not blocks:
            continue
        converted.append(
            {"role": "assistant" if role == "assistant" else "user", "content": blocks}
        )
    return system, converted


def _convert_tools(tools, *, provider: str | None = None, base_url: str | None = None) -> list[dict]:
    converted: list[dict] = []
    seen: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(function.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        schema = function.get("parameters")
        if not isinstance(schema, dict) or not schema:
            schema = {"type": "object", "properties": {}}
        entry = {
            "name": name,
            "description": str(function.get("description") or ""),
            "input_schema": schema,
        }
        if isinstance(tool.get("cache_control"), dict):
            entry["cache_control"] = copy.deepcopy(tool["cache_control"])
        # First-party Anthropic accepts strict:true only for its JSON-Schema
        # subset; other tools/routes stay untouched (SUP-H04).
        from atlas.models.strict_tool_schema import prepare_anthropic_tool

        entry = prepare_anthropic_tool(entry, provider=provider, base_url=base_url)
        converted.append(entry)
    return converted


def _tool_choice(value) -> dict | None:
    if value is None or value == "auto":
        return {"type": "auto"}
    if value == "required":
        return {"type": "any"}
    if value in {"none", ""}:
        return None
    return {"type": "tool", "name": str(value)}


def _filter_prior_thinking(messages: list[dict], policy: str) -> list[dict]:
    """Apply a thinking-replay contract to a copy of the message list.

    ``signed``/``issuer`` keep prior blocks (the endpoint verifies its own signatures);
    ``unsigned`` keeps only blocks without a signature/data; ``strip`` drops them all.
    """
    policy = str(policy or "").strip().lower()
    if policy in {"", "signed", "issuer"}:
        return messages
    filtered: list[dict] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        copy_message = dict(message)
        details = message.get("reasoning_details")
        if isinstance(details, list):
            if policy == "strip":
                kept_details: list = []
            else:  # unsigned
                kept_details = [
                    detail
                    for detail in details
                    if not (
                        isinstance(detail, dict)
                        and str(detail.get("type") or "") in _THINKING_TYPES
                        and (detail.get("signature") or detail.get("data"))
                    )
                ]
            if kept_details:
                copy_message["reasoning_details"] = kept_details
            else:
                copy_message.pop("reasoning_details", None)
        content = message.get("content")
        if isinstance(content, list):
            kept_blocks: list = []
            for block in content:
                if isinstance(block, dict) and str(block.get("type") or "") in _THINKING_TYPES:
                    if policy == "strip":
                        continue
                    if block.get("signature") or block.get("data"):
                        continue
                kept_blocks.append(block)
            copy_message["content"] = kept_blocks
        filtered.append(copy_message)
    return filtered


def build_anthropic_payload(
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    kwargs: dict | None = None,
    *,
    provider: str | None = None,
) -> dict:
    """Build the Anthropic Messages request body for Atlas conversation messages.

    ``messages`` are OpenAI-shaped (system/developer/user/assistant/tool) or partially
    Anthropic-shaped; they are converted to blocks, sanitized, then shaped by the model's
    thinking policy. The caller owns the endpoint, credentials and anything after this
    (for example the files-API rewrite).

    Optional ``kwargs`` hooks:
    * ``thinking_replay``: ``replay_policy(endpoint_kind(...))`` output; filters prior
      signed blocks before conversion when the endpoint cannot verify them.
    * ``signature_memory``: :class:`SignatureRejectionMemory`; rejected signatures are
      filtered from this request copy only.
    """
    options = dict(kwargs or {})
    replay = options.get("thinking_replay")
    if replay:
        messages = _filter_prior_thinking(messages, str(replay))
    system, converted = _convert_messages(messages)
    memory = options.get("signature_memory")
    if memory is not None and hasattr(memory, "filter_for_request"):
        for message in converted:
            had_thinking = any(
                isinstance(block, dict)
                and str(block.get("type") or "") in _THINKING_TYPES
                for block in message["content"]
            )
            message["content"] = memory.filter_for_request(message["content"])
            if not message["content"]:
                message["content"] = [
                    _text_block(
                        _THINKING_REMOVED if message["role"] == "assistant" and had_thinking
                        else _EMPTY_TEXT if message["role"] == "assistant" else _EMPTY_USER_TEXT
                    ),
                ]
    explicit_system = options.get("system")
    if explicit_system:
        system = _system_blocks(explicit_system) + system
    converted = sanitize_messages(converted)
    max_tokens = (
        _positive_int(options.get("max_tokens"))
        or _positive_int(options.get("max_output_tokens"))
        or _output_ceiling(model)
    )
    payload: dict = {
        "model": model,
        "messages": converted,
        "max_tokens": max_tokens,
        "stream": bool(options.get("stream", False)),
    }
    if system:
        payload["system"] = system
    tool_list = tools if tools is not None else options.get("tools")
    converted_tools = _convert_tools(
        tool_list, provider=provider, base_url=str(options.get("base_url") or "") or None,
    )
    choice = _tool_choice(options.get("tool_choice"))
    if choice is None:
        converted_tools = []
    if converted_tools:
        payload["tools"] = converted_tools
        payload["tool_choice"] = choice
    for key in ("temperature", "top_p", "top_k", "stop_sequences", "metadata"):
        if options.get(key) is not None:
            payload[key] = copy.deepcopy(options[key])
    apply_thinking_policy(payload, model, options.get("reasoning_config"), provider=provider)
    return payload


def _normalize_message(message: dict) -> dict | None:
    """Copy one conversation message into Anthropic block shape (None when nothing survives)."""
    role = str(message.get("role") or "user")
    if role in {"system", "developer"}:
        blocks = _system_blocks(message.get("content"))
        return {"role": "user", "content": blocks} if blocks else None
    if role == "tool" or message.get("tool_call_id"):
        return None  # converted by the caller; tool messages are handled by _convert_messages
    blocks: list[dict] = []
    content = message.get("content")
    if isinstance(content, list):
        for part in content:
            blocks.extend(_part_to_blocks(part))
    elif isinstance(content, str):
        if content.strip():
            blocks.append(_text_block(content))
    elif content is not None:
        blocks.append(_text_block(str(content)))
    if role == "assistant":
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            blocks.append(
                {
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "input": _parse_tool_arguments(function.get("arguments", "{}")),
                }
            )
        if not blocks:
            blocks.append(_text_block(_EMPTY_TEXT))
    if not blocks:
        return None
    return {"role": "assistant" if role == "assistant" else "user", "content": blocks}


def _sanitize_tool_ids(messages: list[dict]) -> None:
    """Rewrite every tool_use/tool_result id into ``[A-Za-z0-9_-]`` with stable collisions."""
    mapping: dict[str, str] = {}
    used: set[str] = set()

    def rewrite(raw) -> str:
        key = "" if raw is None else str(raw)
        if key in mapping:
            return mapping[key]
        base = TOOL_ID_CHARS_RE.sub("_", key) or "tool_0"
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        mapping[key] = candidate
        used.add(candidate)
        return candidate

    for message in messages:
        for block in message["content"]:
            block_type = _block_type(block)
            if block_type == "tool_use":
                block["id"] = rewrite(block.get("id"))
            elif block_type == "tool_result":
                block["tool_use_id"] = rewrite(block.get("tool_use_id"))


def _drop_duplicate_tool_blocks(messages: list[dict]) -> None:
    for message in messages:
        seen: set[str] = set()
        kept: list[dict] = []
        for block in message["content"]:
            block_type = _block_type(block)
            if block_type == "tool_use":
                block_id = str(block.get("id") or "")
                if block_id in seen:
                    continue
                seen.add(block_id)
            elif block_type == "tool_result":
                result_id = str(block.get("tool_use_id") or "")
                if result_id in seen:
                    continue
                seen.add(result_id)
            kept.append(block)
        message["content"] = kept


def _prune_tool_blocks(messages: list[dict]) -> list[dict]:
    """Drop tool_use blocks without an adjacent result and results without a live call."""
    for index, message in enumerate(messages):
        if message.get("role") != "assistant":
            continue
        tool_use_ids = {
            str(block.get("id") or "")
            for block in message["content"]
            if _block_type(block) == "tool_use"
        }
        if not tool_use_ids:
            continue
        adjacent: set[str] = set()
        if index + 1 < len(messages):
            nxt = messages[index + 1]
            if nxt.get("role") == "user":
                adjacent = {
                    str(block.get("tool_use_id") or "")
                    for block in nxt["content"]
                    if _block_type(block) == "tool_result"
                }
        orphaned = tool_use_ids - adjacent
        if not orphaned:
            continue
        kept = [
            block
            for block in message["content"]
            if not (_block_type(block) == "tool_use" and str(block.get("id") or "") in orphaned)
        ]
        message["content"] = kept or [_text_block("(tool call removed)")]
    surviving = {
        str(block.get("id") or "")
        for message in messages
        if message.get("role") == "assistant"
        for block in message["content"]
        if _block_type(block) == "tool_use"
    }
    result: list[dict] = []
    for message in messages:
        if message.get("role") == "user":
            kept = [
                block
                for block in message["content"]
                if _block_type(block) != "tool_result"
                or str(block.get("tool_use_id") or "") in surviving
            ]
            if not kept:
                continue
            message["content"] = kept
        result.append(message)
    return result


def _merge_same_role(messages: list[dict]) -> list[dict]:
    merged: list[dict] = []
    for message in messages:
        if merged and merged[-1]["role"] == message["role"]:
            merged[-1]["content"].extend(message["content"])
        else:
            merged.append(message)
    return merged


def _scrub_blank_text(messages: list[dict]) -> None:
    for message in messages:
        kept: list[dict] = []
        for block in message["content"]:
            block_type = _block_type(block)
            if block_type == "text":
                text = block.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
            elif block_type == "tool_result" and isinstance(block.get("content"), list):
                inner: list[dict] = []
                for part in block["content"]:
                    if _block_type(part) == "text":
                        text = part.get("text")
                        if not isinstance(text, str) or not text.strip():
                            continue
                    inner.append(part)
                block["content"] = inner or [_text_block(_EMPTY_TOOL_OUTPUT)]
            kept.append(block)
        message["content"] = kept


def _take_cache_markers(messages: list[dict]) -> list[tuple[dict, dict]]:
    """Remove every cache_control marker, remembering the block that carried it.

    The block identity matters: a marker on a block that survives sanitation stays
    exactly where the caller put it (prompt-cache prefixes must be byte-identical
    across rounds). Only markers whose block was dropped are re-homed.
    """
    markers: list[tuple[dict, dict]] = []
    for message in messages:
        for block in message["content"]:
            marker = _cache_control_of(block)
            if marker is not None:
                markers.append((copy.deepcopy(marker), block))
            block.pop("cache_control", None)
    return markers


def _place_cache_markers(messages: list[dict], markers: list[tuple[dict, dict]]) -> None:
    """Restore surviving markers in place and re-home dropped ones onto stable boundaries."""
    if not markers:
        return
    present = {id(block) for message in messages for block in message["content"]}
    kept: list[dict] = []
    for marker, block in markers:
        if id(block) in present and len(kept) < MAX_CACHE_BREAKPOINTS:
            block["cache_control"] = copy.deepcopy(marker)
            kept.append(block)
    orphans = [marker for marker, block in markers if id(block) not in present]
    if not orphans:
        return
    # A marker whose block was removed is re-homed; the most recent surviving
    # marker shape (for example a 1h TTL) becomes the breakpoint contract for
    # every marker in this request, so all breakpoints share one policy.
    marker = orphans[-1]
    for block in kept:
        block["cache_control"] = copy.deepcopy(marker)
    remaining = MAX_CACHE_BREAKPOINTS - len(kept)
    if remaining <= 0:
        return
    targets: list[dict] = []
    for message in reversed(messages[:-1]):
        candidate = next(
            (
                block
                for block in reversed(message["content"])
                if _block_type(block) in _CACHEABLE_TYPES and "cache_control" not in block
            ),
            None,
        )
        if candidate is None:
            continue
        targets.append(candidate)
        if len(targets) >= remaining:
            break
    if len(targets) < remaining and messages:
        candidate = next(
            (
                block
                for block in reversed(messages[-1]["content"])
                if _block_type(block) in _CACHEABLE_TYPES and "cache_control" not in block
            ),
            None,
        )
        if candidate is not None:
            targets.append(candidate)
    for block in targets[:remaining]:
        block["cache_control"] = copy.deepcopy(marker)


def sanitize_messages(messages: list[dict]) -> list[dict]:
    """Return a wire-safe copy of an Anthropic-shaped conversation.

    Idempotent on already-clean input. Never mutates the caller's message dicts, and never
    rewrites or drops ``redacted_thinking`` blocks.
    """
    converted: list[dict] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        normalized = _normalize_message(message)
        if normalized is not None:
            converted.append(normalized)
    _sanitize_tool_ids(converted)
    _drop_duplicate_tool_blocks(converted)
    converted = _prune_tool_blocks(converted)
    converted = _merge_same_role(converted)
    if not converted or converted[0]["role"] != "user":
        converted.insert(0, {"role": "user", "content": [_text_block(_EMPTY_USER_TEXT)]})
    markers = _take_cache_markers(converted)
    _scrub_blank_text(converted)
    if not converted:
        converted = [{"role": "user", "content": [_text_block(_EMPTY_USER_TEXT)]}]
    _place_cache_markers(converted, markers)
    return converted


_MINIMAX_PREFIXES = ("https://api.minimax.io/anthropic", "https://api.minimaxi.com/anthropic")


def endpoint_kind(base_url: str | None, provider: str | None = None) -> str:
    """Classify an Anthropic-compatible endpoint: native/kimi/deepseek/minimax/third_party."""
    normalized = str(base_url or "").strip().lower().rstrip("/")
    provider_name = str(provider or "").strip().lower()
    host = ""
    if normalized:
        try:
            host = (urlparse(normalized).hostname or "").lower()
        except ValueError:
            host = ""
    if (
        any(normalized.startswith(prefix) for prefix in _MINIMAX_PREFIXES)
        or "minimax" in provider_name
    ):
        return "minimax"
    if host == "api.deepseek.com" and "/anthropic" in normalized:
        return "deepseek"
    if provider_name in {"deepseek", "deepseek-anthropic"}:
        return "deepseek"
    if host in {"api.kimi.com", "moonshot.ai", "moonshot.cn"} or host.endswith(
        (".moonshot.ai", ".moonshot.cn")
    ):
        return "kimi"
    if provider_name in {"kimi", "kimi-coding", "moonshot", "moonshotai"}:
        return "kimi"
    if not normalized:
        return "native" if provider_name in {"", "anthropic", "claude"} else "third_party"
    if "anthropic.com" in host:
        return "native"
    if (
        "bedrock-runtime" in host
        or host == "aiplatform.googleapis.com"
        or host.endswith("-aiplatform.googleapis.com")
    ):
        return "native"
    if "azure.com" in host and "/anthropic" in normalized:
        return "native"
    return "third_party"


_REPLAY_POLICIES = {
    "native": "signed",
    "minimax": "issuer",
    "kimi": "strip",
    "deepseek": "unsigned",
    "third_party": "strip",
}


def replay_policy(kind: str) -> str:
    """Thinking replay contract for an endpoint kind: signed/strip/issuer/unsigned."""
    return _REPLAY_POLICIES.get(str(kind or "").strip().lower(), "strip")


# Betas an endpoint is declared to accept. Anything outside the declaration is dropped:
# unknown beta headers are a hard 400 on several compatible relays.
_DECLARED_BETAS = {
    "native": (INTERLEAVED_THINKING_BETA, FINE_GRAINED_TOOL_STREAMING_BETA),
    "kimi": (INTERLEAVED_THINKING_BETA, FINE_GRAINED_TOOL_STREAMING_BETA),
    "deepseek": (),
    "minimax": (),
    "third_party": (),
}
_RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "anthropic-version",
        "anthropic-beta",
        "content-type",
        "accept",
    }
)


def _direct_anthropic(base_url: str | None, provider: str | None) -> bool:
    provider_name = str(provider or "").strip().lower()
    source = str(base_url or "").strip().lower()
    if provider_name and provider_name not in {"anthropic", "claude"}:
        return False
    if not source:
        return True
    try:
        host = (urlparse(source).hostname or "").lower()
    except ValueError:
        return False
    return host == "api.anthropic.com" or host.endswith(".anthropic.com")


def build_headers(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    is_oauth: bool = False,
    supports_1m: bool = False,
    betas=None,
    stream: bool = False,
    extra: dict | None = None,
) -> dict[str, str]:
    """Request headers for the Messages endpoint under the endpoint x beta declaration table.

    ``context-1m-2025-08-07`` is emitted only for the direct Anthropic API when the route
    declares a 1M window; every other endpoint/identity gets nothing it did not declare.
    """
    kind = endpoint_kind(base_url, provider)
    headers: dict[str, str] = {
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": CONTENT_TYPE_JSON,
    }
    if stream:
        headers["accept"] = "text/event-stream"
    bearer = kind == "minimax" or is_oauth
    if api_key:
        if bearer:
            headers["authorization"] = f"Bearer {api_key}"
        else:
            headers["x-api-key"] = str(api_key)
    if isinstance(betas, str):
        betas = [betas]
    requested = {str(beta).strip() for beta in (betas or []) if str(beta).strip()}
    declared = set(_DECLARED_BETAS.get(kind, ()))
    if is_oauth:
        declared |= set(OAUTH_BETAS)
    if supports_1m and _direct_anthropic(base_url, provider):
        declared.add(CONTEXT_1M_BETA)
    allowed = [
        beta
        for beta in (
            INTERLEAVED_THINKING_BETA,
            FINE_GRAINED_TOOL_STREAMING_BETA,
            CONTEXT_1M_BETA,
            *OAUTH_BETAS,
        )
        if beta in declared
    ]
    if requested:
        allowed.extend(sorted(requested & declared - set(allowed)))
    if allowed:
        headers["anthropic-beta"] = ",".join(allowed)
    for name, value in (extra or {}).items():
        header = str(name or "").strip()
        if not header or value is None or header.lower() in _RESERVED_HEADERS:
            continue
        headers[header] = str(value)
    return headers


def _signature_value(block: dict) -> str | None:
    block_type = str(block.get("type") or "")
    if block_type == "thinking":
        value = block.get("signature")
    elif block_type == "redacted_thinking":
        value = block.get("data")
    else:
        return None
    if not isinstance(value, str) or not value:
        return None
    return value


class SignatureRejectionMemory:
    """Session-scoped memory of thinking signatures a provider rejected with HTTP 400.

    Keyed by ``sha256(type + signature/data)`` because the request path indexes the wire
    copy while recovery only sees canonical history; a block-level fingerprint cannot be
    misapplied across message shifts. Capped FIFO so a pathological session cannot grow
    without bound.
    """

    def __init__(self, cap: int = 256) -> None:
        self.cap = max(1, int(cap))
        self._order: list[str] = []
        self._keys: set[str] = set()

    @staticmethod
    def fingerprint(block) -> str | None:
        if not isinstance(block, dict):
            return None
        block_type = str(block.get("type") or "")
        if block_type not in _THINKING_TYPES:
            return None
        value = _signature_value(block)
        if value is None:
            return None
        import hashlib

        return hashlib.sha256(f"{block_type}\0{value}".encode("utf-8", "replace")).hexdigest()

    def note_rejection(self, blocks) -> int:
        """Remember the fingerprints of every signed block in the rejected request."""
        noted = 0
        for block in _iter_blocks(blocks):
            fingerprint = self.fingerprint(block)
            if fingerprint is None or fingerprint in self._keys:
                continue
            self._keys.add(fingerprint)
            self._order.append(fingerprint)
            noted += 1
        while len(self._order) > self.cap:
            self._keys.discard(self._order.pop(0))
        return noted

    def rejected(self, block) -> bool:
        fingerprint = self.fingerprint(block)
        return fingerprint is not None and fingerprint in self._keys

    def filter_for_request(self, blocks) -> list:
        """A new list without rejected thinking blocks; input blocks are untouched."""
        return [block for block in blocks if not self.rejected(block)]

    def __len__(self) -> int:
        return len(self._keys)


def _iter_blocks(blocks):
    for entry in blocks or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("type") or "") in _THINKING_TYPES:
            yield entry
            continue
        content = entry.get("content")
        if isinstance(content, list):
            yield from (block for block in content if isinstance(block, dict))
