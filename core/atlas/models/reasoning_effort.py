"""Canonical reasoning-effort vocabulary and wire clamping.

Atlas vendored copy — DO NOT hand-edit the vocabulary logic here.
Source: NousResearch/hermes-agent (MIT), `agent/reasoning_effort.py`,
commit e287231d7906bcce5bc373d20fb2e3e1e6427220, copied verbatim 2026-10-02.
See THIRD_PARTY_NOTICES.md and docs/plan/VENDORED.md for the registration.

Hermes' internal effort ladder (``VALID_REASONING_EFFORTS`` plus ``none``) is wider than any
single provider wire accepts; hand-rolled per-transport maps leaked new levels (``ultra``) to
wires that 400 and inverted the ladder (unknown → weak default). Single source of truth:
:data:`EFFORT_LADDER` (low→high), :func:`clamp_effort` (verbatim if supported, else the
nearest WEAKER level; only when nothing weaker exists the weakest supported), and named
wire-vocabulary constants so call sites declare data. Rules: wire shape stays local, only the
vocabulary math lives here; unset stays unset (never invent an effort); when a provider
rejects a level fix its declared set, never a predicate.
"""


from __future__ import annotations

import re
from typing import Any, Optional, Sequence

#: Matches ``k3`` as a delimited token (``k3``, ``k3-256k``, ``kimi-k3-cot``), never K2-era names (``kimi-k2.6``).
# From #76427 by @ruizanthony.
_KIMI_K3_SLUG_RE = re.compile(r"(?:^|[^a-z0-9])k3(?:[^a-z0-9]|$)")

# Canonical low→high ordering for nearest-level clamping. Includes "none" so an explicit
# disable can be clamped when a provider publishes it as a level. ``ultra`` is Hermes-internal
# (the Codex product tier): no wire accepts it, every declared set stops at ``max``.
EFFORT_LADDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")

#: Widest OpenAI-compatible wire vocabulary (OpenRouter, Nous Portal).
OPENAI_COMPAT_WIRE_EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: OpenAI/Codex Responses per model generation (live-verified): ``minimal`` is rejected by
#: both (clamps to low); ``max`` is gpt-5.6 / gpt-6-tier only (legacy = 5.5 and older).
CODEX_GPT56_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
CODEX_LEGACY_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh")
# GPT-6 Astra is account-gated and its Responses API accepts no disable/minimal
# wire level; callers normalize those requests to ``low`` at the transport boundary.
CODEX_ASTRA_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
ASTRA_MODEL_IDS: frozenset[str] = frozenset({"gpt-6-astra", "gpt-6-astra-900k"})
#: GPT-6.2 Astra/Sol take the no-disable low..max ladder (live-verified upstream sync).
GPT62_MODEL_IDS: frozenset[str] = frozenset({"gpt-6.2-astra", "gpt-6.2-sol"})
#: GPT-6 Sol/Terra/Luna (the 5.6 successors; ``-pro``/``-900k``/dated snapshots share the prefix).
GPT6_TIER_PREFIXES: tuple[str, ...] = ("gpt-6-sol", "gpt-6-luna")
#: GPT-6.1 Sol takes Astra's ``low..max`` ladder (``none`` 400s, live 2026-09-29) without Astra's
#: account gating, so it stays in the static catalogs.
NO_DISABLE_TIER_PREFIXES: tuple[str, ...] = ("gpt-6.1-sol",)
DAYBREAK_MODEL_IDS: frozenset[str] = frozenset(
    {"gpt-daybreak-blue-latest", "gpt-daybreak-blue-latest-900k"}
)

#: xAI Responses — Grok 4.6+ accepts xhigh; older Grok tops out at high.
XAI_GROK46_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
XAI_LEGACY_EFFORTS: tuple[str, ...] = ("low", "medium", "high")

#: Actual Computer relays (SGLang/vLLM).
ACTUAL_RELAY_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "max")

#: Moonshot/Kimi K3 (server default high) vs K2-era models. K3 quirks: ``high`` is K3's
#: positional middle AND server default, so ``medium`` rounds to it rather than down to
#: ``low``; ``xhigh`` rounds up to ``max`` (K3's top tier).
KIMI_K3_EFFORTS: tuple[str, ...] = ("low", "high", "max")
KIMI_K2_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
KIMI_K3_OVERRIDES: dict[str, str] = {"medium": "high", "xhigh": "max"}

