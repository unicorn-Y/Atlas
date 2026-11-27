"""Atlas-native provider profile contract.

A profile declares *behaviour* differences between inference providers in one
place: auth shape, wire mode, model-listing pagination, reasoning replay
carriers and per-model effort vocabulary. Profiles are declarative data; they do
not own clients, credentials or streaming. The router (integration commit) reads
a profile instead of growing another provider boolean ladder.

Importing this module is cheap and performs zero network I/O: every hook is a
pure function over already-known model ids/efforts. Provider-specific request
shaping goes through :meth:`ProviderProfile.build_extra_body`, which dispatches
to the vocabulary helpers in :mod:`atlas.models.reasoning_effort` (also HTTP
free).
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

#: Auth shapes a profile may declare. ``vertex`` = ADC/service-account minted
#: token (a credential *file path* must never be treated as an API key);
#: ``aws`` = AWS SDK credential chain; ``azure_entra`` = Entra identity;
#: ``oauth`` = browser/device flow; ``none`` = anonymous local server.
AUTH_TYPES: frozenset[str] = frozenset({"api_key", "vertex", "aws", "azure_entra", "oauth", "none"})

#: Model-list pagination styles. ``cursor`` follows ``has_more``/``last_id``
#: (Anthropic ``/v1/models``); ``offset`` follows a numeric page/offset knob.
PAGINATION_STYLES: frozenset[str] = frozenset({"cursor", "offset"})

API_KEY_AUTH_TYPES = frozenset({"api_key", "oauth"})

#: Wire modes Atlas transports understand (kept stringly for compatibility
#: with ``atlas.models.catalog``'s ``api_mode`` column).
API_MODES: frozenset[str] = frozenset(
    {"openai", "chat_completions", "anthropic_messages", "codex_responses", "bedrock_converse"}
)

_CREDENTIAL_FILE_SUFFIXES = (".json", ".pem", ".p12", ".pfx", ".key", ".crt", ".cer")

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"})

# LM Studio publishes per-model ``allowed_options``: ``["off","on"]`` for toggle
# models, ``["off","minimal","low"]`` for graduated ones.
_LM_EFFORT_ALIASES = {"off": "none", "on": "medium"}
#: Hermes' ladder grew past LM Studio's vocabulary (``max``/``ultra``).
_LM_EFFORT_CEILING = {"max": "xhigh", "ultra": "xhigh"}


def host_from_base_url(value: str | None) -> str:
    """Lowercased hostname of a base URL or bare host (``""`` when unparsable).

    ``api.deepseek.com/v1`` (no scheme) and a ``host:port`` string both work;
    malformed ports degrade to "no host" instead of raising.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    try:
        host = parsed.hostname or ""
    except ValueError:  # malformed port ("host:99999")
        return ""
    return host.lower().rstrip(".")


def _host_port(value: str | None) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return urlsplit(raw if "://" in raw else f"//{raw}").port
    except ValueError:
        return None


def is_local_base_url(base_url: str | None) -> bool:
    """True when the endpoint is loopback/private/link-local or a dotless host.

    A local server is llama.cpp / SGLang / vLLM / Ollama-class software whose
    reasoning carriers differ from remote strict gateways. A *remote* custom
    endpoint must not be classified local: its serde may reject both alias keys.
    """
    host = host_from_base_url(base_url)
    if not host:
        return False
    if host in _LOCAL_HOSTS:
        return True
    if host.endswith(".local") or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host  # bare machine name (LAN) — only for non-IP hosts
    return address.is_loopback or address.is_private or address.is_link_local


def is_ollama_endpoint(base_url: str | None) -> bool:
    """True only for explicit Ollama signatures: port 11434 or an ``ollama`` host label.

    Arbitrary localhost is *not* Ollama: it may be llama.cpp, vLLM or LM Studio,
    each of which reads a different reasoning carrier (and strict hosts 422 on
    Ollama's native ``think`` flag). ``ollama.com`` (cloud) counts by hostname.
    """
    if _host_port(base_url) == 11434:
        return True
    host = host_from_base_url(base_url)
    if not host:
        return False
    return host == "ollama.com" or host.endswith(".ollama.com") or "ollama" in host.split(".")


