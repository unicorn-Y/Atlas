"""Cross-provider reasoning carrier routing, must-echo padding and rejection memory.

Every model reasons, and a chat-completions route only understands the reasoning
keys it documents. Sending a key a strict serde does not know is an HTTP 400;
omitting the key a must-echo host requires is also an HTTP 400 (DeepSeek V4 on
any later tool turn, Kimi, MiMo, the Portal ``missingno`` stealth model).

Two tables own the decision:

* :data:`REASONING_ECHO_RULES` — the MUST-ECHO tier. A missing value is padded
  with a single space ``" "``, never ``""``: DeepSeek V4 rejects an empty
  string, so a legacy empty pad is upgraded too.
* :data:`REASONING_CARRIER_ROUTES` — which carriers a route reads (first match
  wins). Strict hosts come first because their schemas reject unknown message
  keys (HTTP 400/422). Every other route defaults to ``reasoning_content``, the
  de-facto standard; local engines are split because llama.cpp/SGLang read
  ``reasoning_content`` while vLLM/Ollama read ``reasoning``.

:Aclass:`RejectedCarrierMemory` learns per ``(provider, host, model)`` which
field names a live 400 named, so later calls strip them permanently instead of
re-learning the rejection on every turn. Stored history keeps every carrier;
only wire copies are shaped here.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, NamedTuple

from atlas.models.providers.profile import host_from_base_url, is_local_base_url
from atlas.models.providers.registry import get_profile

logger = logging.getLogger(__name__)

RC = "reasoning_content"
R = "reasoning"
RD = "reasoning_details"
REASONING_CARRIERS: tuple[str, str, str] = (RC, R, RD)
ALL_CARRIERS: frozenset[str] = frozenset(REASONING_CARRIERS)

#: (family, exact providers, lowered providers, model substrings, hosts)
REASONING_ECHO_RULES: tuple[tuple, ...] = (
    ("kimi", frozenset({"kimi-coding", "kimi-coding-cn"}), frozenset(), (),
     ("api.kimi.com", "moonshot.ai", "moonshot.cn")),
    ("deepseek", frozenset(), frozenset({"deepseek"}), ("deepseek",), ("api.deepseek.com",)),
    ("mimo", frozenset(), frozenset({"xiaomi"}), ("mimo",), ("api.xiaomimimo.com", "xiaomimimo.com")),
    # Portal stealth model that 400s on a tool-call turn without reasoning_content.
    ("missingno", frozenset(), frozenset(), ("stealth/missingno",), ()),
)
_ECHO_RULE_BY_FAMILY: dict[str, tuple] = {rule[0]: rule for rule in REASONING_ECHO_RULES}

_DEFAULT_CARRIERS = frozenset({RC})
#: llama.cpp / SGLang read reasoning_content; vLLM / Ollama read reasoning.
_LOCAL_CARRIERS = frozenset({RC, R})
_ALL_CARRIERS = frozenset(REASONING_CARRIERS)
#: "custom" names a user-supplied endpoint, not a local one: its carrier set must
#: follow the local/remote check below rather than the profile's local default.
_DECLARED_CARRIERS_EXEMPT = frozenset({"custom"})

#: (carriers, providers, hosts) — first match wins.
REASONING_CARRIER_ROUTES: tuple[tuple, ...] = (
    # Strict serde hosts: zero carrier keys (400/422 "Extra inputs are not permitted").
    (frozenset(), frozenset({"mistral", "groq", "cerebras", "sambanova"}),
     ("mistral.ai", "groq.com", "cerebras.ai", "sambanova.ai", "hunyuan.cloud.tencent.com")),
    # Fireworks' ChatMessage schema is additionalProperties:false with reasoning_content only.
    (frozenset({RC}), frozenset({"fireworks"}), ("fireworks.ai",)),
    # OpenRouter-format gateways read the unified array, the string, and the alias.
    (_ALL_CARRIERS, frozenset({"openrouter", "kilocode", "ai-gateway", "nous"}),
     ("openrouter.ai", "kilo.ai", "ai-gateway.vercel.sh", "nousresearch.com")),
    # Vendors documenting reasoning_details replay next to reasoning_content.
    (frozenset({RC, RD}), frozenset({"novita", "tencent-tokenhub", "minimax", "minimax-cn"}),
     ("novita.ai", "tokenhub.tencentmaas.com", "tokenhub-intl.tencentcloudmaas.com",
      "minimax.io", "minimaxi.com")),
    # Local engines keep both carriers; "custom" stays out on purpose — a custom
    # endpoint on an unnamed remote host must fall through to the local check.
    (_LOCAL_CARRIERS, frozenset({"ollama-cloud", "lmstudio", "upstage"}), ("ollama.com", "upstage.ai")),
)

_NATIVE_DETAILS_SUFFIX = ".native_assistant"


class ReasoningReplayRoute(NamedTuple):
    """``pad``: must-echo tier (a missing RC is an HTTP 400 → pad ``" "``).
    ``carriers``: keys an assistant wire copy may carry; ``None`` outside
    chat-completions, where a native adapter owns replay (only the pad applies).
    """

    pad: bool
    carriers: frozenset[str] | None


def _normalized_host(base_url: str | None = None, host: str | None = None) -> str:
    return str(host or "").strip().lower().rstrip(".") or host_from_base_url(base_url)


def _host_matches(candidate_host: str, expected: str) -> bool:
    return bool(candidate_host) and (candidate_host == expected or candidate_host.endswith("." + expected))


def _route_host_match(candidate_host: str, hosts: Iterable[str]) -> bool:
    return any(_host_matches(candidate_host, expected) for expected in hosts)


def _provider_match(provider: Any, raw: frozenset[str], lowered: frozenset[str]) -> bool:
    value = str(provider or "").strip()
    return value in raw or value.lower() in lowered


def matches_reasoning_echo_family(
    family: str, provider: Any, model: Any, base_url: Any = None, *, host: str | None = None,
) -> bool:
    """True when (provider, model, endpoint) matches one echo-back family.

    Families can overlap; membership is tested independently. Raises
    ``KeyError`` for an unknown family (a typo must not silently disable echo).
    """
    _, raw_providers, lowered_providers, model_subs, hosts = _ECHO_RULE_BY_FAMILY[family]
    model_lower = str(model or "").lower()
    candidate_host = _normalized_host(str(base_url or ""), host)
    return (
        _provider_match(provider, raw_providers, lowered_providers)
        or any(sub in model_lower for sub in model_subs)
        or _route_host_match(candidate_host, hosts)
    )


def reasoning_echo_family(
    provider: Any, model: Any, base_url: Any = None, *, host: str | None = None,
) -> str | None:
    """``"kimi"`` / ``"deepseek"`` / ``"mimo"`` / ``"missingno"`` (first match), else ``None``."""
    return next(
        (family for family in _ECHO_RULE_BY_FAMILY
         if matches_reasoning_echo_family(family, provider, model, base_url, host=host)),
        None,
    )


def needs_reasoning_echo(
    provider: Any, model: Any, base_url: Any = None, *, host: str | None = None,
) -> bool:
    """True when the endpoint requires reasoning_content echo-back on later turns."""
    if reasoning_echo_family(provider, model, base_url, host=host) is not None:
        return True
    profile = get_profile(str(provider or ""))
    return bool(profile is not None and profile.reasoning_echo)


def route_reasoning_carriers(
    provider: Any, base_url: Any = None, *, host: str | None = None,
) -> frozenset[str]:
    """Reasoning carriers the chat-completions route reads (before rejections)."""
    provider_lower = str(provider or "").strip().lower()
    candidate_host = _normalized_host(str(base_url or ""), host)
    declared = get_profile(provider_lower)
    if declared is not None and declared.strict_hosts and _route_host_match(candidate_host, declared.strict_hosts):
        return frozenset()
    carriers = next(
        (frozenset(carriers) for carriers, providers, hosts in REASONING_CARRIER_ROUTES
         if provider_lower in providers or _route_host_match(candidate_host, hosts)),
        None,
    )
    if carriers is None and declared is not None and not declared.is_local \
            and provider_lower not in _DECLARED_CARRIERS_EXEMPT:
        # A profile's declared carriers win over the generic default for remote
        # hosts; local detection below still applies when no profile is known.
        carriers = frozenset(declared.reasoning_carriers)
    if carriers is None:
        carriers = _LOCAL_CARRIERS if (
            is_local_base_url(str(base_url or "")) or (declared is not None and declared.is_local)
        ) else _DEFAULT_CARRIERS
    if RD not in carriers and declared is not None and str(
        getattr(declared, "native_reasoning_details_type", "") or ""
    ):
        carriers = carriers | {RD}
    return carriers


def reasoning_replay_route(
    provider: Any,
    model: Any,
    base_url: Any = None,
    *,
    host: str | None = None,
    api_mode: str = "openai",
    rejected: Iterable[str] = (),
    echo_opt_in: bool = False,
) -> ReasoningReplayRoute:
    """Replay decision for one route (deterministic → byte-stable wire prefix)."""
    pad = bool(echo_opt_in) or needs_reasoning_echo(provider, model, base_url, host=host)
    if str(api_mode or "openai") not in {"openai", "chat_completions"}:
        return ReasoningReplayRoute(pad, None)
    carriers = route_reasoning_carriers(provider, base_url, host=host) - frozenset(rejected)
    # A strict route never gets a reasoning key, not even the must-echo pad.
    return ReasoningReplayRoute(pad and RC in carriers, carriers)


def _replayable_reasoning_text(message: dict) -> str | None:
    for key in (RC, R):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _filter_private_details(value: Any) -> list[dict] | None:
    """Keep only private ``*.native_assistant`` records on a strict route."""
    private = [
        item for item in (value if isinstance(value, list) else ())
        if isinstance(item, dict) and str(item.get("type") or "").endswith(_NATIVE_DETAILS_SUFFIX)
    ]
    return private or None


def _apply_to_copy(
    message: dict, *, pad: bool, carriers: frozenset[str] | None, rejected: frozenset[str],
) -> dict:
    wire = dict(message)
    if wire.get("role") != "assistant":
        return wire
    text = _replayable_reasoning_text(wire)
    if carriers is None:
        # Native-adapter wire: only the must-echo pad rides here.
        if pad:
            existing = wire.get(RC)
            if isinstance(existing, str) and existing:
                wire[RC] = existing
            elif isinstance(wire.get(R), str) and wire[R] and not wire.get("tool_calls"):
                wire[RC] = wire[R]
            else:
                wire[RC] = " "
        return wire
    effective = carriers - rejected
    if RC in effective and (text is not None or pad):
        wire[RC] = text if text is not None else " "
    else:
        wire.pop(RC, None)
    if R in effective and text is not None:
        wire[R] = text
    else:
        wire.pop(R, None)
    if RD not in effective:
        private = _filter_private_details(wire.pop(RD, None))
        if private:
            wire[RD] = private
    return wire


def apply_reasoning_content_policy(
    messages: Any,
    provider: Any,
    base_url: Any = None,
    model: Any = None,
    *,
    host: str | None = None,
    rejected: Iterable[str] = (),
    api_mode: str = "openai",
    echo_opt_in: bool = False,
) -> list[dict]:
    """Return a WIRE COPY of ``messages`` shaped for this route's carriers.

    Only the carrier keys the route actually reads survive; a must-echo route
    pads a missing value with a single space. The input list and its dicts are
    never mutated. Non-assistant messages pass through untouched (copied).
    """
    route = reasoning_replay_route(
        provider, model, base_url, host=host, api_mode=api_mode,
        rejected=rejected, echo_opt_in=echo_opt_in,
    )
    rejected_set = frozenset(str(key) for key in rejected if str(key) in ALL_CARRIERS)
    source = messages if isinstance(messages, list) else []
    return [
        _apply_to_copy(message, pad=route.pad, carriers=route.carriers, rejected=rejected_set)
        if isinstance(message, dict) else message
        for message in source
    ]


# ---------------------------------------------------------------------------
# Session-level 400 field rejection learning
# ---------------------------------------------------------------------------

#: Provider error bodies (lowercased substrings) for "this request carries a key
#: my schema does not know".
_UNKNOWN_FIELD_PHRASES: tuple[str, ...] = (
    "extra inputs are not permitted", "is unsupported", "no such field", "unknown field",
    "unrecognized request argument", "unrecognized field", "unknown parameter", "unexpected field",
    "additional propert", "unknown key",
)
_NAMED_FIELD_RES: dict[str, re.Pattern[str]] = {
    RC: re.compile(r"(?<![\w])reasoning_content(?![\w])"),
    RD: re.compile(r"(?<![\w])reasoning_details(?![\w])"),
    # The bare word is also a top-level request parameter; only a message-path
    # mention counts as a carrier rejection.
    R: re.compile(r"messages[^\n]{0,80}?(?<![\w])reasoning(?![\w])"),
}
#: Alias collision: the schema reads ``reasoning`` as an alias of
#: ``reasoning_content``, so a message carrying both is rejected.
_DUPLICATE_FIELD_RE = re.compile(r"duplicate field[^a-z0-9_]{0,4}([a-z_][a-z0-9_]*)")
_KEYLESS_COLLISION_PHRASES: tuple[str, ...] = ("use one reasoning field per message",)


def rejected_reasoning_fields(
    error_text: Any, sent_messages: Any = None, *, must_echo: bool = False,
) -> frozenset[str]:
    """Reasoning keys to drop after a schema rejection of a sent carrier.

    Unknown field: strict schemas name the offending key; the drop is widened
    to the keys the same schema rejects next (a rejected ``reasoning_details``
    also takes ``reasoning``; a rejected ``reasoning_content`` takes all three).
    Alias collision is the opposite case: ``reasoning_content`` is read and
    kept, only the carrier riding next to it is dropped. A complaint about a
    key that is not a carrier learns nothing.
    """
    body = str(error_text or "").lower()
    assistant = [
        message for message in (sent_messages if isinstance(sent_messages, list) else ())
        if isinstance(message, dict) and message.get("role") == "assistant"
    ]
    if any(phrase in body for phrase in _KEYLESS_COLLISION_PHRASES):
        return frozenset(
            key for message in assistant if RC in message
            for key in (R, RD) if key in message
        )
    if {match.group(1) for match in _DUPLICATE_FIELD_RE.finditer(body)} & {RC, R}:
        return frozenset({R}) if any(RC in message and R in message for message in assistant) else frozenset()
    if not any(phrase in body for phrase in _UNKNOWN_FIELD_PHRASES):
        return frozenset()
    sent = {key for message in assistant for key in REASONING_CARRIERS if key in message}
    named = {key for key, pattern in _NAMED_FIELD_RES.items() if pattern.search(body)}
    if not named:
        return frozenset()
    if must_echo:
        # Must-echo routes 400 on any turn WITHOUT reasoning_content; a body
        # naming it is a value complaint, never a schema that lacks the field.
        # Nothing else named → nothing to learn.
        if not (named - {RC}):
            return frozenset()
        named = named - {RC}
    if sent:
        fields = frozenset(sent & (ALL_CARRIERS if RC in named else frozenset({R, RD})))
    else:
        fields = frozenset(ALL_CARRIERS if RC in named else ({RD, R} if RD in named else {R}))
    return fields


class RejectedCarrierMemory:
    """Per-session ``(provider, host, model)`` memory of rejected carrier fields.

    The router records a 400 once, and every later wire build for that exact
    route strips the learned keys — no repeat 400, no loop. History itself is
    never rewritten.
    """

    def __init__(self) -> None:
        self._routes: dict[tuple[str, str, str], set[str]] = {}

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def route_key(provider: Any, host_or_base_url: Any, model: Any) -> tuple[str, str, str]:
        """Normalized memory key; accepts a host name or a full base URL."""
        return (
            str(provider or "").strip().lower(),
            _normalized_host(str(host_or_base_url or ""), None),
            str(model or "").strip().lower(),
        )

    def rejected(self, provider: Any, host_or_base_url: Any, model: Any) -> frozenset[str]:
        with_key = self.route_key(provider, host_or_base_url, model)
        return frozenset(self._routes.get(with_key, ()))

    def note_rejection(
        self, provider: Any, host_or_base_url: Any, model: Any, error_text: Any,
        sent_messages: Any = None,
    ) -> frozenset[str]:
        """Remember rejected field names parsed from a 400 body; return NEW ones.

        Empty result means "nothing new to retry". Never raises.
        """
        try:
            must_echo = needs_reasoning_echo(provider, model, host_or_base_url)
            fields = rejected_reasoning_fields(error_text, sent_messages, must_echo=must_echo)
            key = self.route_key(provider, host_or_base_url, model)
            known = self._routes.setdefault(key, set())
            new = fields - known
            if new:
                known.update(new)
                logger.info(
                    "reasoning carrier rejection learned: provider=%s host=%s model=%s fields=%s",
                    key[0], key[1], key[2], sorted(new),
                )
            return frozenset(new)
        except Exception:  # noqa: BLE001 - recovery must never crash the turn
            logger.debug("could not parse reasoning carrier rejection", exc_info=True)
            return frozenset()

    def filter_messages(
        self, messages: Any, provider: Any, host_or_base_url: Any, model: Any, *,
        api_mode: str = "openai",
    ) -> list[dict]:
        """Wire copy with the learned rejections stripped (policy still applies)."""
        return apply_reasoning_content_policy(
            messages, provider, host_or_base_url, model,
            rejected=self.rejected(provider, host_or_base_url, model),
            api_mode=api_mode,
        )

    def clear(self, provider: Any = None, host: Any = None, model: Any = None) -> None:
        if provider is None:
            self._routes.clear()
            return
        self._routes.pop(self.route_key(provider, host, model), None)

    def snapshot(self) -> dict[tuple[str, str, str], tuple[str, ...]]:
        return {key: tuple(sorted(values)) for key, values in sorted(self._routes.items())}


__all__ = [
    "ALL_CARRIERS",
    "RC",
    "R",
    "RD",
    "REASONING_CARRIERS",
    "REASONING_CARRIER_ROUTES",
    "REASONING_ECHO_RULES",
    "RejectedCarrierMemory",
    "ReasoningReplayRoute",
    "apply_reasoning_content_policy",
    "matches_reasoning_echo_family",
    "needs_reasoning_echo",
    "reasoning_echo_family",
    "reasoning_replay_route",
    "rejected_reasoning_fields",
    "route_reasoning_carriers",
]