#: OpenCode "Ox Alpha" (x-preview-f-free): thinking cannot be disabled and the wire accepts
#: exactly low/high/max (medium/none/xhigh 400); xhigh rounds up.
OX_ALPHA_EFFORTS: tuple[str, ...] = ("low", "high", "max")
OX_ALPHA_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Tencent TokenHub / Nebius Token Factory / Upstage Solar: plain three-level knobs.
TOKENHUB_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
NEBIUS_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
SOLAR_EFFORTS: tuple[str, ...] = ("low", "medium", "high")

#: GLM-5.2 native knob: exactly ``high`` (its minimum thinking level) and ``max``; GLM-5.3
#: widens it to a graded scale (live-verified, monotonic). ``xhigh`` requests the top tier.
GLM52_EFFORTS: tuple[str, ...] = ("high", "max")
GLM52_OVERRIDES: dict[str, str] = {"xhigh": "max"}
# : GLM-5.3 widens the knob to a graded low/medium/high/max scale — verified : live on
# api.z.ai/api/coding/paas/v4 (issue #91789, 2026-08-21): every : level accepted with monotonic
# reasoning-token scaling (low=4, medium=11, : high=98, max=125 on the probe prompt).
GLM53_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
GLM53_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: DeepSeek V4 OpenAI-compat endpoint; ``xhigh`` requests the top tier.
DEEPSEEK_V4_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "max")
DEEPSEEK_V4_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Ollama Cloud /v1/chat/completions: rejects ``minimal`` with HTTP 400.
OLLAMA_CLOUD_EFFORTS: tuple[str, ...] = ("none", "low", "medium", "high", "max")
OLLAMA_CLOUD_OVERRIDES: dict[str, str] = {"xhigh": "max"}

#: Meta Model API (Muse): rejects ``none``.
META_AI_EFFORTS: tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh")


def is_astra_model(model: Optional[str]) -> bool:
    """``gpt-6-astra`` or its Hermes-side ``-900k`` picker alias, with or without a ``vendor/`` prefix.
    The single home for the slug set: picker gating, effort vocabulary and the request sanitizer all
    key off it, so a new Astra alias is one edit."""
    return (model or "").strip().lower().rsplit("/", 1)[-1] in ASTRA_MODEL_IDS


def codex_supported_efforts(model: Optional[str]) -> tuple[str, ...]:
    """Supported effort set for an OpenAI/Codex Responses model."""
    bare = (model or "").strip().lower().rsplit("/", 1)[-1]
    if is_astra_model(model) or bare in GPT62_MODEL_IDS or bare.startswith(NO_DISABLE_TIER_PREFIXES):
        return CODEX_ASTRA_EFFORTS
    return (
        CODEX_GPT56_EFFORTS
        if "gpt-5.6" in bare or bare.startswith(GPT6_TIER_PREFIXES) or bare in DAYBREAK_MODEL_IDS
        else CODEX_LEGACY_EFFORTS
    )


def kimi_supported_efforts(model: Optional[str]) -> tuple[str, ...]:
    """Supported effort set for a Moonshot/Kimi slug (bare ``k3``, ``k3-256k``, ``kimi-k3*`` → K3).

    K3 is served as the bare slug ``k3``, plan variants like ``k3-256k``, and the ``kimi-k3*`` aliases; its
    documented set is low/high/max. Everything earlier speaks low/medium/high. Boundary-matched so K2-era
    names (``kimi-k2.6``) never match (detection regex from #76427 by @ruizanthony).
    """
    m = (model or "").strip().lower().split("/")[-1]
    return KIMI_K3_EFFORTS if _KIMI_K3_SLUG_RE.search(m) else KIMI_K2_EFFORTS


