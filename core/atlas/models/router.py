"""Shared Atlas model routing over Atlas-owned HTTPX transports.

Single entry for every Atlas LLM call: ``resolve()`` turns a model id plus a
purpose into a :class:`RouteSpec` (provider, api_mode, model, base_url, key,
credential pool). Auxiliary requests and main conversation streams use the
same HTTPX request construction and API mode validation.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import ipaddress
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Callable
from urllib.parse import quote, urlsplit

import httpx

from atlas.models import catalog
from atlas.models.image_tokens import (
    deepseek_message_image_tokens,
    is_deepseek_route,
    iter_image_parts,
    strip_image_payloads,
)
from atlas.models.network_transport import (
    ModelNetworkSettings,
    assert_transport_supported,
    build_model_httpx_client,
    load_model_network_settings,
)
from atlas.models.provider_tool_rounds import (
    PROVIDER_TOOL_CALL_BLOCK_TYPES,
    PROVIDER_TOOL_RESULT_BLOCK_TYPES,
    ProviderStreamDeduper,
    canonical_provider_tool_name,
    provider_tool_event_from_item,
    suppress_provider_rendered_text,
)
from atlas.models.retry_ledger import backoff_delay
from atlas.models.stream_resilience import (
    StreamResiliencePolicy,
    get_stream_resilience_manager,
    resilient_stream,
)

_MEMORY_AUXILIARY_TIMEOUT_SECONDS = 120.0
_MEMORY_AUXILIARY_PURPOSES = frozenset({"memory_library"})
_MEMORY_LOW_REASONING_MODELS = frozenset({"gemini-3.8-flash"})
_CONTEXT_1M_BETA = "context-1m-2025-08-07"
_OLLAMA_LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"
_PROVIDER_SEMAPHORES: dict[str, threading.BoundedSemaphore] = {}
_PROVIDER_SEMAPHORES_LOCK = threading.Lock()
_REJECTED_CARRIERS: Any | None = None
_SIGNATURE_REJECTIONS: Any | None = None
_CODEX_REASONING: Any | None = None
_AUX_EXECUTOR: Any | None = None
# Wire modes that do not use the OpenAI chat-completions payload builder.
_NATIVE_API_MODES = frozenset({"codex_responses", "bedrock_converse", "gemini_native"})


class ModelGatewayBusinessError(RuntimeError):
    """A relay reported an application error despite returning HTTP 200."""

    def __init__(self, message: str, *, retry_after: str | None = None,
                 request_id: str | None = None,
                 provider_code: str | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.request_id = request_id
        self.provider_code = provider_code


def _business_code(value: Any) -> str | None:
    """Return a normalized provider business code, or None for success/empty."""
    if value is None or value is False:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"0", "ok", "success"}:
        return None
    return text


def _business_error(data: Any, headers: Any = None) -> ModelGatewayBusinessError | None:
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    error_record = error if isinstance(error, dict) else None
    code = data.get("code", data.get("error_code"))
    provider_code = _business_code(
        data.get("providerCode")
        or data.get("provider_code")
        or (error_record or {}).get("providerCode")
        or (error_record or {}).get("provider_code")
    )
    failed = (
        data.get("success") is False
        or bool(provider_code)
        or (
            code not in (None, "", 0, "0", False)
            and str(code).strip().lower() not in {"ok", "success"}
        )
        or error not in (None, False, "", {})
    )
    if not failed:
        return None
    message = error_record.get("message") if error_record else error
    message = (
        message
        or data.get("providerMessage")
        or data.get("message")
        or data.get("msg")
        or f"gateway business error ({provider_code or code})"
    )
    get = getattr(headers, "get", lambda _key, _default=None: None)
    request_id = get("x-request-id") or get("request-id") or get("trace-id")
    if request_id:
        message = f"{message} (request id: {request_id})"
    return ModelGatewayBusinessError(
        str(message), retry_after=get("retry-after"), request_id=request_id,
        provider_code=provider_code,
    )


def _provider_semaphore(route: Any) -> threading.BoundedSemaphore:
    """Queue provider requests at the configured upstream concurrency limit."""
    from atlas.config import get_config

    host = (urlsplit(str(getattr(route, "base_url", "") or "")).hostname or "").lower()
    provider = "d1api" if "d1api" in host else str(getattr(route, "provider", "default") or "default").lower()
    configured = get_config().get("models.provider_concurrency", {}) or {}
    try:
        limit = max(1, min(128, int(configured.get(provider, 8)))) if isinstance(configured, dict) else 8
    except (TypeError, ValueError):
        limit = 8
    key = f"{provider}:{limit}"
    with _PROVIDER_SEMAPHORES_LOCK:
        return _PROVIDER_SEMAPHORES.setdefault(key, threading.BoundedSemaphore(limit))


def _provider_timeout(route: Any, *, streaming: bool) -> httpx.Timeout:
    from atlas.config import get_config

    provider = str(getattr(route, "provider", "default") or "default").lower()
    configured = get_config().get("models.provider_timeouts", {}) or {}
    row = configured.get(provider, {}) if isinstance(configured, dict) else {}
    row = row if isinstance(row, dict) else {}
    defaults = {"connect": 15.0, "read": 300.0 if streaming else 120.0,
                "write": 30.0, "pool": 10.0}
    values = {}
    for key, default in defaults.items():
        try:
            values[key] = max(1.0, min(900.0, float(row.get(key, default))))
        except (TypeError, ValueError):
            values[key] = default
    return httpx.Timeout(**values)


def _request_budget_estimate(route: Any, messages: list[dict[str, Any]], wire_model: str) -> int:
    """Estimated input tokens for one request, metering images separately.

    Text-only requests keep the original joined-content estimate unchanged.
    When image parts exist, their base64 payload is projected out of the text
    side first; DeepSeek routes then add the published v41 grid price for each
    occurrence, so one image is never charged both as text and as vision
    tokens. Anything unexpected falls back to the original text estimate —
    metering must never break a request.
    """
    from atlas.models.tokens import estimate_tokens

    def _text_estimate(items: list[Any]) -> int:
        request_text = "\n".join(str(item.get("content") or "") for item in items)
        return max(1, estimate_tokens(request_text, model=wire_model))

    try:
        images = list(iter_image_parts(messages))
    except (AttributeError, TypeError, ValueError, KeyError):  # an unreadable shape is simply "no images"
        images = []
    if not images:
        return _text_estimate(messages)
    try:
        text_estimate = _text_estimate(strip_image_payloads(messages))
        if is_deepseek_route(route):
            text_estimate += deepseek_message_image_tokens(messages)
        return text_estimate
    except Exception:  # noqa: BLE001 - estimation must never block the request
        import logging

        logging.getLogger(__name__).warning("router.image_token_estimate_failed", exc_info=True)
        return _text_estimate(messages)


@dataclass(frozen=True)
class RouteSpec:
    provider: str
    api_mode: str
    model: str
    base_url: str | None
    key: str | None = field(default=None, repr=False, compare=False)
    credential_pool: Any | None = field(default=None, repr=False, compare=False)
    purpose: str = "conversation"
    fallback_reason: str | None = None
    # True when the resolved route carries no credential and the endpoint is not
    # a loopback/private anonymous server. model_call fails such a route fast
    # instead of sending a request that can only end in a provider 401.
    missing_credential: bool = False
    # The model id the provider endpoint expects on the wire.
    # ``model`` keeps the registry's litellm-style id (``openai/deepseek-...``);
    # the wire never sees that routing prefix — relays 404 it — so every request
    # transport consumer sends ``wire_model`` (the bare/native id) instead.
    wire_model: str = ""
    model_id: str = ""
    capabilities: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    # Atlas-only transport configuration; proxy credentials never appear in repr/logs.
    network_proxy_url: str | None = field(default=None, repr=False, compare=False)
    network_ca_bundle_path: str | None = field(default=None, repr=False, compare=False)
    network_trust_env: bool | None = field(default=None, repr=False, compare=False)


_USAGE_CALLBACK: ContextVar[Callable[[dict[str, Any]], Any] | None] = ContextVar(
    "atlas_model_usage_callback", default=None,
)


@contextmanager
def model_usage_callback(callback: Callable[[dict[str, Any]], Any] | None):
    """Scope auxiliary provider request rows to the active Atlas run."""
    if callback is None:
        yield
        return
    token = _USAGE_CALLBACK.set(callback)
    try:
        yield
    finally:
        _USAGE_CALLBACK.reset(token)


@dataclass(frozen=True)
class CompletionResult:
    text: str
    usage: Any = field(default=None, repr=False, compare=False)
    raw: Any = field(default=None, repr=False, compare=False)
    # Durable retry ledger snapshot for this auxiliary call (attempts, reasons,
    # delays and metered tokens); the kernel's single retry authority fills it.
    retry_state: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


NativeProbe = Callable[[str, str, str], Any]


async def _probe_anthropic_messages(base_url: str, api_key: str, model: str) -> tuple[bool, str | None]:
    endpoint = _messages_endpoint(base_url)
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "OK"}],
    }
    network = load_model_network_settings()
    assert_transport_supported(network, provider="anthropic", api_mode="anthropic_messages")
    from atlas.engine.agent.proxy_bypass import loopback_request_kwargs

    client = (
        build_model_httpx_client(
            network, base_url=base_url, async_mode=True, timeout=httpx.Timeout(5.0),
        )
        if network.enabled else httpx.AsyncClient(timeout=5.0, **loopback_request_kwargs(base_url))
    )
    try:
        async with client:
            response = await client.post(endpoint, headers=headers, json=body)
    except httpx.HTTPError as exc:
        return False, f"Anthropic Messages 探测失败：{type(exc).__name__}"
    if response.status_code in {404, 405, 501}:
        return False, f"网关不支持 Anthropic Messages（HTTP {response.status_code}）"
    if response.status_code >= 500:
        return False, f"Anthropic Messages 探测返回 HTTP {response.status_code}"
    return True, None


def _messages_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/messages" if base.lower().endswith("/v1") else f"{base}/v1/messages"


def _model_for_provider(model: dict[str, Any], native: bool) -> str:
    if not native:
        return str(model.get("litellm_model") or model.get("id") or "")
    native_model = str(model.get("native_model") or "").strip()
    if native_model:
        return native_model
    litellm_model = str(model.get("litellm_model") or model.get("id") or "")
    return litellm_model.split("/", 1)[1] if "/" in litellm_model else litellm_model


def _foundry_endpoint(base_url: str | None, provider: str | None = None) -> bool:
    """True for Azure Foundry's ``/anthropic`` surface (Entra identity, ``api-version``).

    Deliberately host-scoped: Minimax also serves an ``/anthropic`` path but is
    not Foundry and must keep its own beta/auth contract. A loopback endpoint is
    only treated as Foundry for an azure/foundry provider row (test emulators);
    ordinary local Anthropic-compatible servers keep ``x-api-key``.
    """
    try:
        from atlas.models.cloud_transports.azure_entra import is_foundry_anthropic

        if not is_foundry_anthropic(base_url):
            return False
        host = (urlsplit(str(base_url or "")).hostname or "").lower()
        if host in {"127.0.0.1", "localhost", "::1"}:
            name = str(provider or "").lower()
            return "foundry" in name or "azure" in name
        return any(marker in host for marker in ("azure.com", "azure.cn", "cognitiveservices"))
    except (ImportError, ValueError, TypeError):
        return False


def _anonymous_endpoint(base_url: str | None) -> bool:
    """Whether an endpoint may legitimately serve requests without a key."""
    try:
        host = urlsplit(str(base_url or "")).hostname or ""
    except ValueError:
        return False
    if not host:
        return False
    if host in {"localhost", "::1"} or host.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local




def _record_candidate_success(route: RouteSpec, candidate: str) -> None:
    from atlas.models.credential_pool.cooldown import record_success

    record_success(route.wire_model or route.model or candidate)


def _recover_aux_failure(route: RouteSpec, exc: BaseException) -> bool:
    """One in-place recovery for a failed auxiliary candidate: rotate or retry same.

    Only pooled routes get the extra attempt; a route without a pool keeps the
    old candidate-advance behavior. The pool owns the "bench (credential,
    model)" decision and the classifier owns the verdict.
    """
    from atlas.agent.error_classifier import classify_api_error
    from atlas.models.aux_executor import retry_after_from_response
    from atlas.models.credential_pool.cooldown import record_failure

    classified = classify_api_error(exc)
    model = route.wire_model or route.model
    if classified.retryable:
        record_failure(model)
    pool = route.credential_pool
    recover = getattr(pool, "recover_from_failure", None)
    if not callable(recover):
        return False
    recovery = recover(
        classified.status_code, model=model, api_key_hint=route.key,
    )
    if not recovery.should_retry:
        return False
    wait = classified.retry_after_s
    response = getattr(exc, "response", None)
    if wait is None and response is not None:
        wait = retry_after_from_response(response)
    if wait is not None:
        executor = _aux_executor()
        executor._sleep(min(max(0.0, float(wait)), executor.retry_after_cap))
    return True


class ModelRouter:
    """Resolve model routes and execute supported requests over Atlas HTTPX transport."""

    def __init__(self, model_manager: Any, *, native_probe: NativeProbe | None = None) -> None:
        self.model_manager = model_manager
        self._native_probe = native_probe or _probe_anthropic_messages
        self._probe_locks: dict[str, asyncio.Lock] = {}

    async def resolve(self, model_id: str, purpose: str) -> RouteSpec:
        selected = next(
            (item for item in self.model_manager.list_models()
             if str(item.get("id")) == str(model_id)
             or str(item.get("litellm_model")) == str(model_id)),
            None,
        )
        if selected is None:
            raise ValueError(f"Unknown model route: {model_id}")
        raw_provider = str(selected.get("atlas_provider") or selected.get("provider") or "")
        provider_id = catalog.resolve_catalog_id(raw_provider) or raw_provider
        provider_entry = (
            self.model_manager.provider_entry(provider_id) if hasattr(self.model_manager, "provider_entry")
            else catalog.get_provider(provider_id)
        ) or {}
        configured_mode = self._canonical_mode(
            str(selected.get("api_mode") or provider_entry.get("api_mode") or "openai")
        )
        native_supported = configured_mode == "anthropic_messages"
        litellm_model = _model_for_provider(selected, native=False)
        native_model = _model_for_provider(selected, native=True)

        if selected.get("local_only") is True:
            # Local Ollama routes must not inherit provider/global credentials,
            # gateway endpoints, or the configured model proxy. Reject malformed
            # persisted entries instead of silently routing them elsewhere.
            if provider_id == "ollama":
                if (str(selected.get("base_url") or "") != _OLLAMA_LOCAL_BASE_URL
                        or not litellm_model.startswith("ollama/")
                        or not litellm_model.removeprefix("ollama/").strip()):
                    raise ValueError("Invalid local-only Ollama model route")
                return self._route(
                    selected, provider_id, litellm_model, _OLLAMA_LOCAL_BASE_URL,
                    None, None, "chat_completions", purpose,
                    wire_model=native_model, direct_local=True,
                )
            if provider_id == "llama-cpp":
                base_url = str(selected.get("base_url") or "")
                parsed = urlsplit(base_url)
                if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
                        or not parsed.port or not litellm_model.startswith("llama-cpp/")
                        or not litellm_model.removeprefix("llama-cpp/").strip()):
                    raise ValueError("Invalid local-only llama.cpp model route")
                return self._route(
                    selected, provider_id, litellm_model, base_url,
                    None, None, "chat_completions", purpose,
                    wire_model=native_model, direct_local=True,
                )
            raise ValueError("Invalid local-only model route")

        provider_cfg = self.model_manager.provider_config(provider_id)
        provider_key = self.model_manager.resolve_api_key(provider_id)
        model_key = self.model_manager.resolve_model_api_key(str(selected.get("id") or "")) \
            if selected.get("custom") and hasattr(self.model_manager, "resolve_model_api_key") else None
        if model_key:
            provider_key = model_key
        pool = self.model_manager.credential_pool(provider_id)
        if pool is not None and not model_key:
            _choose = getattr(pool, "choose", None) or pool.select
            entry = _choose(model=native_model)
            if entry is not None:
                provider_key = entry.runtime_api_key
        provider_base = (
            selected.get("base_url")
            or provider_cfg.get("base_url")
            or provider_entry.get("default_base_url")
        )

        gateway_base = str(getattr(self.model_manager, "gateway_base_url", "") or "").strip()
        gateway_key = str(getattr(self.model_manager, "gateway_api_key", "") or "")
        custom_endpoint = bool(selected.get("custom") and selected.get("base_url"))
        override = self.model_manager.get_api_mode_override(provider_id)
        if not override and selected.get("custom"):
            override = str(selected.get("api_mode") or "") or None
        if override:
            override = self._canonical_mode(override)

        if override == "anthropic_messages" and not native_supported:
            raise ValueError(f"Provider {provider_id} does not declare Anthropic Messages support")

        if override:
            if override == "anthropic_messages":
                use_provider_credentials = bool(provider_key)
                return self._route(
                    selected, provider_id, native_model,
                    provider_base if use_provider_credentials or custom_endpoint else gateway_base,
                    provider_key if use_provider_credentials else (None if custom_endpoint else gateway_key),
                    pool if use_provider_credentials and not model_key else None,
                    "anthropic_messages", purpose, wire_model=native_model,
                    allow_keyless=_foundry_endpoint(provider_base, provider_id),
                )
            if override in _NATIVE_API_MODES:
                if override == "codex_responses":
                    base_url = provider_base if provider_key or custom_endpoint else gateway_base
                    key = provider_key or (None if custom_endpoint else gateway_key) or None
                    return self._route(
                        selected, provider_id, native_model, base_url or None, key,
                        pool if provider_key else None, override, purpose,
                        wire_model=native_model,
                    )
                return self._route(
                    selected, provider_id, native_model, provider_base, provider_key,
                    pool if provider_key else None, override, purpose,
                    wire_model=native_model, allow_keyless=True,
                )
            base_url = provider_base if provider_key or custom_endpoint else gateway_base
            key = provider_key or (None if custom_endpoint else gateway_key) or None
            return self._route(
                selected, provider_id, litellm_model, base_url or None, key, pool if provider_key else None,
                self._canonical_mode(override), purpose, wire_model=native_model,
            )

        if configured_mode in _NATIVE_API_MODES:
            # A provider/model row that declares a native cloud wire must not fall
            # back to the gateway's chat-completions endpoint (which speaks a
            # different protocol); route it directly, keyless when the vendor
            # identity (AWS/ADC/Entra) is the credential.
            if configured_mode == "codex_responses":
                base_url = provider_base if provider_key or custom_endpoint else gateway_base
                key = provider_key or (None if custom_endpoint else gateway_key) or None
                return self._route(
                    selected, provider_id, native_model, base_url or None, key,
                    pool if provider_key else None, configured_mode, purpose,
                    wire_model=native_model,
                )
            return self._route(
                selected, provider_id, native_model, provider_base, provider_key,
                pool if provider_key else None, configured_mode, purpose,
                wire_model=native_model, allow_keyless=True,
            )

        if native_supported and provider_key:
            return self._route(
                selected, provider_id, native_model, provider_base, provider_key, pool,
                "anthropic_messages", purpose, wire_model=native_model,
            )

        if custom_endpoint and not provider_key:
            # A model with its own endpoint must never receive the unrelated
            # gateway credential or silently fall back to the gateway route.
            return self._route(
                selected, provider_id, litellm_model, str(provider_base), None, None,
                self._canonical_mode(override or configured_mode), purpose,
                wire_model=native_model,
            )

        if native_supported and not provider_key and _foundry_endpoint(provider_base, provider_id):
            # Azure AI Foundry /anthropic: the credential is the Entra identity, not a
            # static key, so never diverge to the gateway's chat-completions wire.
            return self._route(
                selected, provider_id, native_model, provider_base, None, None,
                "anthropic_messages", purpose, wire_model=native_model, allow_keyless=True,
            )

        if native_supported and gateway_base and gateway_key and not custom_endpoint:
            supported, reason = await self._gateway_native_support(
                provider_id, gateway_base, gateway_key, native_model,
            )
            if supported:
                return self._route(
                    selected, provider_id, native_model, gateway_base, gateway_key, None,
                    "anthropic_messages", purpose, wire_model=native_model,
                )
            return self._route(
                selected, provider_id, litellm_model, gateway_base, gateway_key, None,
                "chat_completions", purpose, fallback_reason=reason, wire_model=native_model,
            )

        if provider_key:
            return self._route(
                selected, provider_id, litellm_model, provider_base, provider_key, pool,
                "chat_completions", purpose, wire_model=native_model,
            )
        if gateway_base and gateway_key:
            return self._route(
                selected, provider_id, litellm_model, gateway_base, gateway_key, None,
                "chat_completions", purpose, wire_model=native_model,
            )
        return self._route(
            selected, provider_id, litellm_model, provider_base or None, None, pool,
            "chat_completions", purpose, wire_model=native_model,
        )

    async def _gateway_native_support(
        self, provider_id: str, base_url: str, api_key: str, model: str,
    ) -> tuple[bool, str | None]:
        key_fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
        cached = self.model_manager.get_api_mode_probe(provider_id)
        if (cached and cached.get("base_url") == base_url.rstrip("/")
                and cached.get("credential_fingerprint") == key_fingerprint
                and isinstance(cached.get("supported"), bool)):
            return cached["supported"], cached.get("reason")
        lock = self._probe_locks.setdefault(provider_id, asyncio.Lock())
        async with lock:
            cached = self.model_manager.get_api_mode_probe(provider_id)
            if (cached and cached.get("base_url") == base_url.rstrip("/")
                    and cached.get("credential_fingerprint") == key_fingerprint
                    and isinstance(cached.get("supported"), bool)):
                return cached["supported"], cached.get("reason")
            result = self._native_probe(base_url, api_key, model)
            if inspect.isawaitable(result):
                supported, reason = await result
            else:
                supported, reason = result
            self.model_manager.set_api_mode_probe(provider_id, {
                "endpoint": _messages_endpoint(base_url),
                "base_url": base_url.rstrip("/"),
                "credential_fingerprint": key_fingerprint,
                "supported": bool(supported),
                "reason": reason,
                "checked_at": time.time(),
            })
            return bool(supported), reason

    @staticmethod
    def _canonical_mode(value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode == "openai":
            return "chat_completions"
        if mode in {"generate_content", "generatecontent"}:
            return "gemini_native"
        return value

    @staticmethod
    def _route(
        model_data: dict[str, Any], provider: str, model: str, base_url: str | None,
        key: str | None, pool: Any | None, api_mode: str, purpose: str,
        fallback_reason: str | None = None, wire_model: str = "", direct_local: bool = False,
        allow_keyless: bool = False,
    ) -> RouteSpec:
        network = ModelNetworkSettings() if direct_local else load_model_network_settings()
        assert_transport_supported(network, provider=provider, api_mode=api_mode)
        return RouteSpec(
            provider=provider, api_mode=api_mode, model=model, base_url=base_url,
            key=key, credential_pool=pool, purpose=purpose, fallback_reason=fallback_reason,
            missing_credential=bool(
                not allow_keyless and not key and not direct_local and not _anonymous_endpoint(base_url)
            ),
            wire_model=wire_model or model, model_id=str(model_data.get("id") or ""),
            capabilities=dict(model_data.get("capabilities") or {})
            if isinstance(model_data.get("capabilities"), dict) else {},
            network_proxy_url=network.proxy_url,
            network_ca_bundle_path=network.ca_bundle_path,
            network_trust_env=network.trust_env,
        )

    async def complete(self, route: RouteSpec, messages: list[dict[str, Any]], **kwargs: Any) -> CompletionResult:
        """Run one auxiliary request over the same Atlas-owned HTTP transport."""
        wire_model = route.wire_model or route.model
        usage_callback = kwargs.pop("usage_callback", None) or _USAGE_CALLBACK.get()
        from atlas.usage import env_run_usage_budget

        if route.purpose in _MEMORY_AUXILIARY_PURPOSES and kwargs.get("timeout") is None:
            kwargs["timeout"] = _MEMORY_AUXILIARY_TIMEOUT_SECONDS
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = _provider_timeout(route, streaming=False)
        if (
            route.purpose in _MEMORY_AUXILIARY_PURPOSES
            and (route.wire_model or route.model) in _MEMORY_LOW_REASONING_MODELS
        ):
            extra_body = kwargs.get("extra_body")
            memory_extra_body = dict(extra_body) if isinstance(extra_body, dict) else {}
            memory_extra_body.setdefault("reasoning_effort", "low")
            kwargs["extra_body"] = memory_extra_body

        request_id = uuid.uuid4().hex
        network = ModelNetworkSettings(
            proxy_url=route.network_proxy_url,
            ca_bundle_path=route.network_ca_bundle_path,
            trust_env=route.network_trust_env,
        )
        assert_transport_supported(network, provider=route.provider, api_mode=route.api_mode)
        budget = env_run_usage_budget()
        estimate = _request_budget_estimate(route, messages, wire_model)
        if budget is not None and not budget.reserve(
            request_id, estimate, purpose=route.purpose,
            model=route.model_id or route.model, wire_model=wire_model,
        ):
            reason = (
                "Estimated run cost limit reached or model price is unknown"
                if budget.cost_limit_usd is not None else "Run input-token budget reached"
            )
            raise RuntimeError(f"{reason}; the auxiliary model request was not sent.")
        try:
            response = await asyncio.to_thread(
                _post_completion_queued, route, messages, kwargs, network,
                _provider_semaphore(route), budget is None,
            )
        except BaseException:
            if budget is not None:
                budget.release(request_id)
            raise
        text = _response_text(response)
        if not text:
            text = _promoted_reasoning_text(route, response)
        usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
        if usage is None:
            # The provider sent no counters: charge nothing and release the
            # reservation, exactly like the old auxiliary path did.
            if budget is not None:
                budget.release(request_id)
            return CompletionResult(text=text, usage=usage, raw=response)
        # One authoritative meter for every Atlas request: the auxiliary row is
        # built by ``atlas.models.usage_meter`` (same disjoint cache buckets,
        # reasoning subset and image price the conversation path uses), instead
        # of the kernel-owned duplicate in ``turn_usage.report_auxiliary_usage``
        # which dropped cached/cache-write tokens from the billed input.
        from atlas.models.usage_meter import measure_usage

        measured = measure_usage(
            usage, estimated_input_tokens=estimate,
            image_tokens=_auxiliary_image_tokens(route, messages),
        )
        row = measured.row(
            request_id=request_id, purpose=route.purpose,
            model=route.model_id or route.model, provider=route.provider,
            wire_model=wire_model, extra={"api_mode": route.api_mode},
        )
        if budget is not None:
            budget.record(row)
        observed = usage_callback(row) if usage_callback is not None else None
        if inspect.isawaitable(observed):
            try:
                await observed
            except Exception:
                import logging

                logging.getLogger(__name__).warning("Auxiliary usage observer callback failed", exc_info=True)
        return CompletionResult(text=text, usage=usage, raw=response)

    def stream(
        self, route: RouteSpec, messages: list[dict[str, Any]], **kwargs: Any,
    ) -> Any:
        """Return a blocking iterator of OpenAI-shaped chunks for the main run loop."""
        network = ModelNetworkSettings(
            proxy_url=route.network_proxy_url, ca_bundle_path=route.network_ca_bundle_path,
            trust_env=route.network_trust_env,
        )
        assert_transport_supported(network, provider=route.provider, api_mode=route.api_mode)
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = _provider_timeout(route, streaming=True)
        semaphore = _provider_semaphore(route)
        allow_transport_retries = kwargs.pop("_atlas_allow_transport_retries", True)
        # The kernel's durable retry ledger receives every stream-layer retry
        # and the one stream→non-stream degradation through this sink. These are
        # transport seams, never provider request fields, so they are popped
        # before the request body is built.
        retry_sink = kwargs.pop("_atlas_retry_sink", None)
        kwargs.pop("_atlas_retry_model", None)  # model identity is on the route
        endpoint = _stream_endpoint(route)

        managed: _ManagedBlockingStream
        policy = _stream_policy(allow_transport_retries)
        circuit_key = _stream_circuit_key(route)

        def open_stream():
            return _stream_completion(
                route, messages, kwargs, network,
                allow_transport_retries=allow_transport_retries,
                on_response=managed._set_response,
                retry_allowed=managed.retry_allowed,
            )

        def fallback():
            # The response body of a broken stream is useless; ask the same
            # route once for a non-stream completion. Strip SSE-only options so
            # relays that validate the payload do not 400 the fallback.
            fallback_kwargs = {
                key: value for key, value in kwargs.items()
                if key not in {"stream", "stream_options", "sdk_betas"}
            }
            return _post_completion(
                route, messages, fallback_kwargs, network,
                allow_transport_retries=False,
            )

        def queued_stream():
            semaphore.acquire()
            try:
                yield from resilient_stream(
                    open_stream,
                    fallback if allow_transport_retries else None,
                    policy,
                    key=circuit_key,
                    provider=route.provider,
                    model=route.wire_model or route.model,
                    endpoint=endpoint,
                    retry_allowed=managed.retry_allowed,
                    manager=get_stream_resilience_manager(),
                    observer=retry_sink if callable(retry_sink) else None,
                )
            finally:
                semaphore.release()

        managed = _ManagedBlockingStream(queued_stream())
        return managed

    async def complete_for(
        self, model_id: str, purpose: str, messages: list[dict[str, Any]],
        fallbacks: list[str] | None = None, **kwargs: Any,
    ) -> CompletionResult:
        candidates = [model_id, *(fallbacks or [])]
        for alt in ("deepseek-v4.1-flash", "deepseek-v3"):
            if alt not in candidates:
                candidates.append(alt)
        last_error: Exception | None = None
        attempted: list[str] = []

        def trace_auxiliary(
            route: RouteSpec | None, candidate: str, started: float,
            status: str, result: CompletionResult | None = None, error: Exception | None = None,
        ) -> None:
            """Feed title/compaction/planning calls into the one trajectory store.

            ``complete_for`` bypasses the kernel's streaming path, so without
            this hook the model-trajectory pane never shows the title call. The
            recorder itself is opt-in, bounded and redacted; a diagnostics
            failure must never break the auxiliary request.
            """
            try:
                from atlas.observability import model_io

                model_io.record_model_io(
                    request_id=uuid.uuid4().hex,
                    model_id=str(getattr(route, "model_id", "") or candidate),
                    provider_id=str(getattr(route, "provider", "") or ""),
                    model_role=str(purpose or ""),
                    query_source=purpose or "sidecar",
                    attempt=1,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    status=status,
                    messages=messages,
                    response=(
                        {"text": result.text, "usage": getattr(result, "usage", None)}
                        if result is not None else None
                    ),
                    error=(
                        {"category": type(error).__name__, "detail": str(error)[:4000]}
                        if error is not None else None
                    ),
                )
            except Exception:  # noqa: BLE001 - optional diagnostics only
                return

        for candidate in candidates:
            for attempt in range(2):
                route: RouteSpec | None = None
                attempt_started = time.monotonic()
                try:
                    route = await self.resolve(candidate, purpose)
                    result = await self.complete(route, messages, **kwargs)
                    _record_candidate_success(route, candidate)
                    trace_auxiliary(route, candidate, attempt_started, "ok", result=result)
                    return result
                except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError, AssertionError) as exc:
                    last_error = exc
                    trace_auxiliary(route, candidate, attempt_started, "error", error=exc)
                    if attempt == 0 and route is not None and _recover_aux_failure(route, exc):
                        continue
                    break
            attempted.append(candidate)
        # Raise the FIRST failure, not the last. The candidate list ends with
        # hardcoded fallbacks ("deepseek-v4.1-flash", "deepseek-v3"); raising the
        # last error meant a genuinely broken primary route surfaced as
        # "Unknown model route: deepseek-v3", which sends every investigation to
        # the wrong place. The first error is the one about the model that was
        # actually asked for.
        if last_error is not None:
            detail = ", ".join(attempted)
            if len(attempted) > 1:
                raise RuntimeError(
                    f"All model candidates failed for {model_id!r} (tried: {detail})"
                ) from last_error
            raise last_error
        raise RuntimeError("No model candidates available")

    @staticmethod
    def atlas_agent_kwargs(route: RouteSpec) -> dict[str, Any]:
        """Kwargs accepted by the pinned engine agent constructor, including its public pool seam.

        The agent's transport sends ``model`` verbatim on the wire (no litellm
        indirection), so the agent is pinned to ``wire_model`` — the bare id the
        endpoint exposes. Passing the registry's litellm-style id here made real
        relays 404 every conversation turn (H10.2-DEFECT-1).
        """
        network = ModelNetworkSettings(
            proxy_url=route.network_proxy_url,
            ca_bundle_path=route.network_ca_bundle_path,
            trust_env=route.network_trust_env,
        )
        assert_transport_supported(network, provider=route.provider, api_mode=route.api_mode)
        return {
            "provider": route.provider,
            "model": route.wire_model or route.model,
            "base_url": route.base_url,
            "api_key": route.key,
            "api_mode": route.api_mode,
            "credential_pool": route.credential_pool,
            "_atlas_network_transport": {
                "proxy_url": route.network_proxy_url,
                "ca_bundle_path": route.network_ca_bundle_path,
                "trust_env": route.network_trust_env,
            },
        }


def _stream_policy(allow_transport_retries: bool) -> StreamResiliencePolicy:
    """Respect the caller's "no transport retries" switch (e.g. a spend budget).

    The kernel passes ``_atlas_allow_transport_retries=False`` when an usage
    budget is active; a stream retry or a non-stream fallback would issue a
    second billable request behind the budget's back, so we turn both off but
    keep the circuit breaker's fail-fast behaviour.
    """
    policy = get_stream_resilience_manager().policy
    if allow_transport_retries:
        return policy
    return replace(policy, max_stream_attempts=1, enable_fallback=False)


def _stream_circuit_key(route: RouteSpec) -> str:
    """Breaker identity: one relay+model route, never the credential."""
    return "|".join((
        str(route.provider or ""), str(route.api_mode or ""),
        str(route.base_url or ""), str(route.wire_model or route.model or ""),
    ))


def _stream_endpoint(route: RouteSpec) -> str:
    """``host:port`` of the stream endpoint for the durable retry ledger."""
    from atlas.models.retry_ledger import endpoint_host

    return endpoint_host(route.base_url)


def _auxiliary_image_tokens(route: RouteSpec, messages: list[dict[str, Any]]) -> int:
    """Route-priced visual tokens for one auxiliary request (0 when unpriced)."""
    try:
        if not messages or not any(iter_image_parts(messages)):
            return 0
        return max(0, int(deepseek_message_image_tokens(messages))) \
            if is_deepseek_route(route) else 0
    except Exception:  # noqa: BLE001 - an unreadable image is simply "no price"
        return 0


def _promoted_reasoning_text(route: RouteSpec, response: Any) -> str:
    """A clean reasoning-only stop on an explicitly trusted route becomes the answer.

    Only routes that opt in via ``capabilities.answer_in_reasoning`` (or the
    documented local parser route) are promoted; OpenRouter and non-chat
    transports are always refused by :func:`should_promote_reasoning_answer`.
    """
    from types import SimpleNamespace

    from atlas.models.reasoning_effort import should_promote_reasoning_answer

    choice = (response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)) or []
    first = choice[0] if choice else None
    message = (first.get("message") if isinstance(first, dict) else getattr(first, "message", None)) or {}
    finish = first.get("finish_reason") if isinstance(first, dict) else getattr(first, "finish_reason", None)
    reasoning = message.get("reasoning_content") if isinstance(message, dict) else getattr(message, "reasoning_content", "")
    details = message.get("reasoning_details") if isinstance(message, dict) else getattr(message, "reasoning_details", None)
    text = str(reasoning or "")
    if not text and isinstance(details, list):
        text = "".join(
            str(part.get("thinking") or "") for part in details
            if isinstance(part, dict) and part.get("type") == "thinking"
        )
    if not text.strip():
        return ""
    view = SimpleNamespace(
        provider=route.provider, base_url=route.base_url, api_mode=route.api_mode,
        answer_in_reasoning=route.capabilities.get("answer_in_reasoning"),
    )
    return text if should_promote_reasoning_answer(view, finish, False) else ""


def _response_text(response: Any) -> str:
    choices = response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)
    if choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else getattr(choices[0], "message", None)
        content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    else:
        content = response.get("content") if isinstance(response, dict) else getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(content or "")


def _endpoint(base_url: str | None, suffix: str) -> str:
    base = str(base_url or "").rstrip("/")
    if not base:
        raise ValueError("Model endpoint URL is not configured")
    if base.endswith("/" + suffix):
        return base
    return base if base.endswith(suffix) else f"{base}/{suffix.lstrip('/')}"


def _anthropic_payload(route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Build the Messages body through the family-aware Anthropic wire pass.

    The wire module owns the Claude 4.6+/4.7+/5.x thinking matrix, sampling
    stripping, tool-id/orphan/role sanitation, cache_control migration and
    redacted-thinking replay; the router still owns endpoint, credentials and
    the files-API rewrite applied by the caller.
    """
    from atlas.models.anthropic_wire import (
        build_anthropic_payload,
        endpoint_kind,
        replay_policy,
    )

    tools = kwargs.get("tools")
    if route.capabilities.get("supports_tools") is False:
        tools = None
    options = dict(kwargs)
    kind = endpoint_kind(route.base_url, route.provider)
    if kind == "third_party" and str(route.provider or "").lower() in {"anthropic", "claude"}             and _anonymous_endpoint(route.base_url):
        # A local Anthropic-compatible server (test harness, on-box proxy) round-trips
        # signed thinking exactly like the native API; never strip local replay.
        kind = "native"
    options["thinking_replay"] = replay_policy(kind)
    return build_anthropic_payload(
        route.wire_model or route.model,
        messages,
        tools,
        options,
        provider=route.provider,
    )


