"""Provider-neutral speech-to-text contract.

``SpeechToTextProvider`` is the seam the HTTP router depends on: tests inject a
fake recognizer without a model file, and a future cloud provider can implement
the same protocol. Cancellation is explicit because Python threads cannot be
interrupted; a provider checks :class:`Cancellation` around every expensive step.

``StreamingSpeechToTextProvider`` extends the same seam for live microphone
audio: one :class:`StreamingSession` per utterance accepts PCM16 chunks and
publishes ordered :class:`StreamEvent` frames (``partial`` revisions, then one
``final``). The event protocol is deliberately transport-free; ``WS
/api/voice/stream`` serializes :meth:`StreamEvent.to_dict` unchanged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.wav import (
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_MAX_DURATION_SECONDS,
    WavAudio,
)

PARTIAL_EVENT = "partial"
FINAL_EVENT = "final"
STREAM_EVENT_TYPES = frozenset({PARTIAL_EVENT, FINAL_EVENT})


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


@dataclass(frozen=True)
class StreamEvent:
    """One ordered live-transcription frame.

    ``seq`` starts at 0 and increases by one per emitted event (no gaps, shared
    by partial and final frames). ``revision`` counts transcript revisions: the
    first partial is revision 0, every distinct partial transcript increments it,
    and the final event carries the next revision — the authoritative transcript.
    A cancel or a failed final means the last event is a partial; a completed
    utterance always ends with exactly one ``final``.
    """

    type: str
    seq: int
    text: str
    revision: int = 0
    audio_seconds: float = 0.0
    language: str | None = None
    provider: str | None = None
    inference_ms: int | None = None
    reason: str | None = None

    @property
    def is_final(self) -> bool:
        return self.type == FINAL_EVENT

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe wire shape shared by the WebSocket router and tests."""
        body: dict[str, Any] = {
            "type": self.type,
            "seq": int(self.seq),
            "revision": int(self.revision),
            "text": self.text,
            "audio_seconds": round(float(self.audio_seconds), 3),
        }
        # Only the final frame names the recognition context; a partial is a
        # moving transcript and would repeat the same facts on every revision.
        if self.type == FINAL_EVENT:
            if self.language:
                body["language"] = self.language
            if self.provider:
                body["provider"] = self.provider
            if self.inference_ms is not None:
                body["inference_ms"] = int(self.inference_ms)
        if self.reason:
            body["reason"] = self.reason
        return body


@runtime_checkable
class StreamingSession(Protocol):
    """One live utterance. Single-use: ``finish`` or ``cancel`` ends it.

    Contract the router relies on:

    * ``feed`` may be sync or return an awaitable; both are accepted. Empty
      chunks are ignored. Audio after ``finish``/``cancel`` must not be
      recognised.
    * ``next_event`` yields partial events in production order and returning
      ``None`` means the session is over (finished, cancelled or closed);
      callers stop reading. It is the only channel for partials, so a slow
      consumer can never reorder them against the final event.
    * ``finish`` returns the one final :class:`StreamEvent` (or raises
      :class:`VoiceError`); it also publishes that event through
      ``next_event`` so a single sender loop owns wire ordering.
    * after ``cancel`` no further partial may be published and ``finish``
      raises ``VoiceError(cancelled, 499)``. ``close`` releases resources and
      is safe to call more than once.
    """

    def feed(self, chunk: bytes) -> None | Awaitable[None]:
        """Accept one PCM16 chunk (any size); may be async."""
        ...

    def finish(self) -> StreamEvent | Awaitable[StreamEvent]:
        """Finish the utterance and return its single final event."""
        ...

    def cancel(self, reason: str = "") -> None:
        """Stop the background work immediately; no event follows."""
        ...

    async def next_event(self, timeout: float | None = None) -> StreamEvent | None:
        """Next queued event, or ``None`` once the session is over/timeout."""
        ...

    async def close(self) -> None:
        """Cancel any remaining work and release resources."""
        ...


@runtime_checkable
class StreamingSpeechToTextProvider(Protocol):
    """Live counterpart of :class:`SpeechToTextProvider`.

    A batch provider that does not implement this seam is adapted by
    :class:`atlas.voice.registry.ProviderRegistry.get_streaming`; callers never
    construct sessions themselves.
    """

    id: str

    def status(self) -> ProviderStatus:
        """Current readiness; must never load a model just to answer."""
        ...

    def open_stream(
        self,
        *,
        language: str = "auto",
        cancellation: Cancellation | None = None,
        sample_rate: int = 16000,
        provider: str | None = None,
        max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
        max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
    ) -> StreamingSession | Awaitable[StreamingSession]:
        """Open one utterance; may be sync or async. ``provider`` is advisory."""
        ...


__all__ = [
    "Cancellation",
    "FINAL_EVENT",
    "PARTIAL_EVENT",
    "ProviderStatus",
    "STREAM_EVENT_TYPES",
    "SpeechToTextProvider",
    "StreamEvent",
    "StreamingSession",
    "StreamingSpeechToTextProvider",
    "TranscriptionResult",
]
