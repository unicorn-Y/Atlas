"""AWS Bedrock ``Converse`` transport for Atlas.

Atlas speaks OpenAI-shaped messages/tools internally; this module converts them
to the Bedrock Converse wire format, builds the request body, signs and sends it
over real HTTPX (boto3 is used only for SigV4), and normalizes the response back
into a :class:`~atlas.models.cloud_transports.common.CloudCompletion`.

Self-healing behaviour, both learned in-process and bounded to one resend:

* **cachePoint rejections** are per-model AND per-section on Bedrock (Nova
  accepts a marker in ``system``/``messages`` but rejects it under
  ``toolConfig.tools``). When a ``ValidationException`` names a placement, the
  verdict is remembered in :class:`CachePointRejectionMemory`, that marker is
  dropped for the rest of the process, and the request is resent once without
  it. Cache points in the other sections stay active.
* **redacted reasoning** blobs are sealed to the model/flow that minted them.
  After a model or region switch Bedrock answers with an encrypted-content
  ``ValidationException``; the redacted blocks are stripped and the request is
  resent once.

Claude thinking travels in ``additionalModelRequestFields.thinking``
(``{"type": "enabled", "budget_tokens": N}``) and Nova reasoning in
``additionalModelRequestFields.reasoningConfig``; Nova's top effort requires
``temperature``/``topP``/``maxTokens`` to be absent from ``inferenceConfig``.

Importing this module imports no optional SDK and opens no socket.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from atlas.models.cloud_transports.common import (
    CloudCompletion,
    CloudTransportError,
    HttpResponse,
    OptionalDependencyError,
    RequestSigner,
    default_http_post,
    require_optional,
)

BEDROCK_SERVICE = "bedrock"
DEFAULT_BEDROCK_REGION = "us-east-1"
CONVERSE_PATH_TEMPLATE = "/model/{model}/converse"
#: Bedrock rejects empty and whitespace-only text blocks; this placeholder is
#: non-whitespace on purpose.
EMPTY_TEXT_PLACEHOLDER = "(empty)"
CACHE_POINT_PLACEMENTS = ("tools", "system", "messages")
CACHE_POINT: dict[str, dict[str, str]] = {"cachePoint": {"type": "default"}}
REASONING_MODES = ("signed", "strip", "issuer", "unsigned")

#: Geo/global cross-region inference-profile prefixes Bedrock prepends to an ID.
_PROFILE_PREFIXES = ("global", "us", "eu", "apac", "ap", "au", "jp", "ca", "sa", "me", "af", "in")
_CLAUDE_RE = re.compile(
    rf"^(?:(?:{'|'.join(_PROFILE_PREFIXES)})\.)?anthropic\.claude", re.IGNORECASE
)
_NOVA_RE = re.compile(rf"^(?:(?:{'|'.join(_PROFILE_PREFIXES)})\.)?amazon\.nova", re.IGNORECASE)
_STOP_REASON_TO_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "content_filtered": "content_filter",
    "guardrail_intervened": "content_filter",
}
_CACHE_POINT_PATH_RE = re.compile(r"#/(?P<path>[A-Za-z0-9_./\[\]-]*)", re.IGNORECASE)
_REDACTED_REJECTION_RE = re.compile(
    r"ValidationException.*(?:redacted|encrypt|thinking)", re.IGNORECASE | re.DOTALL,
)
_CONVERSE_STRIP_PATTERNS = ("deepseek.r1", "deepseek-r1", "moonshotai.kimi-k3")
_CONVERSE_ISSUER_PATTERNS = ("openai.gpt-6",)
_THINKING_OFF = frozenset({"off", "none", "disabled", "false", "0"})

_EFFORT_THINKING_BUDGETS: dict[str, int] = {
    "minimal": 1024,
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 32768,
    "ultra": 32768,
}
_NOVA_EFFORT = {"minimal": "low", "low": "low", "medium": "medium"}


class BedrockConverseError(CloudTransportError):
    """A Converse request was rejected or returned an unusable response."""


# ---------------------------------------------------------------------------
# Model family
# ---------------------------------------------------------------------------


def is_claude_model(model: str | None) -> bool:
    """True for Claude on Bedrock, any regional/global inference-profile prefix."""
    return bool(model) and _CLAUDE_RE.match(str(model)) is not None


def is_nova_model(model: str | None) -> bool:
    return bool(model) and _NOVA_RE.match(str(model)) is not None


def bedrock_model_family(model: str | None) -> str:
    """``anthropic`` / ``nova`` / ``other`` for cachePoint and thinking policy."""
    if is_claude_model(model):
        return "anthropic"
    if is_nova_model(model):
        return "nova"
    return "other"


# ---------------------------------------------------------------------------
# cachePoint placement + server-verdict memory
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CachePointPosition:
    """One cachePoint insertion point in the Converse payload.

    ``section`` is ``tools`` / ``system`` / ``messages``; ``message_index`` is
    set only for the ``messages`` section (index into the converted list).
    """

    section: str
    message_index: int | None = None

    def __post_init__(self) -> None:
        if self.section not in CACHE_POINT_PLACEMENTS:
            raise ValueError(f"unknown cachePoint section: {self.section!r}")
        if self.section == "messages" and self.message_index is None:
            raise ValueError("messages cachePoint positions need a message_index")

    def __str__(self) -> str:
        return f"{self.section}[{self.message_index}]" if self.message_index is not None else self.section


def cache_point_positions(family: str, messages: list[dict[str, Any]]) -> list[CachePointPosition]:
    """Supported cachePoint boundaries for one model family.

    Only Anthropic/Claude models get prompt-cache markers: ``system``, the end
    of ``toolConfig.tools`` and the second-newest message (the stable boundary
    that survives as the tail grows). Other families return no positions, so
    the transport never sends a marker the family cannot honour.

    ``messages`` is the already-converted Converse message list.
    """
    if str(family or "").lower() not in {"anthropic", "claude"}:
        return []
    positions = [CachePointPosition("system"), CachePointPosition("tools")]
    if isinstance(messages, list) and len(messages) >= 2:
        positions.append(CachePointPosition("messages", len(messages) - 2))
    return positions


class CachePointRejectionMemory:
    """In-process memory of ``(family, position)`` cachePoint verdicts.

    A recorded position is never re-added for that family during the process,
    so a model that hard-rejects one section costs at most one resend. Thread
    safe because auxiliary requests run on worker threads.
    """

    def __init__(self) -> None:
        self._lock = __import__("threading").Lock()
        self._rejected: set[tuple[str, str]] = set()

    @staticmethod
    def _key(family: str, position: CachePointPosition | str) -> tuple[str, str]:
        return str(family or "").lower(), str(position)

    def record(self, family: str, position: CachePointPosition | str) -> None:
        with self._lock:
            self._rejected.add(self._key(family, position))

    def allows(self, family: str, position: CachePointPosition | str) -> bool:
        with self._lock:
            return self._key(family, position) not in self._rejected

    def rejected(self, family: str) -> tuple[str, ...]:
        family_key = str(family or "").lower()
        with self._lock:
            return tuple(sorted(pos for fam, pos in self._rejected if fam == family_key))

    def clear(self) -> None:
        with self._lock:
            self._rejected.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._rejected)


#: Process-wide verdict memory; callers may inject their own instance.
CACHE_POINT_REJECTIONS = CachePointRejectionMemory()


def cache_point_rejection_section(error_text: str) -> str | None:
    """Converse section whose cachePoint Bedrock refused, or ``None``.

    The JSON pointer in the ``ValidationException`` is what names the section;
    an unlocalisable refusal is attributed to ``tools`` (the most commonly
    rejected placement).
    """
    message = str(error_text or "")
    lowered = message.lower()
    if "cachepoint" not in lowered:
        return None
    if not any(wording in lowered for wording in ("not permitted", "extraneous", "unknown parameter", "validationexception")):
        return None
    match = _CACHE_POINT_PATH_RE.search(message)
    path = (match.group("path") if match else "").lower()
    if "toolconfig" in path or "tools" in path:
        return "tools"
    located = path or lowered
    return next((section for section in ("system", "messages") if section in located), "tools")


def _without_cache_points(blocks: Any) -> list[dict[str, Any]] | None:
    if not isinstance(blocks, list):
        return None
    cleaned = [
        block for block in blocks
        if not (isinstance(block, dict) and set(block) == {"cachePoint"})
    ]
    return None if len(cleaned) == len(blocks) else cleaned


def strip_cache_points(body: dict[str, Any], section: str) -> dict[str, Any]:
    """Copy of a Converse body without ``section``'s cachePoint markers.

    Returns the SAME object when nothing was stripped: callers use identity to
    conclude that a resend cannot help and re-raise.
    """
    if section == "messages":
        messages = body.get("messages")
        if not isinstance(messages, list):
            return body
        cleaned = [
            _without_cache_points(msg.get("content")) if isinstance(msg, dict) else None
            for msg in messages
        ]
        if all(content is None for content in cleaned):
            return body
        return {
            **body,
            "messages": [
                msg if content is None else {**msg, "content": content}
                for msg, content in zip(messages, cleaned)
            ],
        }
    if section == "system":
        cleaned = _without_cache_points(body.get("system"))
        return body if cleaned is None else {**body, "system": cleaned}
    if section == "tools":
        tool_config = body.get("toolConfig") if isinstance(body.get("toolConfig"), dict) else {}
        cleaned = _without_cache_points(tool_config.get("tools"))
        return body if cleaned is None else {**body, "toolConfig": {**tool_config, "tools": cleaned}}
    return body


def _without_redacted_reasoning(blocks: Any) -> list[dict[str, Any]] | None:
    if not isinstance(blocks, list):
        return None
    cleaned = [
        block for block in blocks
        if not (
            isinstance(block, dict)
            and isinstance(block.get("reasoningContent"), dict)
            and "redactedContent" in block["reasoningContent"]
        )
    ]
    return None if len(cleaned) == len(blocks) else cleaned


def strip_redacted_reasoning(body: dict[str, Any]) -> dict[str, Any]:
    """Copy of a Converse body without replayed redacted-reasoning blocks.

    Turns left with no content at all are dropped (they carried no replayable
    signal). Returns the SAME object when nothing was stripped.
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body
    cleaned = [
        _without_redacted_reasoning(msg.get("content")) if isinstance(msg, dict) else None
        for msg in messages
    ]
    if all(content is None for content in cleaned):
        return body
    rebuilt = [
        msg if content is None else {**msg, "content": content}
        for msg, content in zip(messages, cleaned)
        if content is None or content
    ]
    return {**body, "messages": rebuilt}