THINKING_OFF = frozenset({"off", "none", "disabled", "false", "0"})


def _reasoning_wire(route: RouteSpec, reasoning: Any) -> dict[str, Any]:
    """Map Atlas' effort onto the switch an OpenAI-compatible endpoint actually honours.

    "off" is not an OpenAI effort value: relays drop or 400 it, and DeepSeek-family
    models then think by default (measured on a relay: reasoning_effort="off" still
    produced reasoning on about half the requests). Each family has its own off switch.
    """
    if not isinstance(reasoning, dict):
        reasoning = {}
    from atlas.models.reasoning_effort import (
        DEEPSEEK_V4_EFFORTS, KIMI_K3_OVERRIDES, clamp_effort,
        kimi_supported_efforts, route_supported_efforts, thinking_toggle_extras,
    )

    effort = str(reasoning.get("effort") or "").strip().lower()
    if reasoning.get("enabled") is False:
        effort = "off"
    provider = (route.provider or "").lower()
    model = (route.wire_model or route.model or "").lower()
    if not effort:
        if "deepseek" in provider or "deepseek" in model:
            return {"thinking": {"type": "enabled"}}
        return {}
    from atlas.models.providers import get_profile

    profile = get_profile(provider)
    if profile is not None and profile.id == "lmstudio":
        # LM Studio crops to the per-model ``allowed_options``; an unsupported
        # level is omitted (the model's own default applies), never substituted.
        from atlas.models.providers.profile import crop_lmstudio_effort

        if effort in THINKING_OFF:
            return {}
        cropped = crop_lmstudio_effort(
            route.capabilities.get("lmstudio_reasoning_options"), effort,
        )
        return {"reasoning_effort": cropped} if cropped else {}
    if effort not in THINKING_OFF:
        if "deepseek" in provider or "deepseek" in model:
            supported = DEEPSEEK_V4_EFFORTS if "v4" in model else ("low", "medium", "high")
            toggle, values = thinking_toggle_extras(
                {"effort": effort}, supported, always_emit_toggle=True,
            )
            return {**toggle, **values}
        if "moonshot" in provider or "kimi" in provider or "kimi" in model:
            return {"reasoning_effort": clamp_effort(
                effort, kimi_supported_efforts(model), KIMI_K3_OVERRIDES,
            )}
        return {"reasoning_effort": clamp_effort(
            effort, route_supported_efforts(provider, model),
        )}
    if any(tag in model for tag in ("deepseek", "kimi", "moonshot", "glm", "zhipu")):
        return {"thinking": {"type": "disabled"}}
    if "qwen" in model or "qwq" in model:
        return {"enable_thinking": False}
    if model.rsplit("/", 1)[-1].startswith(("gpt-5", "o1", "o3", "o4")):
        return {"reasoning_effort": "minimal"}
    if "gemini" in model:
        return {"reasoning_effort": "none"}
    return {}


