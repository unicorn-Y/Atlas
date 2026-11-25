"""Provider registry used by the voice router's dependency seam.

The router never constructs a recognizer itself: it resolves the selected
provider from this registry. Production supplies the default SenseVoice
registry; tests override the FastAPI dependency with a fake provider so the
200 path, cancellation and degradation are all verifiable without a model.
"""

from __future__ import annotations

from collections.abc import Iterable

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import (
    ProviderStatus,
    SpeechToTextProvider,
    StreamingSpeechToTextProvider,
)

DEFAULT_PROVIDER_ID = "sensevoice-local"


class ProviderRegistry:
    """Ordered provider roster with one default selection."""

    def __init__(
        self,
        providers: Iterable[SpeechToTextProvider] = (),
        *,
        default_provider: str | None = None,
    ) -> None:
        self._providers: dict[str, SpeechToTextProvider] = {}
        self._streaming_wrappers: dict[str, StreamingSpeechToTextProvider] = {}
        self._default: str | None = None
        for provider in providers:
            self.register(provider)
        if default_provider is not None and default_provider not in self._providers:
            raise ValueError(f"default provider {default_provider!r} is not registered")
        self._default = default_provider or (next(iter(self._providers), None))

    @property
    def default_provider(self) -> str | None:
        return self._default

    def register(self, provider: SpeechToTextProvider) -> None:
        """Add one provider; a duplicate id is a wiring bug, not a silent replace."""
        provider_id = getattr(provider, "id", None)
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise ValueError("provider.id must be a non-empty string")
        if provider_id in self._providers:
            raise ValueError(f"provider {provider_id!r} is already registered")
        self._providers[provider_id] = provider
        if self._default is None:
            self._default = provider_id

    def unregister(self, provider_id: str) -> None:
        removed = self._providers.pop(provider_id, None)
        self._streaming_wrappers.pop(provider_id, None)
        if removed is None:
            return
        if self._default == provider_id:
            self._default = next(iter(self._providers), None)

    def get(self, provider_id: str | None = None) -> SpeechToTextProvider:
        """Resolve an explicit id or the default; unknown ids are a clear 404."""
        selected = provider_id or self._default
        if selected is None:
            raise VoiceError(
                VoiceErrorCode.PROVIDER_UNKNOWN,
                "没有可用的语音识别提供方。",
                status_code=503,
                hint="请确认后端已加载 SenseVoice 提供方。",
            )
        provider = self._providers.get(selected)
        if provider is None:
            raise VoiceError(
                VoiceErrorCode.PROVIDER_UNKNOWN,
                f"未知的语音识别提供方：{selected}。",
                status_code=404,
                hint=f"可用提供方：{', '.join(self._providers) or '无'}。",
            )
        return provider

    def get_streaming(
        self, provider_id: str | None = None
    ) -> StreamingSpeechToTextProvider:
        """Resolve the streaming seam for a provider (identical unknown semantics).

        A provider that implements ``open_stream`` is used directly. A batch-only
        provider is wrapped in :class:`BatchBackedStreamingProvider`, which is
        lazy: it opens a session without loading a model and re-transcribes the
        buffered audio for partials. The wrapper is cached per provider id so
        every connection of one provider shares the same status/adapter.
        """
        provider = self.get(provider_id)
        if callable(getattr(provider, "open_stream", None)):
            return provider  # type: ignore[return-value] - structural match
        selected = provider_id or self._default
        assert selected is not None  # get() already rejected the empty roster
        wrapper = self._streaming_wrappers.get(selected)
        if wrapper is None:
            from atlas.voice.streaming_stt import BatchBackedStreamingProvider

            wrapper = BatchBackedStreamingProvider(provider)
            self._streaming_wrappers[selected] = wrapper
        return wrapper

    @property
    def provider_ids(self) -> list[str]:
        return list(self._providers)

    def statuses(self) -> list[ProviderStatus]:
        """Snapshot every provider; a broken probe is reported, never raised."""
        snapshot: list[ProviderStatus] = []
        for provider_id, provider in self._providers.items():
            try:
                snapshot.append(provider.status())
            except Exception as exc:  # noqa: BLE001 - readiness must stay diagnosable
                snapshot.append(
                    ProviderStatus(
                        provider=provider_id,
                        ready=False,
                        detail=f"状态检查失败：{type(exc).__name__}: {exc}",
                    )
                )
        return snapshot

    async def close(self) -> None:
        """Release every provider; one failure must not strand the rest."""
        failures: list[BaseException] = []
        self._streaming_wrappers.clear()
        for provider in list(self._providers.values()):
            try:
                await provider.close()
            except Exception as exc:  # noqa: BLE001 - shutdown keeps releasing
                failures.append(exc)
        self._providers.clear()
        if failures:
            raise failures[0]


_DEFAULT_REGISTRY: ProviderRegistry | None = None


def get_default_registry() -> ProviderRegistry:
    """Process-wide production registry, created once without loading a model."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        from atlas.voice.sensevoice import SenseVoiceProvider

        registry = ProviderRegistry()
        registry.register(SenseVoiceProvider())
        if registry.default_provider != DEFAULT_PROVIDER_ID:
            raise RuntimeError("default voice provider was not selected")
        _DEFAULT_REGISTRY = registry
    return _DEFAULT_REGISTRY


def reset_default_registry() -> None:
    """Test seam: forget the process-wide registry (does not close providers)."""
    global _DEFAULT_REGISTRY
    _DEFAULT_REGISTRY = None


__all__ = [
    "DEFAULT_PROVIDER_ID",
    "ProviderRegistry",
    "get_default_registry",
    "reset_default_registry",
]
