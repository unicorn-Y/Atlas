"""Declarative provider profiles for the 39 provider families of the reference
provider library, plus the ``openai`` generic fallback.

Behaviour, not branding, is what differs between providers: auth shape, wire
mode, model-list pagination, reasoning replay carriers, per-model effort
vocabulary and the request keys that switch thinking on/off. Each entry below
encodes those differences so the router can look them up instead of growing
another provider branch. Data only — importing this module performs no I/O and
constructs plain dataclasses.
"""

from __future__ import annotations

from atlas.models import reasoning_effort as vocab
from atlas.models.providers.pagination import ANTHROPIC_DEFAULT_PAGE_SIZE
from atlas.models.providers.profile import ProviderProfile
from atlas.models.providers.registry import register_profile

_OPENAI_COMPAT = vocab.OPENAI_COMPAT_WIRE_EFFORTS
_LMSTUDIO_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
_GEMINI4_XHIGH_EFFORTS = ("low", "medium", "high", "xhigh")
#: Solstice serves its listed models with per-model thinkingLevel sets; any
#: other value is an HTTP 400. Weakest first, plus the model default.
_SOLSTICE_THINKING_LEVELS: dict[str, tuple[tuple[str, ...], str]] = {
    "gemini-4-hydrogen": (_GEMINI4_XHIGH_EFFORTS, "high"),
    "gemini-4-neon": (_GEMINI4_XHIGH_EFFORTS, "high"),
    "gemini-4-carbon": (vocab.GEMINI4_THINKING_LEVELS, "medium"),
    "gemini-3.5-flash-lite": (("minimal", "low", "medium", "high"), "low"),
    "gemini-flash-lite-latest": (("minimal", "low", "medium", "high"), "low"),
}

_GLM_53_TOKENS = ("glm-5.3", "glm-5-3", "glm-5p3")
_GLM_52_TOKENS = ("glm-5.2", "glm-5-2", "glm-5p2") + _GLM_53_TOKENS

# Strict hosts reject unknown message keys outright, so a custom/bedrock route
# pointed at them must send zero carrier. Kept identical to the carrier router's
# table so both layers agree (single source is the router; this is the
# declarative mirror used by profile consumers that never call the router).
_STRICT_CARRIER_HOSTS = (
    "mistral.ai", "groq.com", "cerebras.ai", "sambanova.ai", "hunyuan.cloud.tencent.com",
)


def _xai_efforts(model: str | None) -> tuple[str, ...] | None:
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    if any(token in name for token in ("grok-4.6", "grok-4-6", "grok46", "grok-4.7", "grok-5")):
        return vocab.XAI_GROK46_EFFORTS
    return vocab.XAI_LEGACY_EFFORTS


def _glm_efforts(model: str | None) -> tuple[str, ...] | None:
    name = str(model or "").strip().lower()
    if any(token in name for token in _GLM_53_TOKENS):
        return vocab.GLM53_EFFORTS
    if any(token in name for token in _GLM_52_TOKENS):
        return vocab.GLM52_EFFORTS
    return None  # GLM 4.x/5.0 thinking accepts no graded effort knob


def _gemini_efforts(model: str | None) -> tuple[str, ...] | None:
    bare = vocab.bare_gemini_model_id(model).lower()
    if bare.startswith(vocab.GEMINI4_XHIGH_MODELS):
        return _GEMINI4_XHIGH_EFFORTS
    if bare.startswith("gemini-4"):
        return vocab.GEMINI4_THINKING_LEVELS
    return None


def _solstice_levels(model: str | None) -> tuple[str, ...] | None:
    entry = _SOLSTICE_THINKING_LEVELS.get(vocab.bare_gemini_model_id(model).lower())
    return entry[0] if entry else None