# ---------------------------------------------------------------------------
# Reasoning replay policy (per answering model)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReasoningReplayPolicy:
    """How one assistant turn's reasoning may be replayed to the answering model.

    ``signed``   Claude: everything verbatim; signatures and sealed redacted
                 blobs are required on every prior turn.
    ``strip``    DeepSeek-R1 / Kimi K3: prior turns lose reasoning; the
                 in-flight tool loop replays the model's own blocks verbatim.
    ``issuer``   OpenAI reasoning GPTs: only turns stamped by the answering
                 model keep reasoning (verbatim), every other turn replays none.
    ``unsigned`` every other model: prior turns carry readable ``reasoningText``
                 only; the in-flight loop replays as captured.
    """

    mode: str

    def __post_init__(self) -> None:
        if self.mode not in REASONING_MODES:
            raise ValueError(f"unknown reasoning replay mode: {self.mode!r}")

    @classmethod
    def for_model(cls, model: str | None) -> ReasoningReplayPolicy:
        lowered = str(model or "").lower()
        if not lowered:
            return cls("signed")
        if "claude" in lowered:
            return cls("signed")
        if any(pattern in lowered for pattern in _CONVERSE_ISSUER_PATTERNS):
            return cls("issuer")
        if any(pattern in lowered for pattern in _CONVERSE_STRIP_PATTERNS):
            return cls("strip")
        return cls("unsigned")

    def keep(self, block: dict[str, Any], *, in_loop: bool, own: bool = False) -> dict[str, Any] | None:
        """The block allowed for the answering model, or ``None`` to drop it."""
        if "reasoningContent" not in block:
            return block
        if own or self.mode == "signed":
            return block
        if self.mode == "issuer":
            return None
        if self.mode == "strip":
            return None if not in_loop else block
        # unsigned
        if in_loop:
            return block
        reasoning = block.get("reasoningContent")
        text = (reasoning.get("reasoningText") or {}).get("text") if isinstance(reasoning, dict) else None
        return {"reasoningContent": {"reasoningText": {"text": text}}} if isinstance(text, str) and text.strip() else None