_OPENAI_MESSAGE_KEYS = frozenset({
    "role", "content", "tool_calls", "tool_call_id", "name", "refusal",
    "reasoning_content", "reasoning", "reasoning_details",
})


def _rejected_carrier_memory():
    """Process-wide learned 400 carrier rejections, keyed by (provider, host, model)."""
    global _REJECTED_CARRIERS
    if _REJECTED_CARRIERS is None:
        from atlas.models.providers.reasoning_carriers import RejectedCarrierMemory

        _REJECTED_CARRIERS = RejectedCarrierMemory()
    return _REJECTED_CARRIERS


def _openai_wire_messages(route: RouteSpec, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sanitize the wire copy of chat-completions history without touching stored messages."""
    from atlas.engine.agent.message_sanitization import (
        close_interrupted_tool_sequence,
        repair_tool_call_arguments,
    )

    cleaned = close_interrupted_tool_sequence(messages)
    repaired: list[dict[str, Any]] = []
    for message in cleaned:
        if not isinstance(message, dict):
            continue
        tool_calls = message.get("tool_calls")
        if message.get("role") == "assistant" and isinstance(tool_calls, list) and tool_calls:
            rebuilt = []
            for call in tool_calls:
                if not isinstance(call, dict):
                    rebuilt.append(call)
                    continue
                function = call.get("function")
                if not isinstance(function, dict):
                    rebuilt.append(call)
                    continue
                arguments, changed = repair_tool_call_arguments(function.get("arguments"))
                if not changed:
                    rebuilt.append(call)
                    continue
                rebuilt.append({
                    **call,
                    "function": {**function, "arguments": arguments},
                })
            message = {**message, "tool_calls": rebuilt}
        repaired.append(message)
    memory = _rejected_carrier_memory()
    filtered = memory.filter_messages(
        repaired, route.provider, route.base_url, route.wire_model or route.model,
    )
    for message in filtered:
        if (message.get("role") == "assistant" and not message.get("tool_calls")
                and not message.get("content")
                and any(key in message for key in ("reasoning", "reasoning_content", "reasoning_details"))):
            message["content"] = "(Thinking removed)"
            for key in ("reasoning", "reasoning_content", "reasoning_details"):
                message.pop(key, None)
    return filtered


def _openai_payload(route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any]) -> dict[str, Any]:
    if route.api_mode not in {"openai", "chat_completions"}:
        raise NotImplementedError(f"Atlas direct transport does not support API mode {route.api_mode!r}")
    wire_messages = _openai_wire_messages(route, messages)
    payload: dict[str, Any] = {
        "model": route.wire_model or route.model,
        "messages": [
            {key: value for key, value in message.items() if key in _OPENAI_MESSAGE_KEYS}
            for message in wire_messages
        ],
        "stream": bool(kwargs.get("stream", False)),
    }
    for key in ("max_tokens", "max_completion_tokens", "temperature", "top_p", "stop", "stream_options", "tools", "tool_choice", "parallel_tool_calls", "service_tier", "response_format"):
        if kwargs.get(key) is not None:
            payload[key] = kwargs[key]
    payload.update(_reasoning_wire(route, kwargs.get("reasoning_config")))
    from atlas.models.providers import get_profile

    profile = get_profile(route.provider)
    if profile is not None:
        # Declarative per-family extras (Gemini/DashScope/GLM/LM Studio…). Pure and
        # HTTP-free; a caller's explicit extra_body still wins, below.
        reasoning = kwargs.get("reasoning_config")
        payload.update(profile.build_extra_body(
            route.wire_model or route.model,
            reasoning.get("effort") if isinstance(reasoning, dict) else None,
            reasoning,
            allowed_options=route.capabilities.get("lmstudio_reasoning_options"),
            base_url=route.base_url,
            supports_reasoning=route.capabilities.get("supports_reasoning", True) is not False,
        ))
    extra = kwargs.get("extra_body")
    if isinstance(extra, dict):
        payload.update(extra)
    if profile is not None and profile.parameter_mappings:
        reasoning = kwargs.get("reasoning_config")
        payload = profile.apply_parameter_mappings(payload, source_values={
            "reasoning_effort": reasoning.get("effort") if isinstance(reasoning, dict) else None,
            "max_output_tokens": kwargs.get("max_output_tokens", kwargs.get("max_tokens")),
        })
    # Model capability gates apply to the final wire payload as well as the
    # standard arguments; provider-specific extra_body must not re-enable tools.
    if route.capabilities.get("supports_tools") is False:
        for key in ("tools", "tool_choice", "parallel_tool_calls"):
            payload.pop(key, None)
    return payload


_FILES_API_MEDIA_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def _is_deepseek_family(route: RouteSpec) -> bool:
    """Whether a route names a DeepSeek model (Files API owner)."""
    provider = str(route.provider or "").lower()
    model = str(route.wire_model or route.model or "").lower()
    return provider.startswith("deepseek") or "deepseek" in model


def _files_api_route_eligible(route: RouteSpec) -> bool:
    """Only direct Anthropic-Messages routes can carry ``file_id`` image sources.

    The Files API and its ``{"type": "file", "file_id": ...}`` image source are
    DeepSeek Messages constructs; OpenAI-compatible chat completions has no
    equivalent, so those routes keep the existing inline base64 semantics.
    Plain-HTTP endpoints are limited to loopback so an API key is never sent
    unencrypted to a remote host.
    """
    if route.api_mode != "anthropic_messages" or not route.base_url or not route.key:
        return False
    if not _is_deepseek_family(route):
        return False
    parsed = urlsplit(str(route.base_url))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.scheme == "http":
        host = parsed.hostname.lower()
        return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")
    return True


def _apply_files_api(route: RouteSpec, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Replace inline base64 images with provider file ids when enabled.

    The transform is all-or-nothing: any upload/configuration failure returns
    the original payload so the request keeps the established inline
    semantics. Only ``source.type == "base64"`` blocks are candidates; remote
    URL images are never fetched or uploaded.
    """
    if not _files_api_route_eligible(route):
        return payload, False
    try:
        from atlas.models.file_store import (
            attachment_digest,
            default_file_store,
            files_api_settings_from_config,
            variant_digest,
        )
        from atlas.models.file_store import FileConnection
        from atlas.models.files_api import FilesApiError

        settings = files_api_settings_from_config()
        if not settings.enabled:
            return payload, False
        candidates: list[tuple[dict[str, Any], dict[str, Any], bytes, str]] = []
        for message in payload.get("messages") or []:
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "image":
                    continue
                source = block.get("source")
                if not isinstance(source, dict) or source.get("type") != "base64":
                    continue
                media_type = str(source.get("media_type") or "")
                encoded = source.get("data")
                if media_type not in _FILES_API_MEDIA_TYPES or not isinstance(encoded, str):
                    continue
                import base64
                import binascii

                try:
                    data = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError):
                    # Preserve the existing wire behavior for malformed caller input.
                    return payload, False
                candidates.append((block, source, data, media_type))
        if not candidates:
            return payload, False
        connection = FileConnection(
            base_url=str(route.base_url),
            headers={"x-api-key": str(route.key)},
        )
        route_identity = "\0".join((
            str(route.provider), str(route.wire_model or route.model), route.api_mode,
        ))
        store = default_file_store(
            settings.index_path or None, timeout_seconds=settings.timeout_seconds,
        )
        replacements: list[tuple[dict[str, Any], str]] = []
        for block, _source, data, media_type in candidates:
            attachment_id = attachment_digest(data)
            variant_id = variant_digest(attachment_id, media_type, route_identity)
            reference = store.ensure_uploaded(
                data, media_type, attachment_id, variant_id,
                connection, settings.policy,
            )
            replacements.append((block, reference.record.file_id))
    except FilesApiError as exc:
        import logging

        logging.getLogger(__name__).warning(
            "model.files_api_fallback provider=%s code=%s status=%s",
            route.provider, exc.code, exc.status,
        )
        return payload, False
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError):  # Files API failures must never break the request
        import logging

        logging.getLogger(__name__).warning(
            "model.files_api_fallback provider=%s code=UNEXPECTED", route.provider,
        )
        return payload, False
    for block, file_id in replacements:
        block["source"] = {"type": "file", "file_id": file_id}
    return payload, True