def clamp_effort(
    effort: Optional[str], supported: Optional[Sequence[str]], overrides: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Clamp a requested reasoning effort onto a wire's supported levels.

    ``overrides`` (a declared vendor mapping, e.g. Kimi K3 ``medium → high``) is consulted
    first. Otherwise the request passes through unchanged when it is supported, when the
    supported set is unknown/empty, or when it isn't a recognized ladder level (custom
    providers may use bespoke names). Else the **nearest weaker** supported level is returned
    so a clamp never escalates cost; when nothing weaker exists, the weakest supported level
    (the provider's floor is the closest honest match). Monotonic: a stronger request never
    resolves weaker than a weaker request would.
    """
    requested = str(effort or "").strip().lower()
    if not requested or not supported:
        return effort
    supported_norm = [lvl for lvl in (str(s).strip().lower() for s in supported) if lvl in EFFORT_LADDER]
    if not supported_norm or requested in supported_norm:
        return effort
    if overrides and overrides.get(requested) in supported_norm:
        return overrides[requested]
    if requested not in EFFORT_LADDER:
        return effort
    # "none" disables reasoning — never a degradation target for an enabled ask
    # (clamping "minimal" to "none" would silently switch thinking off).
    candidates = [level for level in supported_norm if level != "none"]
    if not candidates:
        return effort
    requested_idx = EFFORT_LADDER.index(requested)
    below = [level for level in candidates if EFFORT_LADDER.index(level) < requested_idx]
    return max(below, key=EFFORT_LADDER.index) if below else min(candidates, key=EFFORT_LADDER.index)


def route_supported_efforts(provider: Optional[str], model: Optional[str]) -> tuple[str, ...]:
    """Levels the (provider, model) route's ENTRY clamp accepts: the Codex/OpenAI Responses set per
    model generation, else the widest OpenAI-compatible vocabulary (narrower providers clamp again
    downstream, never upward)."""
    if (provider or "").strip().lower() == "openai-codex":
        return codex_supported_efforts(model)
    return OPENAI_COMPAT_WIRE_EFFORTS


def effort_display_label(effort: Optional[str], provider: Optional[str] = None, model: Optional[str] = None) -> str:
    """Picker / ``/reasoning`` status label for a ladder level: the level itself when the route sends
    it verbatim, else ``"<level> (sends <clamped> on this route)"`` so a Hermes-internal step such as
    ``ultra`` (#61634) is never presented as a distinct wire level the route does not have."""
    requested = str(effort or "").strip().lower()
    clamped = clamp_effort(requested, route_supported_efforts(provider, model))
    return requested if not requested or clamped == requested else f"{requested} (sends {clamped} on this route)"


def requested_effort(reasoning_config: Optional[dict]) -> Optional[str]:
    """The user's explicit effort, or None (absent/malformed config, no effort, or reasoning
    disabled) — callers then omit the wire field."""
    if not isinstance(reasoning_config, dict) or reasoning_config.get("enabled") is False:
        return None
    return str(reasoning_config.get("effort") or "").strip().lower() or None


def clamp_reasoning_config(reasoning_config: Optional[dict], supported: Sequence[str] = OPENAI_COMPAT_WIRE_EFFORTS) -> Optional[dict]:
    """Return ``reasoning_config`` with its ``effort`` clamped onto ``supported`` (non-dicts and
    configs without an effort pass through untouched).

    The entry clamp for an OpenAI-compatible chat-completions request builder: Hermes-internal
    ``ultra`` never reaches a wire (#89503 main transport, #112010 aux/MoA), while provider
    profiles with narrower vocabularies clamp again downstream. Unset stays unset.
    """
    if not isinstance(reasoning_config, dict):
        return reasoning_config
    effort = str(reasoning_config.get("effort") or "").strip().lower()
    clamped = clamp_effort(effort, supported) if effort else effort
    return {**reasoning_config, "effort": clamped} if clamped != effort else reasoning_config


def thinking_toggle_extras(
    reasoning_config: Optional[dict],
    efforts: Sequence[str],
    overrides: Optional[dict[str, str]] = None,
    *,
    always_emit_toggle: bool = False,
) -> tuple[dict, dict]:
    """Translate a reasoning config onto the Moonshot/DeepSeek chat_completions wire:
    ``extra_body.thinking`` toggle and top-level ``reasoning_effort``.

    Moonshot 400s when both are sent, so by default the effort (when it lands in
    ``efforts``) replaces the toggle. DeepSeek instead requires the toggle on every
    request (an omitted toggle defaults thinking on and then demands
    ``reasoning_content`` echoes), hence ``always_emit_toggle``. A requested effort of
    ``none`` is not a level on these wires; it falls back to the plain toggle.
    """
    if isinstance(reasoning_config, dict) and reasoning_config.get("enabled") is False:
        return {"thinking": {"type": "disabled"}}, {}
    effort = requested_effort(reasoning_config)
    clamped = clamp_effort(None if effort == "none" else effort, efforts, overrides)
    if clamped in efforts:
        return ({"thinking": {"type": "enabled"}} if always_emit_toggle else {}), {"reasoning_effort": clamped}
    return {"thinking": {"type": "enabled"}}, {}


def ox_alpha_reasoning_extras(reasoning_config: Optional[dict], model: Optional[str]) -> tuple[dict, dict]:
    """Ox Alpha (``x-preview-f-free``) ``reasoning_effort`` translation for the
    opencode-zen profile (low/high/max only; anything else 400s)."""
    if (model or "").strip().rsplit("/", 1)[-1].lower() != "x-preview-f-free":
        return {}, {}
    effort = requested_effort(reasoning_config)
    clamped = clamp_effort(None if effort == "none" else effort, OX_ALPHA_EFFORTS, OX_ALPHA_OVERRIDES)
    return ({}, {"reasoning_effort": clamped}) if clamped in OX_ALPHA_EFFORTS else ({}, {})


# ---------------------------------------------------------------------------
# Gemini 4 thinking levels (live-verified on AI Studio / Vertex, 2026-10-13)
# ---------------------------------------------------------------------------
#: Gemini 4 ``thinkingLevel`` set: thinking cannot be disabled, and both
#: ``minimal`` and the legacy numeric ``thinkingBudget`` answer HTTP 400.
GEMINI4_THINKING_LEVELS: tuple[str, ...] = ("low", "medium", "high")

#: Gemini 4 models with a fourth ``xhigh`` level (Argon and Carbon answer 400
#: to it), on AI Studio and Vertex.
GEMINI4_XHIGH_MODELS: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-4-neon")

#: Budget hint for pre-Gemini-4 models (the numeric style those wires accept).
_GEMINI_BUDGET_BY_EFFORT: dict[str, int] = {
    "none": 0, "minimal": 512, "low": 1024, "medium": 4096,
    "high": 8192, "xhigh": 16384, "max": 24576, "ultra": 24576,
}

_GEMINI_CONFIG_MODEL_PREFIXES = ("gemini-4", "gemini-3", "gemini-2.5", "gemma-3")

_CAMEL_TO_SNAKE = {
    "thinkingLevel": "thinking_level",
    "thinkingBudget": "thinking_budget",
    "includeThoughts": "include_thoughts",
}


def bare_gemini_model_id(model: Optional[str]) -> str:
    """Strip Gemini's own provider prefix from an aggregator-style model id.

    The native Gemini client puts this id in the request URL, so thinking rules
    keyed on the model must see the same id. Import-light (no HTTP stack).
    """
    name = (model or "").strip()
    for prefix in ("google/", "gemini/"):
        if name.lower().startswith(prefix):
            return name[len(prefix):].strip() or name
    return name


def snake_case_gemini_thinking_config(thinking_config: Any) -> dict:
    """CamelCase ``thinkingConfig`` → snake_case keys for Google's OpenAI-compat
    layer (``extra_body.google.thinking_config``). Values are preserved."""
    if not isinstance(thinking_config, dict):
        return {}
    return {
        _CAMEL_TO_SNAKE.get(str(key), str(key)): value
        for key, value in thinking_config.items()
        if value is not None
    }


def gemini_top_thinking_level(
    model: Optional[str], reasoning_config: object, thinking_config: Any,
) -> dict:
    """``thinking_config`` with ``xhigh`` for efforts above ``high`` on the models
    that take it (the shared Gemini 4 mapping stops at ``high``)."""
    if not isinstance(thinking_config, dict):
        return {}
    name = bare_gemini_model_id(model).lower()
    effort = str(reasoning_config.get("effort") or "").strip().lower() \
        if isinstance(reasoning_config, dict) else ""
    above_high = effort in EFFORT_LADDER and EFFORT_LADDER.index(effort) >= EFFORT_LADDER.index("xhigh")
    current = thinking_config.get("thinkingLevel", thinking_config.get("thinking_level"))
    if name.startswith(GEMINI4_XHIGH_MODELS) and above_high and current == "high":
        out = dict(thinking_config)
        if "thinkingLevel" in out:
            out["thinkingLevel"] = "xhigh"
        if "thinking_level" in out:
            out["thinking_level"] = "xhigh"
        return out
    return thinking_config


def gemini_thinking_config(model: Optional[str], reasoning_config: object) -> Optional[dict]:
    """Native Gemini ``thinkingConfig`` (camelCase) for an Atlas reasoning config.

    ``None`` when the model takes no such field or no reasoning config is set.
    Gemini 4 never emits ``minimal`` or ``thinkingBudget`` (both 400): thinking
    cannot be disabled there, so a disable request degrades to ``low``. Gemini
    4 xhigh models lift ``xhigh`` above ``high`` via :func:`gemini_top_thinking_level`.
    """
    cfg = reasoning_config if isinstance(reasoning_config, dict) else None
    if cfg is None:
        return None
    bare = bare_gemini_model_id(model).lower()
    if not bare.startswith(_GEMINI_CONFIG_MODEL_PREFIXES):
        return None
    effort = requested_effort(cfg)
    disabled = cfg.get("enabled") is False or effort in {"none", "off", "false", "disabled"}
    if not effort and not disabled:
        return None
    if bare.startswith("gemini-4"):
        levels = (
            ("low", "medium", "high", "xhigh")
            if bare.startswith(GEMINI4_XHIGH_MODELS) else GEMINI4_THINKING_LEVELS
        )
        if disabled:
            level = "low"
        else:
            clamped = clamp_effort(effort, levels)
            level = clamped if clamped in levels else "low"
        return gemini_top_thinking_level(bare, cfg, {"thinkingLevel": level, "includeThoughts": True})
    if disabled:
        return {"thinkingBudget": 0}
    level = clamp_effort(effort, tuple(_GEMINI_BUDGET_BY_EFFORT))
    budget = _GEMINI_BUDGET_BY_EFFORT.get(str(level or "").lower())
    return {"thinkingBudget": budget} if budget is not None else None


def solstice_thinking_config(
    model: Optional[str],
    reasoning_config: object,
    levels_resolver: Any = None,
) -> Optional[dict]:
    """Per-model native ``thinking_config`` (``includeThoughts`` + ``thinkingLevel``).

    ``levels_resolver(model)`` returns the model's allowed level tuple (the
    quota endpoint's hardcoded sets) or ``None`` for a model outside that list,
    in which case the shared Gemini mapping is used.
    """
    model_id = bare_gemini_model_id(model)
    resolved_levels = levels_resolver(model_id) if callable(levels_resolver) else None
    levels = tuple(resolved_levels) if resolved_levels else ()
    if not levels:
        return gemini_thinking_config(model_id, reasoning_config)
    cfg = reasoning_config if isinstance(reasoning_config, dict) else None
    if cfg is None:
        return {"includeThoughts": True, "thinkingLevel": "medium" if "medium" in levels else levels[-1]}
    effort = requested_effort(cfg)
    if cfg.get("enabled") is False or effort in {"none", "off", "false", "disabled"}:
        level = "low" if "low" in levels else levels[0]
    elif not effort:
        level = "medium" if "medium" in levels else levels[-1]
    else:
        clamped = clamp_effort(effort, levels)
        level = clamped if clamped in levels else ("medium" if "medium" in levels else levels[-1])
    return {"includeThoughts": True, "thinkingLevel": level}


# ---------------------------------------------------------------------------
# Provider-specific thinking switches (accepted-and-dropped traps)
# ---------------------------------------------------------------------------
# DashScope documents ``preserve_thinking`` (Qwen3.6+ and the Kimi K2.6/K2.7 it
# hosts) and a top-level ``clear_thinking`` (its GLM-5.x) as the switches that
# make the server KEEP replayed prior-turn reasoning; without them the replay is
# accepted and silently dropped.
_DASHSCOPE_PRESERVE_MODELS = ("qwen3.6", "qwen3.7", "qwen3.8", "kimi-k2.6", "kimi-k2.7")


def dashscope_preserve_thinking_extras(model: Optional[str]) -> dict:
    """``extra_body`` keys that keep replayed reasoning on a DashScope-hosted model."""
    m = (model or "").strip().lower()
    if any(token in m for token in _DASHSCOPE_PRESERVE_MODELS):
        return {"preserve_thinking": True}
    if m.rsplit("/", 1)[-1].startswith("glm-5"):
        return {"clear_thinking": False}
    return {}


def generic_nested_reasoning(reasoning_config: Optional[dict]) -> dict:
    """The OpenAI-compatible ``extra_body`` fallback for a route whose profile
    declares no reasoning shape: ``{}`` with no config, ``{"reasoning": {"enabled":
    False}}`` when disabled, else ``{"reasoning": {"enabled": True, "effort":
    <effort or medium>}}``."""
    if not reasoning_config or not isinstance(reasoning_config, dict):
        return {}
    if reasoning_config.get("enabled") is False:
        return {"reasoning": {"enabled": False}}
    return {"reasoning": {"enabled": True, "effort": reasoning_config.get("effort") or "medium"}}


def tokenhub_effort(requested: Optional[str]) -> str:
    """TokenHub's top-level ``reasoning_effort``: ``high`` when no level was
    chosen, else the request clamped to low/medium/high."""
    return "high" if requested is None else clamp_effort(requested, TOKENHUB_EFFORTS)


def chat_endpoint_efforts(model: Optional[str] = None, base_url: Optional[str] = None) -> tuple[str, ...]:
    """Levels an OpenAI-compatible chat request to *base_url* may carry for *model*.

    The endpoint decides, whatever provider name the route carries. Atlas has no
    local-runtime capability probe, so every endpoint gets the widest
    OpenAI-compatible vocabulary; a strictly narrower provider clamps again
    downstream (never upward). Signature kept compatible with the reference
    implementation so callers can pass both arguments positionally.
    """
    return OPENAI_COMPAT_WIRE_EFFORTS


# ---------------------------------------------------------------------------
# Provider-declared toggle wrappers (mutual exclusion vs always-emit)
# ---------------------------------------------------------------------------

def _thinking_capable_deepseek(model: Optional[str]) -> bool:
    name = (model or "").strip().lower().rsplit("/", 1)[-1]
    return (name.startswith("deepseek-v") and not name.startswith("deepseek-v3")) or name == "deepseek-flash"


def deepseek_thinking_extras(reasoning_config: Optional[dict], model: Optional[str] = None) -> tuple[dict, dict]:
    """DeepSeek V4+ chat wire: ``thinking`` is emitted on EVERY request.

    Omitting it lets the server default thinking ON and then demand a
    ``reasoning_content`` echo on later turns; an explicit toggle keeps the
    user's setting honoured. ``enabled: false`` (or an effort spelling of "off")
    becomes ``thinking: {type: disabled}``.
    """
    if not _thinking_capable_deepseek(model):
        return {}, {}
    if isinstance(reasoning_config, dict):
        effort = str(reasoning_config.get("effort") or "").strip().lower()
        if reasoning_config.get("enabled") is False or effort in {"none", "false", "disabled"}:
            return {"thinking": {"type": "disabled"}}, {}
    return thinking_toggle_extras(
        reasoning_config, DEEPSEEK_V4_EFFORTS, DEEPSEEK_V4_OVERRIDES, always_emit_toggle=True,
    )


def moonshot_thinking_extras(reasoning_config: Optional[dict], model: Optional[str] = None) -> tuple[dict, dict]:
    """Moonshot/Kimi: ``thinking`` and ``reasoning_effort`` are mutually exclusive
    (sending both is an HTTP 400), so an accepted effort replaces the toggle.
    K2.x keeps replayed prior-turn reasoning only with ``thinking.keep: "all"``;
    K3 keeps it unconditionally."""
    extra_body, top_level = thinking_toggle_extras(
        reasoning_config, kimi_supported_efforts(model), KIMI_K3_OVERRIDES,
    )
    thinking = extra_body.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled" and "k2" in (model or "").lower():
        extra_body["thinking"] = {**thinking, "keep": "all"}
    return extra_body, top_level


# ---------------------------------------------------------------------------
# Reasoning-only answer promotion
# ---------------------------------------------------------------------------
_ANSWER_IN_REASONING_CAPABILITY = "answer_in_reasoning"
_NEMOTRON_PARSER_MODEL_MARKER = "nemotron-3.5-lightning"
_CLEAN_STOP_REASONS = frozenset({"stop", "end", "eos", ""})


def _route_field(route: Any, name: str, default: Any = None) -> Any:
    if isinstance(route, dict):
        return route.get(name, default)
    return getattr(route, name, default)


def should_promote_reasoning_answer(
    route: Any, finish_reason: Any, has_visible_answer: bool,
) -> bool:
    """True when a reasoning-only clean stop may be promoted to the visible answer.

    A field name is not provenance: OpenRouter, DeepSeek, Bedrock and several
    adapters all put private chain-of-thought in ``reasoning``. Promotion is
    therefore limited to trusted routes, decided from the *live* route passed by
    the caller (fallback activation / model switches never carry a decision to
    another route):

    * an explicit ``answer_in_reasoning`` capability opt-in on the route,
    * or the local Nemotron-3.5-Lightning parser route,
    * never OpenRouter or a non-chat-completions transport,
    * never when a visible answer already exists or the stop was not clean.
    """
    if has_visible_answer:
        return False
    reason = str(finish_reason).strip().lower() if finish_reason is not None else ""
    reason = {"max_tokens": "length", "function_call": "tool_calls"}.get(reason, reason)
    if reason not in _CLEAN_STOP_REASONS:
        return False
    provider = str(_route_field(route, "provider", "") or "").strip().lower()
    base_url = str(_route_field(route, "base_url", "") or "")
    api_mode = str(_route_field(route, "api_mode", "") or "").strip().lower()
    if provider == "openrouter" or "openrouter.ai" in base_url.lower():
        return False
    if api_mode and api_mode not in {"openai", "chat_completions"}:
        return False
    configured = _route_field(route, "answer_in_reasoning", None)
    if isinstance(configured, bool):
        return configured
    caps = _route_field(route, "capabilities", None)
    if isinstance(caps, dict) and isinstance(caps.get(_ANSWER_IN_REASONING_CAPABILITY), bool):
        return bool(caps[_ANSWER_IN_REASONING_CAPABILITY])
    model = str(_route_field(route, "model", "") or "").lower()
    if _NEMOTRON_PARSER_MODEL_MARKER in model:
        from atlas.models.providers.profile import is_local_base_url

        return is_local_base_url(base_url)
    return False


__all__ = [
    "_KIMI_K3_SLUG_RE",
    "ACTUAL_RELAY_EFFORTS",
    "ASTRA_MODEL_IDS",
    "CODEX_ASTRA_EFFORTS",
    "CODEX_GPT56_EFFORTS",
    "CODEX_LEGACY_EFFORTS",
    "DAYBREAK_MODEL_IDS",
    "DEEPSEEK_V4_EFFORTS",
    "DEEPSEEK_V4_OVERRIDES",
    "EFFORT_LADDER",
    "GEMINI4_THINKING_LEVELS",
    "GEMINI4_XHIGH_MODELS",
    "GLM52_EFFORTS",
    "GLM52_OVERRIDES",
    "GLM53_EFFORTS",
    "GLM53_OVERRIDES",
    "GPT6_TIER_PREFIXES",
    "GPT62_MODEL_IDS",
    "KIMI_K2_EFFORTS",
    "KIMI_K3_EFFORTS",
    "KIMI_K3_OVERRIDES",
    "META_AI_EFFORTS",
    "NEBIUS_EFFORTS",
    "NO_DISABLE_TIER_PREFIXES",
    "OLLAMA_CLOUD_EFFORTS",
    "OLLAMA_CLOUD_OVERRIDES",
    "OPENAI_COMPAT_WIRE_EFFORTS",
    "OX_ALPHA_EFFORTS",
    "OX_ALPHA_OVERRIDES",
    "SOLAR_EFFORTS",
    "TOKENHUB_EFFORTS",
    "bare_gemini_model_id",
    "chat_endpoint_efforts",
    "clamp_effort",
    "clamp_reasoning_config",
    "codex_supported_efforts",
    "dashscope_preserve_thinking_extras",
    "deepseek_thinking_extras",
    "effort_display_label",
    "gemini_thinking_config",
    "gemini_top_thinking_level",
    "generic_nested_reasoning",
    "is_astra_model",
    "kimi_supported_efforts",
    "moonshot_thinking_extras",
    "ox_alpha_reasoning_extras",
    "requested_effort",
    "route_supported_efforts",
    "should_promote_reasoning_answer",
    "snake_case_gemini_thinking_config",
    "solstice_thinking_config",
    "thinking_toggle_extras",
    "tokenhub_effort",
]