# ---------------------------------------------------------------------------
# OpenAI -> Converse conversion
# ---------------------------------------------------------------------------

_ANTHROPIC_TO_CONVERSE = {
    "thinking": lambda block, args: _reasoning_text_block(block.get("thinking"), block.get("signature")),
    "redacted_thinking": lambda block, args: _redacted_reasoning_block(block.get("data")),
    "text": lambda block, args: (
        {"text": str(block["text"])} if isinstance(block.get("text"), str) and block["text"].strip() else None
    ),
    "tool_use": lambda block, args: _tool_use_block(
        block.get("id", ""), block.get("name", ""), args.get(block.get("id"), block.get("input", {})),
    ),
}


def _safe_text(text: Any) -> str:
    text = "" if text is None else str(text)
    return text if text.strip() else EMPTY_TEXT_PLACEHOLDER


def _decode_redacted(encoded: Any) -> bytes | None:
    try:
        return base64.b64decode(encoded, validate=True) if isinstance(encoded, str) and encoded else None
    except (ValueError, TypeError):
        return None


def _redacted_reasoning_block(encoded: Any) -> dict[str, Any] | None:
    redacted = _decode_redacted(encoded)
    if redacted is None:
        return None
    # Converse Rest-JSON declares ``reasoningContent.redactedContent`` as a
    # base64 string (boto3 would encode raw bytes); the raw-HTTP body must carry
    # the encoded form or ``json.dumps`` fails on bytes.
    return {"reasoningContent": {"redactedContent": base64.b64encode(redacted).decode("ascii")}}