_PROFILES: tuple[ProviderProfile, ...] = (
    # -- direct model vendors ---------------------------------------------
    ProviderProfile(
        id="actual",
        aliases=("actual-computer", "actualcomputer", "aci"),
        display_name="Actual Computer",
        default_base_url="https://api.actual.inc/v1",
        extra_body_kind="actual",
        effort_vocabulary=vocab.ACTUAL_RELAY_EFFORTS,
        reasoning_carriers=("reasoning_content",),
        notes="SGLang/vLLM relay; accepts 'none' as a real effort level.",
    ),
    ProviderProfile(
        id="ai-gateway",
        aliases=("vercel", "vercel-ai-gateway", "ai_gateway", "aigateway"),
        display_name="Vercel AI Gateway",
        default_base_url="https://ai-gateway.vercel.sh/v1",
        default_aux_model="google/gemini-3-flash",
        extra_body_kind="nested_reasoning",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning", "reasoning_details"),
    ),
    ProviderProfile(
        id="alibaba",
        aliases=("dashscope", "alibaba-cloud", "qwen-dashscope", "aliyun"),
        display_name="Alibaba Cloud DashScope",
        default_base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        extra_body_kind="dashscope",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        notes="preserve_thinking keeps replayed prior-turn reasoning on Qwen3.6+/Kimi K2.6/2.7.",
    ),
    ProviderProfile(
        id="alibaba-coding-plan",
        aliases=("alibaba_coding", "alibaba-coding", "dashscope-coding"),
        display_name="Alibaba Cloud Coding Plan",
        default_base_url="https://coding-intl.dashscope.aliyuncs.com/v1",
        extra_body_kind="dashscope",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="anthropic",
        aliases=("claude", "claude-oauth", "claude-code"),
        display_name="Anthropic",
        api_mode="anthropic_messages",
        default_base_url="https://api.anthropic.com",
        models_endpoint="/v1/models",
        models_pagination="cursor",
        models_page_size=ANTHROPIC_DEFAULT_PAGE_SIZE,
        default_aux_model="claude-haiku-4-5-20251001",
        reasoning_echo=False,
        reasoning_carriers=(),
        supports_reasoning_toggle=True,
        supports_vision=True,
        extra_body_kind="none",
        notes="/v1/models is cursor-paginated (default page 20); follow has_more/last_id.",
    ),
    ProviderProfile(
        id="arcee",
        aliases=("arcee-ai", "arceeai"),
        display_name="Arcee AI",
        default_base_url="https://api.arcee.ai/api/v1",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="azure-foundry",
        aliases=("azure", "azure-ai-foundry", "azure-ai"),
        display_name="Azure Foundry",
        auth_type="azure_entra",
        default_base_url="",  # per-resource; user supplies at setup
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        notes="Entra identity or foundry key; base URL is per-resource.",
    ),
    ProviderProfile(
        id="bedrock",
        aliases=("aws", "aws-bedrock", "amazon-bedrock", "amazon"),
        display_name="AWS Bedrock",
        auth_type="aws",
        api_mode="bedrock_converse",
        default_base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
        models_endpoint=None,
        supports_model_listing=False,
        default_aux_model="anthropic.claude-haiku-4-5-20251001-v1:0",
        reasoning_carriers=(),
        extra_body_kind="bedrock",
        notes="No REST /models; AWS SDK credential chain and Converse API.",
    ),
    ProviderProfile(
        id="commandcode",
        aliases=("commandcode-chat", "commandcode-anthropic", "commandcode-claude"),
        display_name="CommandCode",
        default_base_url="https://api.commandcode.ai/v1",
        default_aux_model="deepseek/deepseek-v4-flash",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        catalog_fallback=("claude-sonnet-4-6", "claude-opus-4-7", "deepseek/deepseek-v4-flash"),
    ),
    ProviderProfile(
        id="custom",
        aliases=("ollama", "local", "vllm", "llamacpp", "llama.cpp", "llama-cpp"),
        display_name="Custom / local endpoint",
        default_base_url="",
        extra_body_kind="custom",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning"),
        strict_hosts=_STRICT_CARRIER_HOSTS,
        notes="Ollama is detected only by port 11434 or an 'ollama' host label.",
    ),
    ProviderProfile(
        id="deepinfra",
        aliases=("deep-infra", "deepinfra-ai"),
        display_name="DeepInfra",
        default_base_url="https://api.deepinfra.com/v1/openai",
        default_aux_model="deepseek-ai/DeepSeek-V4-Flash",
        extra_body_kind="deepinfra",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="deepseek",
        aliases=("deepseek-chat", "deep-seek"),
        display_name="DeepSeek",
        default_base_url="https://api.deepseek.com/v1",
        default_aux_model="deepseek-flash",
        extra_body_kind="deepseek",
        reasoning_echo=True,
        reasoning_carriers=("reasoning_content",),
        effort_vocabulary=vocab.DEEPSEEK_V4_EFFORTS,
        effort_overrides=dict(vocab.DEEPSEEK_V4_OVERRIDES),
        catalog_fallback=("deepseek-v4-pro", "deepseek-flash"),
        notes="V4 thinks ON by default and requires reasoning_content echo on later turns.",
    ),
    ProviderProfile(
        id="fireworks",
        aliases=("fireworks-ai", "fw"),
        display_name="Fireworks AI",
        default_base_url="https://api.fireworks.ai/inference/v1",
        default_aux_model="accounts/fireworks/models/glm-5p2",
        extra_body_kind="fireworks",
        effort_vocabulary=vocab.GLM52_EFFORTS,
        reasoning_carriers=("reasoning_content",),
        catalog_fallback=(
            "accounts/fireworks/models/kimi-k2p6",
            "accounts/fireworks/models/glm-5p2",
            "accounts/fireworks/models/kimi-k2p7-code",
        ),
        notes="ChatMessage schema is additionalProperties:false, reasoning_content only.",
    ),
    ProviderProfile(
        id="gemini",
        aliases=("google", "google-gemini", "google-ai-studio", "google-gemini-api"),
        display_name="Google Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        default_aux_model="gemini-3.6-flash",
        extra_body_kind="gemini",
        effort_vocabulary=None,
        effort_resolver=_gemini_efforts,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        requires_reasoning=True,
        supports_vision=True,
        notes="Gemini 4 cannot disable thinking; minimal/thinkingBudget 400.",
    ),
    ProviderProfile(
        id="gmi",
        aliases=("gmi-cloud", "gmicloud"),
        display_name="GMI Cloud",
        default_base_url="https://api.gmi-serving.com/v1",
        default_aux_model="google/gemini-3.1-flash-lite-preview",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="huggingface",
        aliases=("hf", "hugging-face", "huggingface-hub"),
        display_name="HuggingFace",
        default_base_url="https://router.huggingface.co/v1",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        catalog_fallback=("Qwen/Qwen3.5-72B-Instruct", "deepseek-ai/DeepSeek-V3.2"),
    ),
    ProviderProfile(
        id="kilocode",
        aliases=("kilo-code", "kilo", "kilo-gateway"),
        display_name="Kilo Code",
        default_base_url="https://api.kilo.ai/api/gateway",
        default_aux_model="google/gemini-3.6-flash",
        extra_body_kind="nested_reasoning",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning", "reasoning_details"),
    ),
    ProviderProfile(
        id="kimi-coding",
        aliases=("kimi", "moonshot", "kimi-for-coding", "kimi-coding-cn", "kimi-cn", "moonshot-cn"),
        display_name="Kimi / Moonshot",
        default_base_url="https://api.moonshot.ai/v1",
        default_aux_model="kimi-k2-turbo-preview",
        extra_body_kind="moonshot",
        reasoning_echo=True,
        reasoning_carriers=("reasoning_content",),
        effort_vocabulary=None,
        effort_resolver=vocab.kimi_supported_efforts,
        effort_overrides=dict(vocab.KIMI_K3_OVERRIDES),
        notes="thinking and reasoning_effort are mutually exclusive (400 on both); K2.x needs thinking.keep=all.",
    ),
    ProviderProfile(
        id="lmstudio",
        aliases=("lm-studio", "lm_studio"),
        display_name="LM Studio",
        default_base_url="http://127.0.0.1:1234/v1",
        models_endpoint=None,
        supports_model_listing=False,
        extra_body_kind="lmstudio",
        effort_vocabulary=_LMSTUDIO_EFFORTS,
        reasoning_carriers=("reasoning_content", "reasoning"),
        is_local=True,
        notes="Top-level reasoning_effort cropped to /api/v1/models allowed_options.",
    ),
    ProviderProfile(
        id="meta-ai",
        aliases=("meta", "muse", "muse-spark", "model-api", "msl"),
        display_name="Meta Model API",
        api_mode="codex_responses",
        default_base_url="https://api.meta.ai/v1",
        default_aux_model="muse-spark-1.2-contributor",
        extra_body_kind="meta",
        effort_vocabulary=vocab.META_AI_EFFORTS,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        catalog_fallback=("muse-spark-1.2",),
        notes="Rejects none; disabled maps to minimal.",
    ),
    ProviderProfile(
        id="minimax",
        aliases=("mini-max", "minimax-cn", "minimax-china", "minimax_cn", "minimax-oauth",
                 "minimax-portal", "minimax-global", "minimax-oauth-io"),
        display_name="MiniMax",
        api_mode="anthropic_messages",
        default_base_url="https://api.minimax.io/anthropic",
        default_aux_model="MiniMax-M3",
        extra_body_kind="minimax",
        effort_vocabulary=None,
        reasoning_carriers=("reasoning_content", "reasoning_details"),
        notes="M3 on the OpenAI-compatible /v1 route needs reasoning_split to expose reasoning.",
    ),
    ProviderProfile(
        id="nebius-token-factory",
        aliases=("nebius", "nebius-tokenfactory", "nebius-tf", "token-factory", "tokenfactory"),
        display_name="Nebius Token Factory",
        default_base_url="https://api.tokenfactory.nebius.com/v1",
        models_endpoint="/models?verbose=true",
        default_aux_model="nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B",
        extra_body_kind="nebius",
        effort_vocabulary=vocab.NEBIUS_EFFORTS,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="nous",
        aliases=("nous-portal", "nousresearch"),
        display_name="Nous Research",
        auth_type="oauth",
        default_base_url="https://inference-api.nousresearch.com/v1",
        extra_body_kind="nous",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning", "reasoning_details"),
        catalog_fallback=("hermes-3-405b", "hermes-3-70b"),
        notes="Portal honors nested reasoning; some models cannot disable thinking.",
    ),
    ProviderProfile(
        id="novita",
        aliases=("novita-ai", "novitaai"),
        display_name="NovitaAI",
        default_base_url="https://api.novita.ai/openai/v1",
        default_aux_model="deepseek/deepseek-v3-0324",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning_details"),
    ),
    ProviderProfile(
        id="nvidia",
        aliases=("nvidia-nim", "nim", "build-nvidia", "nemotron"),
        display_name="NVIDIA NIM",
        default_base_url="https://integrate.api.nvidia.com/v1",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        catalog_fallback=("nvidia/llama-3.1-nemotron-70b-instruct", "nvidia/llama-3.3-70b-instruct"),
        notes="Tool messages must not carry name/tool_name.",
    ),
    ProviderProfile(
        id="ollama-cloud",
        aliases=("ollama_cloud",),
        display_name="Ollama Cloud",
        default_base_url="https://ollama.com/v1",
        default_aux_model="nemotron-3-nano:30b",
        extra_body_kind="ollama_cloud",
        effort_vocabulary=vocab.OLLAMA_CLOUD_EFFORTS,
        effort_overrides=dict(vocab.OLLAMA_CLOUD_OVERRIDES),
        reasoning_carriers=("reasoning_content", "reasoning"),
        notes="Only top-level reasoning_effort switches thinking; minimal 400s.",
    ),
    ProviderProfile(
        id="openai-codex",
        aliases=("codex", "openai_codex"),
        display_name="OpenAI Codex",
        auth_type="oauth",
        api_mode="codex_responses",
        default_base_url="https://chatgpt.com/backend-api/codex",
        models_endpoint=None,
        supports_model_listing=False,
        reasoning_carriers=(),
        supports_reasoning_toggle=False,
        extra_body_kind="none",
        effort_resolver=vocab.codex_supported_efforts,
    ),
    ProviderProfile(
        id="opencode-zen",
        aliases=("opencode", "opencode_zen", "zen", "opencode-go", "opencode_go", "go",
                 "opencode-go-sub"),
        display_name="OpenCode Zen",
        default_base_url="https://opencode.ai/zen/v1",
        default_aux_model="gemini-3-flash",
        extra_body_kind="ox_alpha",
        effort_vocabulary=None,
        effort_resolver=lambda model: vocab.OX_ALPHA_EFFORTS
        if str(model or "").strip().rsplit("/", 1)[-1].lower() == "x-preview-f-free" else None,
        reasoning_carriers=("reasoning_content",),
        notes="Ox Alpha accepts low/high/max only; thinking cannot be disabled.",
    ),
    ProviderProfile(
        id="openrouter",
        aliases=("or",),
        display_name="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        extra_body_kind="openrouter",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content", "reasoning", "reasoning_details"),
        notes="Unified reasoning array + both alias keys; never trusted for answer-in-reasoning promotion.",
    ),
    ProviderProfile(
        id="qwen-oauth",
        aliases=("qwen", "qwen-portal", "qwen-cli"),
        display_name="Qwen Portal",
        auth_type="oauth",
        default_base_url="https://portal.qwen.ai/v1",
        extra_body_kind="qwen",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="router",
        aliases=("ramp-router", "ramp", "router.com"),
        display_name="Ramp Router",
        api_mode="codex_responses",
        default_base_url="https://api.router.com/v1",
        models_endpoint="/models",
        default_aux_model="gpt-5.4-mini",
        extra_body_kind="none",
        effort_vocabulary=None,
        reasoning_carriers=(),
        supports_reasoning_toggle=False,
        notes="Account-scoped catalog; efforts map is cached memory+disk, never fetched on the hot path.",
    ),
    ProviderProfile(
        id="solstice",
        aliases=("solstice-oauth",),
        display_name="Solstice",
        auth_type="oauth",
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        models_endpoint=None,
        supports_model_listing=False,
        default_aux_model="gemini-flash-lite-latest",
        extra_body_kind="solstice",
        effort_vocabulary=None,
        effort_resolver=_solstice_levels,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        requires_reasoning=True,
        supports_vision=True,
        catalog_fallback=(
            "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon",
            "gemini-3.5-flash-lite", "gemini-flash-lite-latest",
        ),
        notes="Per-user quota endpoint has no readable model list; hardcoded catalog + thinkingLevel sets.",
    ),
    ProviderProfile(
        id="stepfun",
        aliases=("step", "stepfun-coding-plan"),
        display_name="StepFun",
        default_base_url="https://api.stepfun.ai/step_plan/v1",
        default_aux_model="step-3.5-flash",
        extra_body_kind="top_level",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
    ),
    ProviderProfile(
        id="tencent-tokenhub",
        aliases=("tokenhub", "tencent-token-hub"),
        display_name="Tencent TokenHub",
        default_base_url="https://tokenhub.tencentmaas.com/v1",
        extra_body_kind="tokenhub",
        effort_vocabulary=vocab.TOKENHUB_EFFORTS,
        reasoning_carriers=("reasoning_content", "reasoning_details"),
        supports_reasoning_toggle=False,
        notes="Top-level reasoning_effort; unset main-loop effort sends high.",
    ),
    ProviderProfile(
        id="upstage",
        aliases=("solar",),
        display_name="Upstage Solar",
        default_base_url="https://api.upstage.ai/v1",
        extra_body_kind="upstage",
        effort_vocabulary=vocab.SOLAR_EFFORTS,
        reasoning_carriers=("reasoning_content", "reasoning"),
        catalog_fallback=("solar-pro3",),
        notes="Server default is minimal (off); an unset config sends medium.",
    ),
    ProviderProfile(
        id="vertex",
        aliases=("google-vertex", "vertex-ai", "gcp-vertex", "vertexai"),
        display_name="Google Vertex AI",
        auth_type="vertex",
        default_base_url="https://aiplatform.googleapis.com",
        models_endpoint=None,
        supports_model_listing=False,
        default_aux_model="google/gemini-3.6-flash",
        extra_body_kind="vertex",
        effort_vocabulary=None,
        effort_resolver=_gemini_efforts,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        notes="ADC/service-account token mints at runtime; a credential file path is never an API key.",
    ),
    ProviderProfile(
        id="xai",
        aliases=("grok", "x-ai", "x.ai"),
        display_name="xAI",
        api_mode="codex_responses",
        default_base_url="https://api.x.ai/v1",
        extra_body_kind="xai",
        effort_vocabulary=None,
        effort_resolver=_xai_efforts,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        notes="Grammar compiler 400s on enum values containing '/'; reactive schema strip required.",
    ),
    ProviderProfile(
        id="xiaomi",
        aliases=("mimo", "xiaomi-mimo"),
        display_name="Xiaomi MiMo",
        default_base_url="https://api.xiaomimimo.com/v1",
        extra_body_kind="top_level",
        reasoning_echo=True,
        reasoning_carriers=("reasoning_content",),
        effort_vocabulary=_OPENAI_COMPAT,
        supports_vision=True,
        notes="Must echo reasoning_content; rejects list-type tool content (text is not set).",
    ),
    ProviderProfile(
        id="zai",
        aliases=("glm", "z-ai", "z.ai", "zhipu"),
        display_name="Z.AI (GLM)",
        default_base_url="https://api.z.ai/api/paas/v4",
        default_aux_model="glm-4.5-flash",
        extra_body_kind="glm",
        effort_vocabulary=None,
        effort_resolver=_glm_efforts,
        effort_overrides={**vocab.GLM52_OVERRIDES, **vocab.GLM53_OVERRIDES},
        reasoning_carriers=("reasoning_content",),
        catalog_fallback=("glm-5.2", "glm-5", "glm-4-9b"),
        notes="GLM-5.x needs clear_thinking:false to keep replayed reasoning; 5.3 rejects disabled.",
    ),
    # -- generic fallback (not a provider-library family) ------------------
    ProviderProfile(
        id="openai",
        aliases=("openai-api", "open-ai"),
        display_name="OpenAI",
        default_base_url="https://api.openai.com/v1",
        extra_body_kind="openai",
        effort_vocabulary=_OPENAI_COMPAT,
        reasoning_carriers=("reasoning_content",),
        supports_reasoning_toggle=False,
        notes="Generic OpenAI-compatible fallback (chat completions reasoning_effort).",
    ),
)

for _profile in _PROFILES:
    register_profile(_profile)

#: Public, ordered view used by tests/audits (does not include aliases).
PROFILES: tuple[ProviderProfile, ...] = _PROFILES

#: The 39 provider-library family ids this module covers.
FAMILY_IDS: tuple[str, ...] = tuple(
    profile.id for profile in _PROFILES if profile.id != "openai"
)

__all__ = ["FAMILY_IDS", "PROFILES"]