def _signature_memory():
    global _SIGNATURE_REJECTIONS
    if _SIGNATURE_REJECTIONS is None:
        from atlas.models.anthropic_wire import SignatureRejectionMemory

        _SIGNATURE_REJECTIONS = SignatureRejectionMemory()
    return _SIGNATURE_REJECTIONS


def _codex_reasoning_memory():
    global _CODEX_REASONING
    if _CODEX_REASONING is None:
        from atlas.models.codex_responses import IssuerBoundReasoning

        _CODEX_REASONING = IssuerBoundReasoning()
    return _CODEX_REASONING


def _codex_response(route: RouteSpec, payload: Any) -> Any:
    """Normalize a Responses JSON body into the OpenAI-shaped result callers expect."""
    from types import SimpleNamespace

    from atlas.models.codex_responses import codex_issuer, parse_codex_response

    issuer = codex_issuer(route.base_url, route.provider)
    completion = parse_codex_response(
        payload, issuer=issuer, memory=_codex_reasoning_memory(),
    )
    if completion.error:
        raise RuntimeError(f"Responses API request failed: {completion.error}")
    reasoning_details = [{"type": "thinking", **item} for item in completion.reasoning_items]
    message = SimpleNamespace(
        content=completion.text,
        tool_calls=[
            SimpleNamespace(
                id=call.get("id", ""), type="function",
                function=SimpleNamespace(
                    name=(call.get("function") or {}).get("name", ""),
                    arguments=(call.get("function") or {}).get("arguments", "{}"),
                ),
            )
            for call in completion.tool_calls
        ] or None,
        reasoning_details=reasoning_details or None,
    )
    usage = completion.usage or {}
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=completion.finish_reason)],
        usage=SimpleNamespace(
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            completion_tokens_details=SimpleNamespace(
                reasoning_tokens=usage.get("reasoning_tokens", 0),
            ),
        ),
        model=route.wire_model or route.model,
    )