def _reasoning_text_block(text: Any, signature: Any) -> dict[str, Any]:
    reasoning_text: dict[str, Any] = {"text": text if isinstance(text, str) else ""}
    if isinstance(signature, str) and signature:
        reasoning_text["signature"] = signature
    return {"reasoningContent": {"reasoningText": reasoning_text}}


def _tool_use_block(tool_use_id: Any, name: Any, input_dict: Any) -> dict[str, Any]:
    return {"toolUse": {"toolUseId": str(tool_use_id or ""), "name": str(name or ""), "input": input_dict or {}}}


def _parse_tool_arguments(arguments: Any) -> Any:
    try:
        return json.loads(arguments) if isinstance(arguments, str) else (arguments or {})
    except (json.JSONDecodeError, TypeError):
        return {}


def image_block_from_data_url(url: str) -> dict[str, Any]:
    """``data:<mime>;base64,...`` -> Converse image block.

    The Converse REST API declares ``source.bytes`` as a base64-encoded string
    (boto3 would encode raw bytes for you; this transport speaks HTTP directly,
    so the encoding happens here). Remote URLs become a text reference because
    Converse fetches no URLs.
    """
    header, _, data = str(url or "").partition(",")
    media_type = (header[5:].split(";")[0] if header.startswith("data:") else "") or "image/jpeg"
    raw: bytes
    try:
        raw = base64.b64decode(data)
    except (ValueError, TypeError):
        raw = data.encode("utf-8")
    image_format = media_type.split("/")[-1].lower() if "/" in media_type else "jpeg"
    return {"image": {"format": image_format, "source": {"bytes": base64.b64encode(raw).decode("ascii")}}}


def convert_content(content: Any) -> list[dict[str, Any]]:
    """OpenAI content -> Converse blocks; blank text gets the placeholder."""
    if not isinstance(content, list):
        return [{"text": _safe_text(content)}]
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            blocks.append({"text": _safe_text(part)})
        elif isinstance(part, dict) and part.get("type") == "text":
            blocks.append({"text": _safe_text(part.get("text", ""))})
        elif isinstance(part, dict) and part.get("type") == "image_url":
            image_url = part.get("image_url", {})
            url = image_url.get("url", "") if isinstance(image_url, dict) else ""
            blocks.append(
                image_block_from_data_url(url) if url.startswith("data:")
                else {"text": f"[Image: {url}]"}
            )
    return blocks or [{"text": EMPTY_TEXT_PLACEHOLDER}]


