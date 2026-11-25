"""Provider-neutral speech-to-text contract.

``SpeechToTextProvider`` is the seam the HTTP router depends on: tests inject a
fake recognizer without a model file, and a future cloud provider can implement
the same protocol. Cancellation is explicit because Python threads cannot be
interrupted; a provider checks :class:`Cancellation` around every expensive step.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.wav import WavAudio


@dataclass(frozen=True)
class ProviderStatus:
    """Public readiness facts; filesystem paths stay server-side."""

    provider: str
    ready: bool
    detail: str
    hint: str | None = None
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.provider,
            "ready": self.ready,
            "detail": self.detail,
        }
        if self.hint:
            body["hint"] = self.hint
        if self.model:
            body["model"] = self.model
        return body


@dataclass(frozen=True)
class TranscriptionResult:
    """One successful recognition, independent of the provider that produced it."""

    text: str
    provider: str
    language: str
    audio_seconds: float
    inference_ms: int
    model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "text": self.text,
            "provider": self.provider,
            "language": self.language,
            "audio_seconds": round(self.audio_seconds, 3),
            "inference_ms": self.inference_ms,
        }
        if self.model:
            body["model"] = self.model
        return body


class Cancellation:
    """Cooperative cancellation shared by the router, watcher and provider.

    The router sets it when the client disconnects; providers must call
    :meth:`raise_if_cancelled` before inference, between model stages, and before
    returning a transcript. A cancelled attempt is reported as HTTP 499, not as a
    successful empty transcript.
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._reason = ""

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def cancel(self, reason: str = "") -> None:
        if not self._event.is_set():
            self._reason = reason
        self._event.set()

    async def wait(self) -> None:
        await self._event.wait()

    def raise_if_cancelled(self, message: str = "语音识别已取消。") -> None:
        if self._event.is_set():
            raise VoiceError(VoiceErrorCode.CANCELLED, message, status_code=499)


@runtime_checkable
class SpeechToTextProvider(Protocol):
    """One replaceable recognizer. Instances own their model resources."""

    id: str

    def status(self) -> ProviderStatus:
        """Current readiness; must not raise for a missing model or package."""
        ...

    async def transcribe(
        self,
        audio: WavAudio,
        *,
        language: str,
        cancellation: Cancellation,
    ) -> TranscriptionResult:
        """Recognize one validated recording or raise :class:`VoiceError`."""
        ...

    async def close(self) -> None:
        """Release model resources; safe to call more than once."""
        ...


__all__ = [
    "Cancellation",
    "ProviderStatus",
    "SpeechToTextProvider",
    "TranscriptionResult",
]