def looks_like_credential_file_path(value: str | None) -> bool:
    """True when a supposed API key looks like a credential *file path*.

    Vertex/Azure identities are minted from ADC/service-account JSON or a
    managed identity — a path pasted into the key field can never authenticate
    and must be warned about instead of sent as a bearer token.
    """
    raw = str(value or "").strip()
    if not raw or len(raw) > 512:
        return False
    lowered = raw.lower()
    if lowered.endswith(_CREDENTIAL_FILE_SUFFIXES):
        return True
    if raw.startswith(("~/", "~\\", "./", ".\\", "/", "\\")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", raw):  # Windows drive path
        return True
    return ("/" in raw or "\\" in raw) and " " not in raw and len(raw) >= 6


def crop_lmstudio_effort(allowed_options: Any, effort: Any) -> str | None:
    """LM Studio's ``reasoning_effort`` for *effort*, or ``None`` = omit the field.

    ``allowed_options`` is the per-model capability list from
    ``/api/v1/models`` (``["off","on"]`` toggle models, ``["off","minimal","low"]``
    graduated ones). Unknown/empty options (probe failed) skip clamping. A level
    the model cannot honour returns ``None`` — LM Studio then applies the model's
    own declared default. It is never substituted with ``medium``: a silent
    substitution yields less thinking than the user asked for.
    """
    if not isinstance(allowed_options, (list, tuple, set, frozenset)) or not allowed_options:
        requested = str(effort or "").strip().lower()
        return requested or None
    normalized_allowed = {
        _LM_EFFORT_ALIASES.get(str(option).strip().lower(), str(option).strip().lower())
        for option in allowed_options
    }
    requested = str(effort or "").strip().lower()
    if not requested:
        return None
    requested = _LM_EFFORT_ALIASES.get(requested, requested)
    requested = _LM_EFFORT_CEILING.get(requested, requested)
    return requested if requested in normalized_allowed else None


def _as_tuple(value: Any) -> tuple:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


@dataclass(eq=False)
class ProviderProfile:
    """Declarative behaviour of one provider family.

    ``id`` is the Atlas-native family id (matches the provider library's
    directory names so audits stay traceable). Aliases cover user/config
    spellings and catalog ids.
    """

    id: str
    aliases: tuple[str, ...] = ()
    display_name: str = ""
    auth_type: str = "api_key"
    default_base_url: str = ""
    api_mode: str = "openai"
    models_endpoint: str | None = "/models"
    models_pagination: str | None = None
    models_page_size: int | None = None
    default_aux_model: str | None = None
    #: True when a tool-call turn without a reasoning field is an HTTP 400 on
    #: this route (Kimi/DeepSeek/MiMo/missingno), so a missing value pads " ".
    reasoning_echo: bool = False
    #: Reasoning keys the route actually reads, in preference order.
    reasoning_carriers: tuple[str, ...] = ("reasoning_content",)
    reasoning_content_key: str = "reasoning_content"
    #: Routes that must receive ZERO reasoning carrier key (strict serde).
    strict_hosts: tuple[str, ...] = ()
    supports_reasoning_toggle: bool = True
    supports_model_listing: bool = True
    supports_vision: bool = False
    #: Static model ids for providers whose catalog cannot be read by a user
    #: token (quota endpoints, account-scoped gateways).
    catalog_fallback: tuple[str, ...] = ()
    #: Declared effort vocabulary (``None`` = unknown, forward verbatim).
    effort_vocabulary: tuple[str, ...] | None = None
    effort_overrides: dict[str, str] = field(default_factory=dict)
    #: Per-model vocabulary hook; wins over ``effort_vocabulary`` when it
    #: returns a non-None tuple.
    effort_resolver: Callable[[str | None], tuple[str, ...] | None] | None = field(
        default=None, repr=False, compare=False
    )
    #: Which request-shaping family :meth:`build_extra_body` dispatches to.
    extra_body_kind: str = "generic"
    is_local: bool = False
    #: Gemini-4 class models cannot disable thinking; a disable request must
    #: degrade to the lightest level instead of a 400.
    requires_reasoning: bool = False
    default_headers: dict[str, str] = field(default_factory=dict)
    #: Optional canonical-to-wire parameter mapping. Each entry maps a source
    #: name to a target key, or ``{"target": ..., "values": {...}}``.
    parameter_mappings: dict[str, Any] = field(default_factory=dict)
    notes: str = ""

    def __post_init__(self) -> None:
        self.id = str(self.id or "").strip().lower()
        if not self.id:
            raise ValueError("ProviderProfile.id is required")
        self.aliases = tuple(str(a).strip().lower() for a in _as_tuple(self.aliases) if str(a).strip())
        self.reasoning_carriers = tuple(str(c).strip() for c in _as_tuple(self.reasoning_carriers))
        self.strict_hosts = tuple(str(h).strip().lower() for h in _as_tuple(self.strict_hosts))
        self.catalog_fallback = tuple(str(m).strip() for m in _as_tuple(self.catalog_fallback) if str(m).strip())
        if self.auth_type not in AUTH_TYPES:
            raise ValueError(f"unsupported auth_type {self.auth_type!r} for provider {self.id!r}")
        if self.models_pagination is not None and self.models_pagination not in PAGINATION_STYLES:
            raise ValueError(
                f"unsupported models_pagination {self.models_pagination!r} for provider {self.id!r}"
            )

    # -- identity ---------------------------------------------------------
    @property
    def names(self) -> tuple[str, ...]:
        """Every accepted spelling (id + aliases)."""
        return (self.id, *self.aliases)

    def matches(self, name: str | None) -> bool:
        """True when *name* is this profile's id or one of its aliases (case-insensitive)."""
        candidate = str(name or "").strip().lower()
        return bool(candidate) and candidate in self.names

    def resolve_alias(self, name: str | None) -> str | None:
        """Canonical id for an accepted spelling, else ``None`` (registry-free helper)."""
        return self.id if self.matches(name) else None

    # -- endpoints --------------------------------------------------------
    def models_url(self, base_url: str | None = None) -> str | None:
        """Absolute model-list URL for *base_url* (or the profile default).

        ``None`` when the provider cannot list models over HTTP (Bedrock SDK,
        LM Studio's separate API, account-scoped gateways).
        """
        if not self.supports_model_listing or not self.models_endpoint:
            return None
        endpoint = str(self.models_endpoint)
        if endpoint.startswith(("http://", "https://")):
            return endpoint
        base = str(base_url or self.default_base_url or "").strip().rstrip("/")
        if not base:
            return None
        return f"{base}{endpoint if endpoint.startswith('/') else '/' + endpoint}"

    # -- reasoning vocabulary --------------------------------------------
    def supported_efforts(self, model_id: str | None = None) -> tuple[str, ...] | None:
        """Effort levels *model_id* accepts on this wire, or ``None`` when unknown."""
        if self.effort_resolver is not None:
            resolved = self.effort_resolver(model_id)
            if resolved is not None:
                return tuple(resolved)
        return self.effort_vocabulary

    def clamp_effort(self, model_id: str | None, effort: Any) -> Any:
        """Clamp *effort* onto this route's declared vocabulary (see ``clamp_effort``)."""
        from atlas.models.reasoning_effort import clamp_effort as _clamp

        return _clamp(effort, self.supported_efforts(model_id), self.effort_overrides or None)

    def apply_parameter_mappings(
        self, parameters: dict[str, Any], *, source_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply declared canonical-to-wire mappings to a request parameter copy.

        A mapping may be a target-key string or a table with ``target`` and an
        optional ``values`` translation map. Absent source values are ignored.
        """
        result = dict(parameters)
        sources = {**parameters, **(source_values or {})}
        for source, spec in self.parameter_mappings.items():
            target = spec if isinstance(spec, str) else (
                spec.get("target") if isinstance(spec, dict) else None
            )
            if not isinstance(target, str) or not target.strip() or source not in sources:
                continue
            value = sources[source]
            if isinstance(spec, dict):
                translations = spec.get("values")
                if isinstance(translations, dict):
                    value = translations.get(str(value), value)
            if value is None:
                continue
            result[target] = value
            if target != source:
                result.pop(source, None)
        return result

    # -- request shaping (pure; no HTTP) ----------------------------------
    def build_extra_body(
        self,
        model_id: str | None = None,
        effort: Any = None,
        reasoning: Any = None,
        *,
        allowed_options: Any = None,
        base_url: str | None = None,
        supports_reasoning: bool = True,
    ) -> dict[str, Any]:
        """Request-body additions (extra_body/top-level JSON keys) for this route.

        ``effort`` may be given explicitly or inside ``reasoning`` (the dict
        with ``enabled``/``effort``); ``"none"``/``"off"``/``enabled is False``
        mean thinking off. Returns an empty dict when the provider takes no
        control, when the model is non-reasoning, or when nothing was asked.
        Pure and deterministic — callers merge the result into the JSON body.
        """
        from atlas.models import reasoning_effort as vocab

        cfg = reasoning if isinstance(reasoning, dict) else None
        raw_effort = effort
        if raw_effort is None and cfg is not None:
            raw_effort = cfg.get("effort")
        requested = str(raw_effort or "").strip().lower()
        disabled = (cfg is not None and cfg.get("enabled") is False) or requested in {"none", "off", "false", "disabled"}
        if disabled:
            requested = "none"
        kind = self.extra_body_kind
        model = str(model_id or "")

        if kind in {"none", "anthropic", "codex", "bedrock"}:
            return {}

        if kind == "generic":
            return vocab.generic_nested_reasoning(cfg)

        if kind == "openai":
            if disabled or not requested:
                return {}
            clamped = self.clamp_effort(model, requested)
            return {"reasoning_effort": clamped} if clamped else {}

        if kind == "custom":
            extra: dict[str, Any] = {}
            if disabled:
                extra["reasoning_effort"] = "none"
                if is_ollama_endpoint(base_url or self.default_base_url):
                    extra["think"] = False
                return extra
            if not requested:
                return {}
            clamped = vocab.clamp_effort(requested, vocab.OPENAI_COMPAT_WIRE_EFFORTS)
            if clamped in vocab.OPENAI_COMPAT_WIRE_EFFORTS:
                extra["reasoning_effort"] = clamped
            return extra

        if kind == "dashscope":
            extra = dict(vocab.dashscope_preserve_thinking_extras(model))
            if disabled:
                extra["enable_thinking"] = False
            elif requested:
                clamped = vocab.clamp_effort(requested, vocab.OPENAI_COMPAT_WIRE_EFFORTS)
                if clamped in vocab.OPENAI_COMPAT_WIRE_EFFORTS:
                    extra["reasoning_effort"] = clamped
                extra["enable_thinking"] = True
            return extra

        if kind == "deepseek":
            efforts = self.supported_efforts(model) or vocab.DEEPSEEK_V4_EFFORTS
            if not _deepseek_thinking_model(model):
                return {}
            toggle, values = vocab.thinking_toggle_extras(
                cfg if cfg is not None else ({"effort": requested} if requested and not disabled else None),
                efforts,
                self.effort_overrides or None,
                always_emit_toggle=True,
            )
            if disabled:
                return {"thinking": {"type": "disabled"}}
            return {**toggle, **values}

        if kind == "moonshot":
            efforts = self.supported_efforts(model) or vocab.kimi_supported_efforts(model)
            toggle, values = vocab.thinking_toggle_extras(
                cfg if cfg is not None else ({"effort": requested} if requested and not disabled else None),
                efforts,
                self.effort_overrides or None,
            )
            if isinstance(toggle.get("thinking"), dict) and toggle["thinking"].get("type") == "enabled" \
                    and "k2" in model.lower():
                # K2.x keeps replayed prior-turn reasoning only when asked to.
                toggle["thinking"] = {**toggle["thinking"], "keep": "all"}
            return {**toggle, **values}

        if kind == "glm":
            extra: dict[str, Any] = {}
            top: dict[str, Any] = {}
            if not _glm_model(model):
                return {}
            if cfg is not None or disabled:
                enabled = not disabled and cfg is not None and cfg.get("enabled") is not False
                if disabled and _glm53_model(model):
                    enabled = True  # GLM-5.3 rejects disabled thinking; low is the floor
                    top["reasoning_effort"] = "low"
                extra["thinking"] = (
                    {"type": "enabled", "clear_thinking": False} if enabled else {"type": "disabled"}
                )
            if self.supported_efforts(model) is not None:
                levels = self.supported_efforts(model) or ()
                if not disabled and requested:
                    clamped = self.clamp_effort(model, requested)
                    if clamped in levels:
                        top["reasoning_effort"] = clamped
            return {**extra, **top}

        if kind in {"gemini", "vertex"}:
            thinking = vocab.gemini_thinking_config(model, cfg)
            if not thinking:
                return {}
            if kind == "vertex":
                return {"google": {"thinking_config": vocab.snake_case_gemini_thinking_config(thinking)}}
            return {"google": {"thinking_config": vocab.snake_case_gemini_thinking_config(thinking)}}

        if kind == "solstice":
            thinking = vocab.solstice_thinking_config(model, cfg, self.effort_resolver)
            return {"thinking_config": thinking} if thinking else {}

        if kind in {"openrouter", "nous", "nested_reasoning"}:
            if not supports_reasoning:
                return {}
            if cfg is None and not requested:
                return {}
            if disabled:
                return {"reasoning": {"enabled": False}}
            return {"reasoning": {**({"enabled": True} if cfg is None else cfg),
                                  **({"effort": requested} if requested and cfg is None else {})}}

        if kind == "fireworks":
            if disabled:
                return {"reasoning_effort": "none"}
            return {"reasoning_effort": requested} if requested else {}

        if kind == "deepinfra":
            if disabled:
                return {"reasoning_effort": "none"}
            if not requested:
                return {}
            clamped = vocab.clamp_effort(requested, vocab.OPENAI_COMPAT_WIRE_EFFORTS)
            return {"reasoning_effort": clamped} if clamped in vocab.OPENAI_COMPAT_WIRE_EFFORTS else {}

        if kind in {"upstage", "nebius", "top_level", "xai", "stepfun"}:
            if kind == "upstage" and not _solar_reasoning_model(model):
                return {}
            if kind == "nebius" and not supports_reasoning and not _nebius_reasoning_model(model):
                return {}
            if disabled:
                return {}
            if not requested:
                return {}
            clamped = self.clamp_effort(model, requested)
            levels = self.supported_efforts(model)
            if levels is not None and clamped not in levels:
                return {}
            return {"reasoning_effort": clamped} if clamped else {}

        if kind == "tokenhub":
            if disabled or not requested:
                return {}
            return {"reasoning_effort": vocab.tokenhub_effort(requested)}

        if kind == "meta":
            if disabled:
                return {"reasoning_effort": "minimal"}
            levels = self.supported_efforts(model) or vocab.META_AI_EFFORTS
            clamped = self.clamp_effort(model, requested) if requested else None
            if clamped not in levels:
                clamped = "medium"
            return {"reasoning_effort": clamped}

        if kind == "ollama_cloud":
            if not supports_reasoning:
                return {}
            if disabled:
                return {"reasoning_effort": "none"}
            if not requested:
                return {}
            clamped = vocab.clamp_effort(requested, vocab.OLLAMA_CLOUD_EFFORTS, vocab.OLLAMA_CLOUD_OVERRIDES)
            return {"reasoning_effort": clamped} if clamped in vocab.OLLAMA_CLOUD_EFFORTS else {}

        if kind == "actual":
            if cfg is None:
                return {}
            if requested == "none" and cfg.get("enabled") is not False:
                # The relay accepts "none" as a real effort level: it switches
                # thinking off AND is echoed as reasoning_effort.
                return {"thinking": {"type": "disabled"}, "reasoning_effort": "none"}
            toggle, values = vocab.thinking_toggle_extras(
                cfg, self.supported_efforts(model) or vocab.ACTUAL_RELAY_EFFORTS
            )
            return {**toggle, **values}

        if kind == "minimax":
            if not _minimax_m3(model):
                return {}
            extra: dict[str, Any] = {"reasoning_split": True}
            if disabled:
                extra["thinking"] = {"type": "disabled"}
            elif cfg is not None:
                extra["thinking"] = {"type": "adaptive"}
            return extra

        if kind == "lmstudio":
            if not supports_reasoning:
                return {}
            if cfg is None and not requested:
                return {}
            level = crop_lmstudio_effort(allowed_options, "none" if disabled else (requested or "medium"))
            return {"reasoning_effort": level} if level is not None else {}

        if kind == "ox_alpha":
            if str(model).strip().rsplit("/", 1)[-1].lower() != "x-preview-f-free":
                return {}
            toggle, values = vocab.ox_alpha_reasoning_extras(cfg, model)
            return {**toggle, **values}

        if kind == "qwen":
            if disabled:
                return {"enable_thinking": False}
            return {}

        if kind == "top_level_effort":
            if disabled or not requested:
                return {}
            clamped = self.clamp_effort(model, requested)
            return {"reasoning_effort": clamped} if clamped else {}

        return vocab.generic_nested_reasoning(cfg)

    # -- credentials ------------------------------------------------------
    def credential_warning(self, api_key: str | None) -> str | None:
        """Warn when *api_key* cannot be a key for this auth shape; return the message.

        Vertex/Azure-Entra profiles mint tokens from ADC/identity; a credential
        *file path* pasted in the key field is never sent as a bearer token.
        """
        if self.auth_type == "vertex" and looks_like_credential_file_path(api_key):
            message = (
                f"provider {self.id!r} authenticates through ADC/service-account credentials; "
                "a credential file path was supplied where an access token is expected — "
                "configure the account file in the provider credential store instead"
            )
            logger.warning(message)
            return message
        if self.auth_type == "azure_entra" and looks_like_credential_file_path(api_key):
            message = (
                f"provider {self.id!r} uses Microsoft Entra identity; a credential file path "
                "cannot be used as an API key"
            )
            logger.warning(message)
            return message
        return None

    def validate_api_key(self, api_key: str | None) -> str | None:
        """Alias of :meth:`credential_warning` (integration-friendly name)."""
        return self.credential_warning(api_key)


# -- small model-shape predicates used by the dispatcher (pure) ------------

def _deepseek_thinking_model(model: str) -> bool:
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    return (name.startswith("deepseek-v") and not name.startswith("deepseek-v3")) or name == "deepseek-flash"


_GLM_VERSION_RE = re.compile(r"^glm-(\d+)(?:\.(\d+))?")
_GLM_53_TOKENS = ("glm-5.3", "glm-5-3", "glm-5p3")


def _glm_model(model: str) -> bool:
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    match = _GLM_VERSION_RE.match(name)
    if match and (int(match.group(1)), int(match.group(2) or 0)) >= (4, 5):
        return True
    return any(token in name for token in _GLM_53_TOKENS) or any(
        token in name for token in ("glm-5.2", "glm-5-2", "glm-5p2")
    )


def _glm53_model(model: str) -> bool:
    name = str(model or "").strip().lower()
    return any(token in name for token in _GLM_53_TOKENS)


_SOLAR_NON_REASONING_RE = re.compile(r"solar-mini(?:[-:.@]|$)|syn-pro")


def _solar_reasoning_model(model: str) -> bool:
    return not _SOLAR_NON_REASONING_RE.search(str(model or "").strip().lower())


_NEBIUS_REASONING_MARKERS = (
    "deepseek-r1", "deepseek-v4", "deepseek-reasoner", "gpt-oss", "glm-5", "kimi-k2", "minimax-m2", "qwen3",
)


def _nebius_reasoning_model(model: str) -> bool:
    name = str(model or "").strip().rsplit("/", 1)[-1].lower()
    return any(marker in name for marker in _NEBIUS_REASONING_MARKERS)


def _minimax_m3(model: str) -> bool:
    return str(model or "").strip().lower() in {"minimax-m3", "minimax/minimax-m3"}


__all__ = [
    "AUTH_TYPES",
    "API_MODES",
    "API_KEY_AUTH_TYPES",
    "PAGINATION_STYLES",
    "ProviderProfile",
    "crop_lmstudio_effort",
    "host_from_base_url",
    "is_local_base_url",
    "is_ollama_endpoint",
    "looks_like_credential_file_path",
]