def convert_tools(tools: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """OpenAI ``{"function": {...}}`` defs -> Converse ``{"toolSpec": {...}}``."""
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        converted.append({"toolSpec": {
            "name": function.get("name", ""),
            "description": function.get("description", ""),
            "inputSchema": {"json": function.get("parameters") or {"type": "object", "properties": {}}},
        }})
    return converted


def _system_blocks(system: Any) -> list[dict[str, Any]]:
    """System prompt -> text blocks; blank parts are dropped, not placeholder-filled."""
    parts = [system] if isinstance(system, str) else block_list(system)
    texts = [
        part.get("text", "") if isinstance(part, dict) and part.get("type") == "text" else part
        for part in parts
    ]
    return [{"text": text} for text in texts if isinstance(text, str) and text.strip()]


def block_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def _reasoning_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Reasoning carried by an Atlas/OpenAI assistant message, in replay order.

    ``reasoning_details`` is the persisted Anthropic-shaped carrier
    (``thinking`` with signature, ``redacted_thinking`` with base64 data);
    ``reasoning_content`` is the readable fallback for non-Claude turns.
    """
    blocks: list[dict[str, Any]] = []
    for detail in message.get("reasoning_details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("type") == "thinking" and isinstance(detail.get("thinking"), str) and detail["thinking"].strip():
            blocks.append(_reasoning_text_block(detail["thinking"], detail.get("signature")))
        elif detail.get("type") == "redacted_thinking":
            if block := _redacted_reasoning_block(detail.get("data") or detail.get("redactedContentBase64")):
                blocks.append(block)
    text = message.get("reasoning_content")
    if not blocks and isinstance(text, str) and text.strip():
        blocks.append(_reasoning_text_block(text, None))
    return blocks


def _assistant_blocks(message: dict[str, Any], *, policy: ReasoningReplayPolicy, in_loop: bool) -> list[dict[str, Any]]:
    blocks = [
        kept for block in _reasoning_blocks(message)
        if (kept := policy.keep(block, in_loop=in_loop)) is not None
    ]
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        blocks.append({"text": content})
    elif isinstance(content, list):
        blocks.extend(convert_content(content))
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        blocks.append(_tool_use_block(
            call.get("id", ""), function.get("name", ""), _parse_tool_arguments(function.get("arguments")),
        ))
    return blocks


def convert_messages(
    messages: list[dict[str, Any]], *, model: str | None = None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Atlas/OpenAI messages -> ``(system_blocks_or_None, converse_messages)``.

    Converse requires strict user/assistant alternation, opening and closing on
    a user turn: same-role neighbours merge and placeholder user turns pad the
    ends. Tool results become user ``toolResult`` blocks. ``model`` selects the
    reasoning replay policy for turns before the in-flight tool loop.
    """
    policy = ReasoningReplayPolicy.for_model(model)
    loop_start = next(
        (index for index in range(len(messages) - 1, -1, -1)
         if isinstance(messages[index], dict) and messages[index].get("role") == "user"),
        -1,
    )
    system_blocks: list[dict[str, Any]] = []
    converse: list[dict[str, Any]] = []

    def append_turn(role: str, blocks: list[dict[str, Any]]) -> None:
        if converse and converse[-1]["role"] == role:
            converse[-1]["content"].extend(blocks)
        else:
            converse.append({"role": role, "content": blocks})

    for index, message in enumerate(messages or []):
        if not isinstance(message, dict):
            continue
        role = message.get("role", "")
        content = message.get("content")
        if role in {"system", "developer"}:
            system_blocks.extend(_system_blocks(content))
        elif role in {"tool", "function"}:
            result_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            append_turn("user", [{"toolResult": {
                "toolUseId": str(message.get("tool_call_id") or message.get("call_id") or ""),
                "content": [{"text": _safe_text(result_content)}],
            }}])
        elif role == "assistant":
            blocks = _assistant_blocks(message, policy=policy, in_loop=index >= loop_start)
            append_turn("assistant", blocks or [{"text": EMPTY_TEXT_PLACEHOLDER}])
        elif role == "user":
            append_turn("user", convert_content(content))
    if converse and converse[0]["role"] != "user":
        converse.insert(0, {"role": "user", "content": [{"text": EMPTY_TEXT_PLACEHOLDER}]})
    if converse and converse[-1]["role"] != "user":
        converse.append({"role": "user", "content": [{"text": EMPTY_TEXT_PLACEHOLDER}]})
    return (system_blocks or None, converse)


# ---------------------------------------------------------------------------
# Thinking parameters
# ---------------------------------------------------------------------------


def _thinking_budget(reasoning: Mapping[str, Any], max_tokens: int | None) -> int:
    explicit = reasoning.get("budget_tokens")
    if isinstance(explicit, int) and explicit > 0:
        budget = explicit
    else:
        effort = str(reasoning.get("effort") or "").strip().lower()
        budget = _EFFORT_THINKING_BUDGETS.get(effort, 4096)
    if isinstance(max_tokens, int) and max_tokens > 1:
        budget = min(budget, max_tokens - 1)
    return max(1024, budget)


def claude_thinking_fields(reasoning: Mapping[str, Any], max_tokens: int | None) -> dict[str, Any]:
    """``additionalModelRequestFields`` for Claude thinking on Converse."""
    if reasoning.get("enabled") is False or str(reasoning.get("effort") or "").lower() in _THINKING_OFF:
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled", "budget_tokens": _thinking_budget(reasoning, max_tokens)}}


def nova_reasoning_fields(
    reasoning: Mapping[str, Any], inference_config: dict[str, Any],
) -> dict[str, Any]:
    """``additionalModelRequestFields`` for Nova, plus inferenceConfig clearing.

    Nova's top reasoning effort rejects ``temperature``/``topP``/``maxTokens``;
    they are removed from ``inference_config`` in place.
    """
    raw_effort = str(reasoning.get("effort") or "medium").strip().lower()
    mapped = _NOVA_EFFORT.get(raw_effort, "high")
    if reasoning.get("enabled") is False or raw_effort in _THINKING_OFF:
        return {"reasoningConfig": {"type": "disabled"}}
    if mapped == "high":
        for key in ("temperature", "topP", "maxTokens"):
            inference_config.pop(key, None)
    return {"reasoningConfig": {"type": "enabled", "maxReasoningEffort": mapped}}


# ---------------------------------------------------------------------------
# Request building
# ---------------------------------------------------------------------------


@dataclass
class ConverseRequest:
    """A Converse body plus the model/region needed to address and sign it."""

    model: str
    body: dict[str, Any]
    region: str = DEFAULT_BEDROCK_REGION
    family: str = ""
    cache_memory: CachePointRejectionMemory | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.family:
            self.family = bedrock_model_family(self.model)


def resolve_bedrock_region(explicit: str | None = None, env: Any = None) -> str:
    """Region precedence: explicit > ``AWS_REGION`` > ``AWS_DEFAULT_REGION`` > default."""
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    values = os.environ if env is None else env
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        candidate = str(values.get(name) or "").strip()
        if candidate:
            return candidate
    return DEFAULT_BEDROCK_REGION


def converse_url(
    model: str, region: str = DEFAULT_BEDROCK_REGION, *, base_url: str | None = None,
) -> str:
    """Full Converse URL; ``base_url`` overrides the regional bedrock-runtime host."""
    region = str(region or DEFAULT_BEDROCK_REGION).strip() or DEFAULT_BEDROCK_REGION
    base = str(base_url).rstrip("/") if base_url else f"https://bedrock-runtime.{region}.amazonaws.com"
    return f"{base}{CONVERSE_PATH_TEMPLATE.format(model=quote(str(model), safe='.-_'))}"


def build_converse_request(
    model: str,
    messages: list[dict[str, Any]],
    *,
    tools: Iterable[dict[str, Any]] | None = None,
    system: Any = None,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = 4096,
    stop_sequences: list[str] | None = None,
    reasoning: Mapping[str, Any] | None = None,
    prompt_cache: bool = True,
    cache_memory: CachePointRejectionMemory | None = None,
    region: str = DEFAULT_BEDROCK_REGION,
) -> ConverseRequest:
    """Build a Converse request from Atlas/OpenAI-shaped inputs.

    ``max_tokens=None`` omits ``maxTokens`` (the model maximum). Cache markers
    are added only for families that support them and only at positions Bedrock
    has not rejected in this process.
    """
    explicit_system = _system_blocks(system)
    merged_messages = list(messages or [])
    if explicit_system and not any(
        isinstance(message, dict) and message.get("role") in {"system", "developer"}
        for message in merged_messages
    ):
        merged_messages.insert(0, {"role": "system", "content": system})
        explicit_system = []
    system_prompt, converse_messages = convert_messages(merged_messages, model=model)
    if explicit_system:
        system_prompt = explicit_system + (system_prompt or [])

    family = bedrock_model_family(model)
    memory = cache_memory if cache_memory is not None else CACHE_POINT_REJECTIONS
    positions = [
        position for position in cache_point_positions(family, converse_messages)
        if memory.allows(family, position)
    ] if prompt_cache else []

    inference_config: dict[str, Any] = {} if max_tokens is None else {"maxTokens": max_tokens}
    if temperature is not None:
        inference_config["temperature"] = temperature
    if top_p is not None:
        inference_config["topP"] = top_p
    if stop_sequences:
        inference_config["stopSequences"] = list(stop_sequences)

    body: dict[str, Any] = {"messages": converse_messages}
    if system_prompt:
        blocks = list(system_prompt)
        if any(position.section == "system" for position in positions):
            blocks.append(dict(CACHE_POINT))
        body["system"] = blocks

    converse_tools = convert_tools(tools)
    if converse_tools:
        tool_blocks = list(converse_tools)
        if any(position.section == "tools" for position in positions):
            tool_blocks.append(dict(CACHE_POINT))
        body["toolConfig"] = {"tools": tool_blocks}

    for position in positions:
        if position.section != "messages" or position.message_index is None:
            continue
        if 0 <= position.message_index < len(converse_messages):
            converse_messages[position.message_index]["content"].append(dict(CACHE_POINT))

    additional: dict[str, Any] = {}
    if isinstance(reasoning, Mapping):
        if family == "anthropic":
            additional.update(claude_thinking_fields(reasoning, max_tokens))
        elif family == "nova":
            additional.update(nova_reasoning_fields(reasoning, inference_config))
    if additional:
        body["additionalModelRequestFields"] = additional
    if inference_config:
        body["inferenceConfig"] = inference_config
    else:
        body.pop("inferenceConfig", None)

    return ConverseRequest(
        model=str(model), body=body, region=region, family=family, cache_memory=memory,
    )


# ---------------------------------------------------------------------------
# SigV4 signing (boto3/botocore, lazy)
# ---------------------------------------------------------------------------


def _load_boto3() -> Any:
    return require_optional("boto3", feature="the AWS Bedrock Converse transport")


def boto3_sigv4_signer(
    region: str = DEFAULT_BEDROCK_REGION,
    *,
    service: str = BEDROCK_SERVICE,
    credentials: Any = None,
) -> RequestSigner:
    """Build a SigV4 header signer using botocore.

    ``credentials`` may be injected (anything botocore's ``SigV4Auth`` accepts);
    when omitted the boto3 default credential chain is resolved lazily, so an
    environment with no AWS credentials raises a clear ``RuntimeError`` instead
    of sending an unsigned request. ``boto3``/``botocore`` are optional: a
    missing install raises :class:`OptionalDependencyError` with the install
    hint.
    """
    region = str(region or DEFAULT_BEDROCK_REGION).strip() or DEFAULT_BEDROCK_REGION
    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise OptionalDependencyError(
            "botocore is not installed; the AWS Bedrock Converse transport needs it for SigV4. "
            "Install with: pip install boto3"
        ) from exc

    if credentials is None:
        boto3 = _load_boto3()
        session = boto3.Session(region_name=region)
        credentials = session.get_credentials()
        if credentials is None:
            raise BedrockConverseError(
                "AWS credentials not found for the Bedrock Converse transport; configure the AWS "
                "credential chain (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, AWS_PROFILE, a role or "
                "instance profile) or pass signer=<callable> explicitly."
            )
        credentials = credentials.get_frozen_credentials()

    def sign(*, method: str, url: str, headers: dict[str, str], body: bytes) -> Mapping[str, str]:
        request = AWSRequest(method=method, url=url, data=body, headers=headers)
        SigV4Auth(credentials, service, region).add_auth(request)
        return dict(request.headers)

    return sign


def _normalize_signer(signer: Any) -> RequestSigner:
    """Accept a callable or an object exposing ``sign``."""
    if signer is None:
        raise BedrockConverseError("a signer is required for the Bedrock Converse transport")
    if callable(signer):
        return signer
    method = getattr(signer, "sign", None)
    if callable(method):
        return method
    raise TypeError("signer must be callable or expose a callable .sign")


# ---------------------------------------------------------------------------
# Send + self-healing retry
# ---------------------------------------------------------------------------


def _converse_error(message: str, response: HttpResponse) -> BedrockConverseError:
    return BedrockConverseError(
        f"Bedrock Converse request failed (HTTP {response.status_code}): {message}",
        status_code=response.status_code,
        body=message,
        code="bedrock_converse_error",
    )


def send_converse(
    request: ConverseRequest,
    *,
    http_post: Any = None,
    signer: Any = None,
    endpoint: str | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 600.0,
    max_retries: int = 2,
) -> CloudCompletion:
    """Send one Converse request, self-healing cachePoint/redacted rejections.

    ``http_post`` defaults to a real HTTPX POST; ``signer`` defaults to boto3
    SigV4 (raising a clear error when boto3/botocore is absent). The retry loop
    re-sends REAL HTTP after stripping a rejected cachePoint marker or replayed
    redacted-reasoning blocks, bounded by ``max_retries``.
    """
    post = http_post or default_http_post
    sign = _normalize_signer(signer) if signer is not None else boto3_sigv4_signer(request.region)
    url = endpoint or converse_url(request.model, request.region)
    body = request.body
    memory = request.cache_memory if request.cache_memory is not None else CACHE_POINT_REJECTIONS
    attempts = 0
    while True:
        payload = json.dumps(body).encode("utf-8")
        base_headers = {
            "content-type": "application/json",
            "accept": "application/json",
            **dict(headers or {}),
        }
        signed_headers = {**base_headers, **dict(sign(method="POST", url=url, headers=base_headers, body=payload) or {})}
        response = post(url, headers=signed_headers, body=payload, timeout=timeout)
        if 200 <= int(response.status_code) < 300:
            return normalize_converse_response(response.json())
        error_text = response.text
        if attempts < max_retries:
            section = cache_point_rejection_section(error_text)
            if section is not None:
                retry_body = strip_cache_points(body, section)
                if retry_body is not body:
                    memory.record(request.family, CachePointPosition(section))
                    body = retry_body
                    attempts += 1
                    continue
            if _REDACTED_REJECTION_RE.search(error_text):
                retry_body = strip_redacted_reasoning(body)
                if retry_body is not body:
                    body = retry_body
                    attempts += 1
                    continue
        raise _converse_error(error_text[:4000], response)


# ---------------------------------------------------------------------------
# Response normalization
# ---------------------------------------------------------------------------


def _encode_redacted(value: Any) -> str | None:
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return value if isinstance(value, str) and value else None


def _tool_call(tool_use_id: Any, name: Any, input_dict: Any) -> dict[str, Any]:
    return {
        "id": str(tool_use_id or ""),
        "type": "function",
        "function": {"name": str(name or ""), "arguments": json.dumps(input_dict or {}, ensure_ascii=False)},
    }


def normalize_converse_response(response: Mapping[str, Any]) -> CloudCompletion:
    """Bedrock Converse response JSON -> :class:`CloudCompletion`."""
    if not isinstance(response, Mapping):
        raise BedrockConverseError("Bedrock Converse returned a non-object response")
    text_parts: list[str] = []
    reasoning_texts: list[str] = []
    reasoning_details: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    content = (
        ((response.get("output") or {}).get("message") or {}).get("content")
        if isinstance(response.get("output"), Mapping) else None
    )
    for block in content or []:
        if not isinstance(block, Mapping):
            continue
        if isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif isinstance(block.get("reasoningContent"), Mapping):
            reasoning = block["reasoningContent"]
            if isinstance(reasoning.get("reasoningText"), Mapping):
                reasoning = {**reasoning, **reasoning["reasoningText"]}
            thinking = reasoning.get("text")
            if isinstance(thinking, str) and thinking:
                reasoning_texts.append(thinking)
                detail: dict[str, Any] = {"type": "thinking", "thinking": thinking}
                if isinstance(reasoning.get("signature"), str) and reasoning["signature"]:
                    detail["signature"] = reasoning["signature"]
                reasoning_details.append(detail)
            encoded = _encode_redacted(reasoning.get("redactedContent"))
            if encoded:
                reasoning_details.append({"type": "redacted_thinking", "data": encoded})
        elif isinstance(block.get("toolUse"), Mapping):
            tool_use = block["toolUse"]
            tool_calls.append(_tool_call(tool_use.get("toolUseId"), tool_use.get("name"), tool_use.get("input")))
    usage_data = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
    cache_read = int(usage_data.get("cacheReadInputTokens") or 0)
    cache_write = int(usage_data.get("cacheWriteInputTokens") or 0)
    output_tokens = int(usage_data.get("outputTokens") or 0)
    prompt_tokens = int(usage_data.get("inputTokens") or 0) + cache_read + cache_write
    finish_reason = _STOP_REASON_TO_FINISH.get(str(response.get("stopReason") or ""), "stop")
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"
    return CloudCompletion(
        text="\n".join(text_parts),
        tool_calls=tool_calls,
        usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
        },
        finish_reason=finish_reason,
        reasoning_content="\n\n".join(reasoning_texts) or None,
        reasoning_details=reasoning_details,
        raw=dict(response),
    )