def _filter_rejected_thinking(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop signatures a provider already rejected; only the outgoing copy changes."""
    memory = _signature_memory()
    filtered: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            filtered.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            filtered.append(message)
            continue
        blocks = memory.filter_for_request(content)
        if not blocks:
            filtered.append({**message, "content": [{"type": "text", "text": "(empty)"}]})
        else:
            filtered.append({**message, "content": blocks})
    return filtered


def _request_details(route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any]) -> tuple[str, dict[str, str], dict[str, Any]]:
    used_files = False
    if route.api_mode == "anthropic_messages":
        url = _messages_endpoint(str(route.base_url or ""))
        requested_betas = kwargs.get("sdk_betas")
        if isinstance(requested_betas, str):
            requested_betas = [requested_betas]
        context_window = route.capabilities.get("context_window")
        eligible_1m = (
            str(route.provider).lower() == "anthropic"
            and type(context_window) is int and context_window >= 1_000_000
        )
        from atlas.models.anthropic_wire import build_headers

        headers = build_headers(
            api_key=route.key,
            base_url=route.base_url,
            provider=route.provider,
            model=route.wire_model or route.model,
            is_oauth=bool(route.key and str(route.key).startswith("sk-ant-oat")),
            # Preserve the existing contract: the 1M beta is only declared when the
            # kernel explicitly requested it for a qualifying model.
            supports_1m=bool(
                eligible_1m and isinstance(requested_betas, (list, tuple, set, frozenset))
                and _CONTEXT_1M_BETA in requested_betas
            ),
            betas=requested_betas if isinstance(requested_betas, (list, tuple, set, frozenset)) else (),
            stream=bool(kwargs.get("stream", False)),
        )
        payload = _anthropic_payload(route, messages, kwargs)
        # A provider-rejected signature must never be replayed, but only the wire copy is filtered.
        payload["messages"] = _filter_rejected_thinking(payload.get("messages") or [])
        if _foundry_endpoint(route.base_url, route.provider):
            from atlas.models.cloud_transports.azure_entra import (
                SCOPE_AI_FOUNDRY_DEFAULT,
                apply_foundry_api_version,
                build_entra_headers,
                build_token_provider,
            )

            api_version = str(
                route.capabilities.get("api_version")
                or os.environ.get("AZURE_FOUNDRY_API_VERSION")
                or os.environ.get("AZURE_OPENAI_API_VERSION")
                or ""
            ).strip()
            if api_version:
                url = apply_foundry_api_version(url, api_version)
            if route.key:
                headers.pop("x-api-key", None)
                headers["api-key"] = str(route.key)
            else:
                token = build_token_provider(scope=SCOPE_AI_FOUNDRY_DEFAULT)()
                headers.update(build_entra_headers(token))
        payload, used_files = _apply_files_api(route, payload)
        if used_files:
            from atlas.models.files_api import FILES_API_BETA

            existing_beta = headers.get("anthropic-beta")
            headers["anthropic-beta"] = (
                f"{existing_beta},{FILES_API_BETA}" if existing_beta else FILES_API_BETA
            )
    elif route.api_mode in {"openai", "chat_completions"}:
        url = _endpoint(route.base_url, "chat/completions")
        headers = {"content-type": "application/json"}
        if route.key:
            headers["authorization"] = f"Bearer {route.key}"
        payload = _openai_payload(route, messages, kwargs)
    elif route.api_mode == "codex_responses":
        from atlas.models.codex_responses import build_codex_headers, build_codex_payload

        url = _endpoint(route.base_url, "responses")
        headers = build_codex_headers(
            base_url=route.base_url,
            api_key=route.key,
            stream=bool(kwargs.get("stream", False)),
        )
        payload = build_codex_payload(
            route.wire_model or route.model,
            messages,
            kwargs.get("tools") if route.capabilities.get("supports_tools") is not False else None,
            kwargs,
            provider=route.provider,
            base_url=route.base_url,
        )
        reasoning = kwargs.get("reasoning_config")
        if isinstance(reasoning, dict):
            from atlas.models.reasoning_effort import clamp_reasoning_config, codex_supported_efforts

            # The Responses wire has a narrower ladder than chat completions
            # (minimal is rejected by several models); clamp before shaping.
            clamped = clamp_reasoning_config(
                reasoning, codex_supported_efforts(route.wire_model or route.model),
            )
            if isinstance(clamped, dict) and clamped.get("effort"):
                payload["reasoning"] = {"effort": str(clamped["effort"]), "summary": "auto"}
        if isinstance(kwargs.get("reasoning_config"), dict) and kwargs["reasoning_config"].get("enabled") is False:
            payload.pop("reasoning", None)
    else:
        raise NotImplementedError(f"Atlas direct transport does not support API mode {route.api_mode!r}")
    option_patch = kwargs.get("_atlas_option_map_patch")
    if isinstance(option_patch, dict) and option_patch:
        # Declarative model-config option maps patch the final provider body
        # (restricted-CEL output). Protocol-shaping fields are never overridden.
        from atlas.models.option_map import apply_patch

        structural = {"model", "messages", "input", "contents", "stream"}
        payload = apply_patch(
            payload,
            {key: value for key, value in option_patch.items() if key not in structural},
        )
    extra_headers = kwargs.get("extra_headers")
    if isinstance(extra_headers, dict):
        reserved = {
            "authorization", "x-api-key", "anthropic-version", "anthropic-beta",
            "content-type",
        }
        for key, value in extra_headers.items():
            header = str(key).strip()
            if not header or header.lower() in reserved or value is None:
                continue
            headers[header] = str(value)
    # SUP-G03: carry the run's monotonic capability tags on every provider
    # request.  The value is produced by a closed vocabulary in
    # ``atlas.engine.session_features`` (tags only, never raw tool output); an
    # explicitly configured provider header always wins over this default.
    try:
        from atlas.engine.session_features import current_session_feature_headers

        for header_name, header_value in current_session_feature_headers().items():
            headers.setdefault(header_name, header_value)
    except Exception:  # noqa: BLE001 - attribution must never break a model request
        pass
    return url, headers, payload


# One keep-alive pool per transport configuration. A fresh client per request paid a
# TCP + TLS handshake to the relay on every model step (hundreds of ms each).
_POOLS: dict[tuple[Any, ...], httpx.Client] = {}
_POOL_LAST_USE: dict[tuple[Any, ...], float] = {}
_POOLS_LOCK = threading.Lock()
# Below common server idle limits (nginx 60-75s), so a pooled socket is rarely stale.
_POOL_KEEPALIVE_S = 50.0
# A model relay may reset a socket during TLS setup or close an idle pooled socket.
# Retry only transient transport failures and server errors, with two bounded retries.
_TRANSIENT_MODEL_ERRORS = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError,
    httpx.ReadError, httpx.WriteError, httpx.ReadTimeout, httpx.WriteTimeout,
)
# This is the *transport* layer below the kernel's retry policy: it re-issues a
# request whose socket died before any body arrived. Its delays are generated by
# the one bounded-backoff formula in ``atlas.models.retry_ledger`` instead of a
# private literal tuple, so the process has a single backoff definition.
_MODEL_TRANSPORT_RETRIES = 2
_MODEL_RETRY_DELAYS: tuple[float, ...] = tuple(
    backoff_delay(attempt, base_delay_s=0.25, max_delay_s=1.0)
    for attempt in range(_MODEL_TRANSPORT_RETRIES)
)


def _pool_key(route: RouteSpec, network: ModelNetworkSettings) -> tuple[Any, ...]:
    from atlas.engine.agent.proxy_bypass import loopback_request_kwargs

    base = str(route.base_url or "")
    return (network.enabled, network.proxy_url, network.ca_bundle_path, network.trust_env,
            bool(loopback_request_kwargs(base)))


def _shared_client(route: RouteSpec, network: ModelNetworkSettings) -> tuple[httpx.Client, tuple[Any, ...]]:
    key = _pool_key(route, network)
    with _POOLS_LOCK:
        client = _POOLS.get(key)
        if client is None or client.is_closed:
            limits = httpx.Limits(max_keepalive_connections=20, max_connections=100,
                                  keepalive_expiry=_POOL_KEEPALIVE_S)
            if network.enabled:
                client = build_model_httpx_client(network, base_url=str(route.base_url or ""),
                                                  async_mode=False)
            else:
                from atlas.engine.agent.proxy_bypass import loopback_request_kwargs
                client_kwargs = loopback_request_kwargs(str(route.base_url or ""))
                # loopback_request_kwargs already pins trust_env=False for a
                # loopback endpoint; a host/system proxy cannot reach 127.0.0.1,
                # so network.trust_env must not re-enable env proxies there.
                if network.trust_env is not None and "trust_env" not in client_kwargs:
                    client_kwargs["trust_env"] = network.trust_env
                client = httpx.Client(limits=limits, **client_kwargs)
            _POOLS[key] = client
    return client, key


class _PooledClient:
    """Per-request view of a shared pool: carries the timeout, never closes the pool."""

    def __init__(
        self, route: RouteSpec, network: ModelNetworkSettings, timeout: Any,
        *, allow_retries: bool = True, retry_allowed: Callable[[], bool] | None = None,
    ) -> None:
        self._route = route
        self._network = network
        self._client, self._key = _shared_client(route, network)
        self._timeout = timeout
        self._allow_retries = bool(allow_retries)
        self._retry_allowed = retry_allowed

    def _rebuild_after_stale_socket(self) -> None:
        """Evict a failed keep-alive pool before retrying the request."""
        with _POOLS_LOCK:
            stale = _POOLS.get(self._key)
            if stale is self._client:
                _POOLS.pop(self._key, None)
                try:
                    stale.close()
                except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                    pass
        self._client, self._key = _shared_client(self._route, self._network)

    def _can_retry(self) -> bool:
        return self._allow_retries and (
            self._retry_allowed is None or self._retry_allowed()
        )

    def __enter__(self) -> "_PooledClient":
        # Evict sockets a NAT/VPN silently killed before spending a billed request
        # on one. Cheap non-blocking MSG_PEEK; the failure retry below stays as the
        # backstop for a connection that dies between this sweep and the send.
        from atlas.models.dead_conn_sweep import pre_sweep

        pre_sweep(self._client)
        return self

    def __exit__(self, *exc: Any) -> bool:
        _POOL_LAST_USE[self._key] = time.monotonic()
        return False

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        kwargs.setdefault("timeout", self._timeout)
        retry_delays = _MODEL_RETRY_DELAYS if self._allow_retries else ()
        for attempt in range(len(retry_delays) + 1):
            try:
                response = self._client.post(url, **kwargs)
            except _TRANSIENT_MODEL_ERRORS:
                if attempt == len(retry_delays):
                    raise
                self._rebuild_after_stale_socket()
            else:
                if response.status_code < 500 or attempt == len(retry_delays):
                    return response
                response.close()
            time.sleep(retry_delays[attempt])
        raise AssertionError("unreachable")

    def open_stream(self, url: str, **kwargs: Any) -> httpx.Response:
        request = self._client.build_request("POST", url, timeout=self._timeout, **kwargs)
        response: httpx.Response | None = None
        for attempt in range(len(_MODEL_RETRY_DELAYS) + 1):
            try:
                response = self._client.send(request, stream=True)
            except _TRANSIENT_MODEL_ERRORS:
                if attempt == len(_MODEL_RETRY_DELAYS) or not self._can_retry():
                    raise
                self._rebuild_after_stale_socket()
            else:
                if (response.status_code < 500 or attempt == len(_MODEL_RETRY_DELAYS)
                        or not self._can_retry()):
                    break
                response.read()
                response.close()
            time.sleep(_MODEL_RETRY_DELAYS[attempt])
            request = self._client.build_request("POST", url, timeout=self._timeout, **kwargs)
        assert response is not None
        if response.is_error:
            # Read the body so error classification (context length, quota...) sees it,
            # but never let a slow/hostile error stream block the attempt: 64 KiB / 10 s.
            from atlas.models.aux_executor import bounded_read

            bounded_read(response)
            response.close()
            response.raise_for_status()
        return response


class _ManagedBlockingStream:
    """Blocking iterator with an abort handle safe to call during ``next()``."""

    def __init__(self, iterator: Any) -> None:
        self._iterator = iterator
        self._lock = threading.Lock()
        self._response: httpx.Response | None = None
        self._advancing = False
        self._closed = False

    def __iter__(self) -> "_ManagedBlockingStream":
        return self

    def __next__(self) -> Any:
        with self._lock:
            if self._closed:
                raise StopIteration
            self._advancing = True
        try:
            return next(self._iterator)
        finally:
            with self._lock:
                self._advancing = False

    def _set_response(self, response: httpx.Response | None) -> None:
        with self._lock:
            self._response = response
            should_close = self._closed and response is not None
        if should_close:
            response.close()

    def abort(self) -> None:
        """Close the active response from another thread without touching next()."""
        with self._lock:
            self._closed = True
            response = self._response
        if response is not None:
            response.close()

    def retry_allowed(self) -> bool:
        """Let an in-flight blocking transport observe cancellation before retrying."""
        with self._lock:
            return not self._closed

    def close(self) -> None:
        """Abort the response and close an idle generator."""
        self.abort()
        with self._lock:
            advancing = self._advancing
        if not advancing:
            self._iterator.close()


def _client(
    route: RouteSpec, network: ModelNetworkSettings, timeout: Any,
    *, allow_retries: bool = True, retry_allowed: Callable[[], bool] | None = None,
) -> _PooledClient:
    return _PooledClient(
        route, network, timeout, allow_retries=allow_retries,
        retry_allowed=retry_allowed,
    )


def prewarm(route: RouteSpec) -> None:
    """Open the pooled TLS connection ahead of the first model request of a run.

    Skipped when the pool was used within its keep-alive window (a live socket is
    already there). Errors are ignored: the real request reports them.
    """
    if route.api_mode not in {"openai", "chat_completions", "anthropic_messages"} or not route.base_url:
        return
    network = ModelNetworkSettings(proxy_url=route.network_proxy_url,
                                   ca_bundle_path=route.network_ca_bundle_path,
                                   trust_env=route.network_trust_env)
    key = _pool_key(route, network)
    if time.monotonic() - _POOL_LAST_USE.get(key, -1e9) < _POOL_KEEPALIVE_S - 5:
        return
    try:
        client, key = _shared_client(route, network)
        client.head(str(route.base_url), timeout=httpx.Timeout(10.0))
        _POOL_LAST_USE[key] = time.monotonic()
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        pass


def _post_completion_queued(route: RouteSpec, messages: list[dict[str, Any]],
                            kwargs: dict[str, Any], network: ModelNetworkSettings,
                            semaphore: threading.BoundedSemaphore,
                            allow_transport_retries: bool = True) -> dict[str, Any]:
    semaphore.acquire()
    try:
        return _post_completion(
            route, messages, kwargs, network,
            allow_transport_retries=allow_transport_retries,
        )
    finally:
        semaphore.release()


def _commit_credential(route: RouteSpec) -> None:
    """Record the chosen entry only when the request actually goes out.

    ``resolve`` uses ``choose`` on strategy-aware pools (peek without counting);
    this is the matching commit. Base pools expose ``select``-only and already
    counted at resolve time, so the absence of ``commit`` is a no-op.
    """
    pool = getattr(route, "credential_pool", None)
    if pool is None or not route.key:
        return
    commit = getattr(pool, "commit", None)
    if not callable(commit):
        return
    resolve_id = getattr(pool, "entry_id_for_api_key", None)
    entry_id = resolve_id(route.key) if callable(resolve_id) else None
    if not entry_id:
        return
    try:
        commit(entry_id, model=route.wire_model or route.model)
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        pass


def _route_identity(route: RouteSpec) -> str:
    try:
        host = (urlsplit(str(route.base_url or "")).hostname or "").lower()
    except ValueError:
        host = ""
    return f"{route.provider or ''}:{host}"


def _aux_executor():
    global _AUX_EXECUTOR
    if _AUX_EXECUTOR is None:
        from atlas.models.aux_executor import AuxAttemptExecutor

        _AUX_EXECUTOR = AuxAttemptExecutor()
    return _AUX_EXECUTOR


def _learn_failed_request(
    route: RouteSpec, payload: dict[str, Any], kwargs: dict[str, Any], error_text: str,
) -> dict[str, Any]:
    """Record a 400 verdict and return the payload adjustments worth one resend."""
    adjustments: dict[str, Any] = {}
    model = route.wire_model or route.model
    if route.api_mode == "anthropic_messages":
        if "signature" in error_text.lower():
            blocks = [
                block
                for message in payload.get("messages") or []
                if isinstance(message, dict) and isinstance(message.get("content"), list)
                for block in message["content"]
            ]
            if _signature_memory().note_rejection(blocks):
                adjustments["messages"] = _filter_rejected_thinking(payload.get("messages") or [])
        return adjustments
    learned = _rejected_carrier_memory().note_rejection(
        route.provider, route.base_url, model, error_text,
        sent_messages=payload.get("messages"),
    )
    if learned:
        adjustments["messages"] = _rejected_carrier_memory().filter_messages(
            payload.get("messages") or [], route.provider, route.base_url, model,
        )
    executor = _aux_executor()
    observed = executor.observe_failure(
        _route_identity(route), model,
        text=error_text,
        reasoning=kwargs.get("reasoning_config"),
        response_format=payload.get("response_format"),
    )
    if observed:
        adjustments.update(observed)
    if route.api_mode in {"openai", "chat_completions", "codex_responses"}:
        from atlas.engine.agent.message_sanitization import (
            looks_like_image_content_rejection,
            strip_images_from_messages,
        )

        if looks_like_image_content_rejection(400, error_text):
            base_messages = adjustments.get("messages") or payload.get("messages") or []
            stripped = strip_images_from_messages(base_messages)
            if stripped != base_messages:
                adjustments["messages"] = stripped
        tools = payload.get("tools")
        if isinstance(tools, list) and tools:
            from atlas.engine.tools.schema_sanitizer import sanitize_after_rejection

            sanitized, report = sanitize_after_rejection(tools, 400, error_text)
            if report.get("changed") and sanitized is not tools:
                adjustments["tools"] = sanitized
    return adjustments


def _post_with_recovery(
    client: "_PooledClient", url: str, headers: dict[str, str],
    payload: dict[str, Any], route: RouteSpec, kwargs: dict[str, Any] | None = None,
    *, allow_retries: bool = True,
) -> tuple[httpx.Response, dict[str, Any]]:
    """POST with the bounded recovery ladder: 429 same-credential wait, 400 learning.

    The provider owns the 429 wait up to a small cap; a longer cooldown is left
    to credential rotation instead of idling the request. A 400 is read through
    the 64 KiB/10 s bound, the rejection is remembered, and exactly one resend
    carries the learned carrier/schema/format adjustment.
    """
    from atlas.models.aux_executor import retry_after_from_response

    kwargs = kwargs or {}
    response = client.post(url, headers=headers, json=payload)
    if response.status_code == 429 and allow_retries:
        executor = _aux_executor()
        for _attempt in range(2):
            wait = retry_after_from_response(response)
            if wait is None or wait > executor.retry_after_cap:
                break
            response.close()
            executor._sleep(wait)
            response = client.post(url, headers=headers, json=payload)
    if response.status_code == 400:
        error_text = _aux_executor().body_text(response)
        adjustments = _learn_failed_request(route, payload, kwargs, error_text)
        if adjustments and allow_retries:
            response.close()
            payload = {**payload, **adjustments}
            if "drop_response_format" in adjustments:
                payload.pop("response_format", None)
            if "reasoning" in adjustments and isinstance(adjustments["reasoning"], dict):
                from atlas.models.reasoning_effort import requested_effort

                effort = requested_effort(adjustments["reasoning"])
                if effort:
                    payload["reasoning_effort"] = effort
            response = client.post(url, headers=headers, json=payload)
    return response, payload


def _numeric_timeout(value: Any, default: float = 120.0) -> float:
    """Read timeout for the sync cloud transports from an httpx.Timeout or a number."""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    read = getattr(value, "read", None)
    if isinstance(read, (int, float)) and not isinstance(read, bool):
        return float(read)
    return default


def _bedrock_region(route: RouteSpec) -> str:
    host = ""
    try:
        host = urlsplit(str(route.base_url or "")).hostname or ""
    except ValueError:
        pass
    if host.startswith("bedrock-runtime.") and host.endswith(".amazonaws.com"):
        return host[len("bedrock-runtime."):-len(".amazonaws.com")] or "us-east-1"
    return (
        os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    ).strip()


def _bedrock_endpoint(route: RouteSpec, model: str) -> str | None:
    base = str(route.base_url or "").rstrip("/")
    if not base:
        return None
    try:
        host = urlsplit(base).hostname or ""
    except ValueError:
        host = ""
    if host.startswith("bedrock-runtime.") and host.endswith(".amazonaws.com"):
        return None  # canonical region endpoint; the transport builds it from region
    return f"{base}/model/{quote(str(model), safe='.-_')}/converse"


def _bedrock_complete(
    route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any],
) -> dict[str, Any]:
    from atlas.models.cloud_transports.bedrock_converse import (
        build_converse_request,
        send_converse,
    )

    model = route.wire_model or route.model
    region = _bedrock_region(route)
    request = build_converse_request(
        model, messages,
        tools=kwargs.get("tools") if route.capabilities.get("supports_tools") is not False else None,
        temperature=kwargs.get("temperature"),
        top_p=kwargs.get("top_p"),
        max_tokens=kwargs.get("max_tokens", kwargs.get("max_output_tokens")),
        stop_sequences=kwargs.get("stop"),
        reasoning=kwargs.get("reasoning_config"),
        prompt_cache=kwargs.get("prompt_cache", True),
        region=region,
    )
    completion = send_converse(
        request,
        endpoint=_bedrock_endpoint(route, model),
        timeout=_numeric_timeout(kwargs.get("timeout")),
    )
    return completion.openai_response(model=model)


def _gemini_auth(route: RouteSpec) -> tuple[str | None, Callable[[], str] | None]:
    """``(api_key, token_provider)`` for the native Gemini transport."""
    provider = (route.provider or "").strip().lower()
    base = str(route.base_url or "").lower()
    if provider in {"vertex", "vertex-ai", "google-vertex"} or "aiplatform.googleapis.com" in base:
        from atlas.models.cloud_transports.vertex_auth import VertexAuth

        auth = VertexAuth.from_env()
        return None, auth.get_token
    return route.key, None


def _gemini_complete(
    route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any],
) -> dict[str, Any]:
    from atlas.models.cloud_transports import gemini_long_decode as long_decode_mod
    from atlas.models.cloud_transports.gemini_native import (
        build_generate_content_payload,
        parse_generate_content_response,
        send_generate_content,
    )
    from atlas.models.reasoning_effort import gemini_thinking_config

    model = route.wire_model or route.model
    reasoning = kwargs.get("reasoning_config")
    thinking = gemini_thinking_config(model, reasoning)
    budget = long_decode_mod.long_decode_max_output_tokens(model, reasoning)
    max_tokens = budget or kwargs.get("max_tokens", kwargs.get("max_output_tokens"))
    payload = build_generate_content_payload(
        model, messages,
        kwargs.get("tools") if route.capabilities.get("supports_tools") is not False else None,
        kwargs={**kwargs, "max_tokens": max_tokens, "thinking_config": thinking},
    )
    option_patch = kwargs.get("_atlas_option_map_patch")
    if isinstance(option_patch, dict) and option_patch:
        from atlas.models.option_map import apply_patch

        structural = {"model", "contents", "stream"}
        payload = apply_patch(
            payload,
            {key: value for key, value in option_patch.items() if key not in structural},
        )
    api_key, token_provider = _gemini_auth(route)
    timeout = _numeric_timeout(kwargs.get("timeout"))

    def send(body: dict[str, Any], *, stream: bool = False, timeout: float | None = None) -> Any:
        if stream:
            return iter(())
        return send_generate_content(
            route.base_url, model, body, api_key=api_key,
            token_provider=token_provider, timeout=timeout or timeout_value,
        )

    timeout_value = timeout
    if budget and long_decode_mod.long_decode_hops(budget) > 1:
        result = long_decode_mod.long_decode(
            send, payload, model=model, timeout=timeout,
        )
        data = result.payload
    else:
        data = send_generate_content(
            route.base_url, model, payload, api_key=api_key,
            token_provider=token_provider, timeout=timeout,
        )
    completion = parse_generate_content_response(data)
    return completion.openai_response(model=model)


def _provider_tool_events_from_anthropic_blocks(
    blocks: list[dict[str, Any]], *, provider: str | None,
) -> list[dict[str, Any]]:
    """Build ordered provider-round events from complete Messages content blocks.

    A GLM result block often omits ``name``; the call id pairing recovers it so
    the card keeps the named title (``analyze_image`` / ``webReader``) instead of
    falling back to a generic block type.
    """
    events: list[dict[str, Any]] = []
    call_names: dict[str, str] = {}
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or "")
        if block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES:
            block_id = str(block.get("id") or "")
            if block_id:
                call_names[block_id] = canonical_provider_tool_name(
                    block.get("name"), block_type,
                )
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or "")
        if block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES:
            arguments = block.get("partial_json")
            if arguments in (None, ""):
                arguments = json.dumps(block.get("input") or {}, ensure_ascii=False)
            events.append({
                "event": "started",
                "id": str(block.get("id") or ""),
                "name": canonical_provider_tool_name(block.get("name"), block_type),
                "arguments": arguments,
                "provider": provider,
                "block_type": block_type,
            })
        elif block_type in PROVIDER_TOOL_RESULT_BLOCK_TYPES or block.get("tool_use_id"):
            result = block.get("content") if "content" in block else block
            is_error = (
                str(result.get("type") or "").endswith("_error")
                if isinstance(result, dict) else False
            )
            tool_use_id = str(block.get("tool_use_id") or block.get("id") or "")
            name = call_names.get(tool_use_id) or canonical_provider_tool_name(
                block.get("name"), block_type,
            )
            events.append({
                "event": "result",
                "id": tool_use_id,
                "name": name,
                "result": result,
                "is_error": is_error,
                "provider": provider,
                "block_type": block_type,
            })
    return events


def _post_completion(
    route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any],
    network: ModelNetworkSettings, *, allow_transport_retries: bool = True,
) -> dict[str, Any]:
    if route.api_mode == "bedrock_converse":
        return _bedrock_complete(route, messages, kwargs)
    if route.api_mode == "gemini_native":
        return _gemini_complete(route, messages, kwargs)
    timeout = kwargs.get("timeout") or httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=10.0)
    url, headers, payload = _request_details(route, messages, {**kwargs, "stream": False})
    with _client(route, network, timeout, allow_retries=allow_transport_retries) as client:
        _commit_credential(route)
        response, payload = _post_with_recovery(
            client, url, headers, payload, route, kwargs,
            allow_retries=allow_transport_retries,
        )
        response.raise_for_status()
        if route.api_mode == "codex_responses":
            data = _codex_response(route, response.json())
        elif route.api_mode == "anthropic_messages" and "text/event-stream" in response.headers.get("content-type", ""):
            from types import SimpleNamespace

            blocks: dict[int, dict[str, Any]] = {}
            reasoning_blocks: dict[int, dict[str, Any]] = {}
            input_tokens = output_tokens = cache_read = cache_creation = 0
            for line in response.iter_lines():
                if not line.startswith("data: ") or line[6:] == "[DONE]":
                    continue
                try:
                    event = json.loads(line[6:])
                except ValueError:
                    continue
                business_error = _business_error(event, response.headers)
                if event.get("type") == "error" or business_error is not None:
                    raise business_error or ModelGatewayBusinessError(
                        str((event.get("error") or {}).get("message")
                            if isinstance(event.get("error"), dict) else event.get("error") or event),
                        retry_after=response.headers.get("retry-after"),
                        request_id=(response.headers.get("x-request-id")
                                    or response.headers.get("request-id")),
                    )
                kind = event.get("type")
                if kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    block = blocks.setdefault(int(event.get("index", 0)), {})
                    if delta.get("type") == "text_delta":
                        block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
                    elif delta.get("type") == "thinking_delta":
                        block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
                    elif delta.get("type") == "signature_delta":
                        block["signature"] = str(block.get("signature") or "") + str(delta.get("signature") or "")
                    elif delta.get("type") == "input_json_delta":
                        block["partial_json"] = str(block.get("partial_json") or "") + str(delta.get("partial_json") or "")
                elif kind == "content_block_start":
                    index = int(event.get("index", 0))
                    block = dict(event.get("content_block") or {})
                    blocks[index] = block
                    if block.get("type") == "thinking":
                        reasoning_blocks[index] = {
                            "type": "thinking", "thinking": str(block.get("thinking") or ""),
                            "signature": str(block.get("signature") or ""),
                        }
                elif kind == "message_start":
                    usage = ((event.get("message") or {}).get("usage") or {})
                    input_tokens = int(usage.get("input_tokens") or 0)
                    cache_read = int(usage.get("cache_read_input_tokens") or 0)
                    cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
                elif kind == "message_delta":
                    output_tokens = int((event.get("usage") or {}).get("output_tokens") or 0)
            visible_blocks = suppress_provider_rendered_text(list(blocks.values()))
            text = "".join(str(block.get("text") or "") for block in visible_blocks
                           if block.get("type") == "text")
            tool_calls = []
            reasoning = []
            for block in visible_blocks:
                if block.get("type") == "tool_use":
                    raw_args = block.get("partial_json") or json.dumps(block.get("input") or {})
                    tool_calls.append(SimpleNamespace(
                        id=str(block.get("id") or ""), type="function",
                        name=str(block.get("name") or ""), arguments=str(raw_args),
                        function=SimpleNamespace(name=str(block.get("name") or ""), arguments=str(raw_args)),
                    ))
                elif block.get("type") == "thinking":
                    reasoning.append({key: block[key] for key in ("type", "thinking", "signature") if key in block})
            provider_tool_events = _provider_tool_events_from_anthropic_blocks(
                visible_blocks, provider=route.provider,
            )
            data = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(
                    content=text, tool_calls=tool_calls or None,
                    reasoning_details=reasoning or None,
                    provider_tool_events=provider_tool_events or None,
                ), finish_reason=None)],
                usage=SimpleNamespace(prompt_tokens=input_tokens, completion_tokens=output_tokens,
                                      total_tokens=input_tokens + output_tokens,
                                      cache_read_input_tokens=cache_read,
                                      cache_creation_input_tokens=cache_creation),
            )
        else:
            data = response.json()
        if isinstance(data, dict):
            business_error = _business_error(data, response.headers)
            if business_error is not None:
                raise business_error
    if route.api_mode == "anthropic_messages" and isinstance(data, dict) and "content" in data:
        from types import SimpleNamespace

        blocks = suppress_provider_rendered_text(
            [block for block in data.get("content", []) if isinstance(block, dict)]
        )
        text = "".join(str(block.get("text") or "") for block in blocks if block.get("type") == "text")
        tool_calls = [SimpleNamespace(
            id=str(block.get("id") or ""), type="function",
            function=SimpleNamespace(name=str(block.get("name") or ""),
                                     arguments=json.dumps(block.get("input") or {}, ensure_ascii=False)),
        ) for block in blocks if block.get("type") == "tool_use"]
        reasoning_details = [
            {"type": "thinking", "thinking": str(block.get("thinking") or ""),
             "signature": str(block.get("signature") or "")}
            for block in blocks if block.get("type") == "thinking"
        ]
        provider_tool_events = _provider_tool_events_from_anthropic_blocks(
            blocks, provider=route.provider,
        )
        message = SimpleNamespace(content=text, tool_calls=tool_calls or None,
                                  reasoning_details=reasoning_details or None,
                                  provider_tool_events=provider_tool_events or None)
        usage = data.get("usage") or {}
        usage_obj = SimpleNamespace(
            prompt_tokens=usage.get("input_tokens"), completion_tokens=usage.get("output_tokens"),
            total_tokens=(int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)),
            cache_read_input_tokens=usage.get("cache_read_input_tokens"),
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens"),
        )
        data = SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=data.get("stop_reason"))],
            usage=usage_obj,
        )
    return data


def _dump_payload(payload: dict[str, Any]) -> None:
    """ATLAS_DUMP_MODEL_PAYLOAD=<dir>: keep each conversation request body (no headers, so
    no key) for diagnosing prompt-cache misses by diffing consecutive requests. Off by default."""
    import os

    target = os.environ.get("ATLAS_DUMP_MODEL_PAYLOAD")
    if not target:
        return
    try:
        from pathlib import Path

        folder = Path(target)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.json"
        (folder / name).write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str),
                                   encoding="utf-8")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        pass


def _synthetic_stream(data: Any):
    """Emit one non-stream result as the kernel's OpenAI chunk sequence."""
    choices = data.get("choices") if isinstance(data, dict) else getattr(data, "choices", None)
    first = choices[0] if choices else None
    message = (first.get("message") if isinstance(first, dict) else getattr(first, "message", None)) or {}
    text = (message.get("content") if isinstance(message, dict) else getattr(message, "content", None)) or ""
    if isinstance(text, list):
        text = "".join(str(part.get("text") or "") for part in text if isinstance(part, dict))
    if text:
        yield {"choices": [{"delta": {"content": str(text)}, "finish_reason": None}]}
    provider_tool_events = (
        message.get("provider_tool_events") if isinstance(message, dict)
        else getattr(message, "provider_tool_events", None)
    )
    if isinstance(provider_tool_events, list) and provider_tool_events:
        yield {"provider_tool_events": provider_tool_events}
    tool_calls = message.get("tool_calls") if isinstance(message, dict) else getattr(message, "tool_calls", None)
    for index, call in enumerate(tool_calls or []):
        function = call.get("function") if isinstance(call, dict) else getattr(call, "function", None)
        name = function.get("name") if isinstance(function, dict) else getattr(function, "name", "")
        arguments = function.get("arguments") if isinstance(function, dict) else getattr(function, "arguments", "{}")
        call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", "")
        yield {"choices": [{"delta": {"tool_calls": [{
            "index": index, "id": call_id, "type": "function",
            "function": {"name": name or "", "arguments": arguments or "{}"},
        }]}, "finish_reason": None}]}
    usage = data.get("usage") if isinstance(data, dict) else getattr(data, "usage", None)
    finish_reason = first.get("finish_reason") if isinstance(first, dict) else getattr(first, "finish_reason", "stop")
    yield {
        "choices": [{"delta": {}, "finish_reason": finish_reason or "stop"}],
        "usage": usage if isinstance(usage, dict) else {
            key: getattr(usage, key, None)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if usage is not None
        },
    }


def _stream_completion(
    route: RouteSpec, messages: list[dict[str, Any]], kwargs: dict[str, Any],
    network: ModelNetworkSettings, *, allow_transport_retries: bool = True,
    on_response: Callable[[httpx.Response | None], None] | None = None,
    retry_allowed: Callable[[], bool] | None = None,
):
    # Native Converse / Gemini transports return one complete result; emit it as
    # the two-chunk OpenAI stream shape the kernel already consumes. The wire
    # call itself is real (and Gemini long-decode still runs its multi-hop loop).
    if route.api_mode in {"bedrock_converse", "gemini_native"}:
        plain = {key: value for key, value in kwargs.items() if key != "stream"}
        data = (
            _bedrock_complete(route, messages, plain)
            if route.api_mode == "bedrock_converse"
            else _gemini_complete(route, messages, plain)
        )
        yield from _synthetic_stream(data)
        return
    # read is only a backstop for a socket that went silent; the kernel's stream watchdog
    # (first-chunk / idle limits) gives up and retries well before it.
    timeout = kwargs.get("timeout") or httpx.Timeout(connect=15.0, read=300.0, write=30.0, pool=10.0)
    url, headers, payload = _request_details(route, messages, {**kwargs, "stream": True})
    if route.api_mode == "anthropic_messages":
        payload["stream"] = True
    _dump_payload(payload)
    with _client(
        route, network, timeout, allow_retries=allow_transport_retries,
        retry_allowed=retry_allowed,
    ) as client:
        _commit_credential(route)
        response = client.open_stream(url, headers=headers, json=payload)
        if on_response is not None:
            on_response(response)
        try:
            if route.api_mode == "anthropic_messages":
                tool_indexes: dict[int, int] = {}
                next_tool_index = 0
                anthropic_reasoning_blocks: dict[int, dict[str, Any]] = {}
                # Provider-executed builtin tools (server_tool_use /
                # web_search_tool_result) never enter the local tool index:
                # they are surfaced as ordered provider-round events instead.
                provider_tool_blocks: dict[int, dict[str, Any]] = {}
                provider_tool_names: dict[str, str] = {}
                # Stream-path dedup: text frames that may be the provider's
                # rendered copy of a builtin tool round stay buffered until the
                # round event confirms or clears them.
                stream_deduper = ProviderStreamDeduper(provider=str(route.provider or ""))
                text_block_indexes: set[int] = set()
                input_tokens = 0
                cache_read = cache_creation = 0
                for raw in response.iter_lines():
                    if not raw.startswith("data: "):
                        continue
                    event = raw[6:]
                    if event == "[DONE]":
                        break
                    try:
                        item = json.loads(event)
                    except ValueError:
                        continue
                    business_error = _business_error(item, response.headers)
                    if item.get("type") == "error" or business_error is not None:
                        raise business_error or ModelGatewayBusinessError(
                            str((item.get("error") or {}).get("message")
                                if isinstance(item.get("error"), dict) else item.get("error") or item),
                            retry_after=response.headers.get("retry-after"),
                            request_id=(response.headers.get("x-request-id")
                                        or response.headers.get("request-id")),
                        )
                    kind = item.get("type")
                    if kind == "message_start":
                        usage = (item.get("message") or {}).get("usage", {})
                        input_tokens = int(usage.get("input_tokens") or 0)
                        cache_read = int(usage.get("cache_read_input_tokens") or 0)
                        cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
                    elif kind == "content_block_start":
                        block = item.get("content_block") or {}
                        block_index = int(item.get("index", 0))
                        block_type = str(block.get("type") or "")
                        if block_type == "text":
                            text_block_indexes.add(block_index)
                        if block_type == "thinking":
                            anthropic_reasoning_blocks[block_index] = {
                                "type": "thinking", "thinking": str(block.get("thinking") or ""),
                                "signature": str(block.get("signature") or ""),
                            }
                        if block_type in PROVIDER_TOOL_CALL_BLOCK_TYPES:
                            tool_name = canonical_provider_tool_name(
                                block.get("name"), block_type,
                            )
                            provider_tool_blocks[block_index] = {
                                "id": str(block.get("id") or ""),
                                "name": tool_name,
                                "arguments": "",
                            }
                            provider_tool_names[str(block.get("id") or "")] = tool_name
                            provider_event = {
                                "event": "scheduled",
                                "id": str(block.get("id") or ""),
                                "name": tool_name,
                                "provider": route.provider,
                                "block_type": block_type,
                            }
                            text_pieces, _ = stream_deduper.observe_provider_event(provider_event)
                            for piece in text_pieces:
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                            yield {"provider_tool_events": [provider_event]}
                        elif (block_type in PROVIDER_TOOL_RESULT_BLOCK_TYPES
                              or block.get("tool_use_id")):
                            result = block.get("content") if "content" in block else block
                            result_id = str(block.get("tool_use_id") or block.get("id") or "")
                            provider_event = {
                                "event": "result",
                                "id": result_id,
                                "name": provider_tool_names.get(result_id) or canonical_provider_tool_name(
                                    block.get("name"), block_type,
                                ),
                                "result": result,
                                "is_error": (
                                    str((result or {}).get("type") if isinstance(result, dict) else "")
                                    .endswith("_error")
                                ),
                                "provider": route.provider,
                                "block_type": block_type,
                            }
                            text_pieces, _ = stream_deduper.observe_provider_event(provider_event)
                            for piece in text_pieces:
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                            yield {"provider_tool_events": [provider_event]}
                        if (block_type not in PROVIDER_TOOL_CALL_BLOCK_TYPES
                                and block_type not in PROVIDER_TOOL_RESULT_BLOCK_TYPES
                                and block_type != "text"
                                and not block.get("tool_use_id")):
                            # A regular/local block proves the held text was not
                            # a provider-rendered tool copy.
                            for piece in stream_deduper.release_unconfirmed():
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                        if block_type == "tool_use":
                            idx = next_tool_index
                            next_tool_index += 1
                            tool_indexes[int(item.get("index", idx))] = idx
                            yield {"choices": [{"delta": {"tool_calls": [{"index": idx, "id": block.get("id"), "function": {"name": block.get("name"), "arguments": ""}}]}, "finish_reason": None}]}
                    elif kind == "content_block_delta":
                        delta = item.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            for piece in stream_deduper.push_text(delta.get("text", "")):
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                            shaped = {}
                        elif delta.get("type") == "thinking_delta":
                            block = anthropic_reasoning_blocks.setdefault(
                                int(item.get("index", 0)), {"type": "thinking", "thinking": "", "signature": ""},
                            )
                            piece = str(delta.get("thinking") or "")
                            block["thinking"] += piece
                            shaped = {"reasoning_content": piece}
                        elif delta.get("type") == "signature_delta":
                            block = anthropic_reasoning_blocks.setdefault(
                                int(item.get("index", 0)), {"type": "thinking", "thinking": "", "signature": ""},
                            )
                            block["signature"] += str(delta.get("signature") or "")
                            shaped = {}
                        elif delta.get("type") == "input_json_delta":
                            provider_block = provider_tool_blocks.get(int(item.get("index", -1)))
                            if provider_block is not None:
                                piece = str(delta.get("partial_json") or "")
                                provider_block["arguments"] += piece
                                yield {"provider_tool_events": [{
                                    "event": "delta",
                                    "id": provider_block["id"],
                                    "name": provider_block["name"],
                                    "arguments": piece,
                                    "provider": route.provider,
                                }]}
                                shaped = {}
                            else:
                                idx = tool_indexes.get(int(item.get("index", -1)))
                                shaped = {"tool_calls": [{"index": idx, "function": {"arguments": delta.get("partial_json", "")}}]} if idx is not None else {}
                        else:
                            shaped = {}
                        if shaped:
                            yield {"choices": [{"delta": shaped, "finish_reason": None}]}
                    elif kind == "content_block_stop":
                        stop_index = int(item.get("index", 0))
                        if stop_index in text_block_indexes:
                            text_block_indexes.discard(stop_index)
                            for piece in stream_deduper.text_boundary():
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                        provider_block = provider_tool_blocks.pop(stop_index, None)
                        if provider_block is not None:
                            provider_event = {
                                "event": "started",
                                "id": provider_block["id"],
                                "name": provider_block["name"],
                                "arguments": provider_block.get("arguments") or "{}",
                                "provider": route.provider,
                            }
                            text_pieces, _ = stream_deduper.observe_provider_event(provider_event)
                            for piece in text_pieces:
                                yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
                            yield {"provider_tool_events": [provider_event]}
                    elif kind == "message_delta":
                        usage = item.get("usage") or {}
                        shaped_usage = {
                            "input_tokens": usage.get("input_tokens", input_tokens),
                            "output_tokens": usage.get("output_tokens"),
                            "cache_read_input_tokens": usage.get("cache_read_input_tokens", cache_read),
                            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", cache_creation),
                        }
                        yield {
                            "choices": [{"delta": {
                                "reasoning_details": list(anthropic_reasoning_blocks.values()),
                            }, "finish_reason": item.get("delta", {}).get("stop_reason")}],
                            "usage": shaped_usage,
                        }
                for piece in stream_deduper.finish():
                    yield {"choices": [{"delta": {"content": piece}, "finish_reason": None}]}
            elif route.api_mode == "codex_responses":
                from atlas.models.codex_responses import (
                    codex_issuer,
                    parse_codex_stream_event,
                )

                issuer = codex_issuer(route.base_url, route.provider)
                memory = _codex_reasoning_memory()
                tool_index = 0
                for raw in response.iter_lines():
                    if not raw.startswith("data:"):
                        continue
                    payload_text = raw[5:].lstrip()
                    if payload_text == "[DONE]":
                        break
                    try:
                        item = json.loads(payload_text)
                    except ValueError:
                        continue
                    event = parse_codex_stream_event(item)
                    if event.kind == "text_delta" and event.text:
                        yield {"choices": [{"delta": {"content": event.text}, "finish_reason": None}]}
                    elif event.kind == "item_started":
                        provider_event = provider_tool_event_from_item(
                            event.item, provider=route.provider,
                        )
                        if provider_event is not None:
                            yield {"provider_tool_events": [provider_event]}
                    elif event.kind == "item_done":
                        item_type = str(event.item.get("type") or "")
                        if item_type in {"function_call", "custom_tool_call"}:
                            function = event.item.get("function") if isinstance(
                                event.item.get("function"), dict) else {}
                            name = str(function.get("name") or event.item.get("name") or "")
                            arguments = function.get("arguments") or event.item.get("arguments") or "{}"
                            call_id = str(event.item.get("call_id") or event.item.get("id") or "")
                            yield {"choices": [{"delta": {"tool_calls": [{
                                "index": tool_index, "id": call_id, "type": "function",
                                "function": {"name": name, "arguments": arguments},
                            }]}, "finish_reason": None}]}
                            tool_index += 1
                        elif item_type in {"reasoning", "compaction"}:
                            encrypted = event.item.get("encrypted_content")
                            if isinstance(encrypted, str) and encrypted:
                                memory.remember(issuer, {
                                    "type": item_type, "encrypted_content": encrypted,
                                })
                        else:
                            provider_event = provider_tool_event_from_item(
                                event.item, provider=route.provider,
                            )
                            if provider_event is not None:
                                yield {"provider_tool_events": [provider_event]}
                    elif event.kind in {"completed", "incomplete"}:
                        # A completed Responses payload can list provider tools
                        # that never produced a separate output_item.done frame.
                        output = event.response.get("output") if isinstance(
                            event.response, dict) else None
                        if isinstance(output, list):
                            provider_events = [
                                provider_event
                                for provider_event in (
                                    provider_tool_event_from_item(
                                        output_item, provider=route.provider,
                                    )
                                    for output_item in output
                                )
                                if provider_event is not None
                            ]
                            if provider_events:
                                yield {"provider_tool_events": provider_events}
                        yield {
                            "choices": [{
                                "delta": {},
                                "finish_reason": "length" if event.kind == "incomplete" else "stop",
                            }],
                            "usage": event.usage,
                        }
                    elif event.kind == "failed":
                        raise RuntimeError(f"Responses stream failed: {event.error}")
            else:
                for raw in response.iter_lines():
                    # SSE allows "data:" without the space; some relays send it that way.
                    if not raw.startswith("data:"):
                        continue
                    data = raw[5:].lstrip()
                    if data == "[DONE]":
                        break
                    try:
                        item = json.loads(data)
                    except ValueError:
                        continue
                    business_error = _business_error(item, response.headers)
                    if item.get("type") == "error" or business_error is not None:
                        raise business_error or ModelGatewayBusinessError(
                            str((item.get("error") or {}).get("message")
                                if isinstance(item.get("error"), dict) else item.get("error") or item),
                            retry_after=response.headers.get("retry-after"),
                            request_id=(response.headers.get("x-request-id")
                                        or response.headers.get("request-id")),
                        )
                    yield item
        finally:
            try:
                response.close()
            finally:
                if on_response is not None:
                    on_response(None)
