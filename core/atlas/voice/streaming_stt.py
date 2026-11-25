"""Chunked PCM16 intake and a batch-backed live transcription session.

The seam is :class:`atlas.voice.protocol.StreamingSpeechToTextProvider`. This
module provides the two pieces the default deployment needs:

* :class:`ChunkedAudioBuffer` — bounded PCM16 mono accumulation with explicit
  odd-length/byte/duration diagnostics and small-chunk coalescing;
* :class:`BatchBackedStreamingProvider` — turns an existing batch
  :class:`~atlas.voice.protocol.SpeechToTextProvider` into ordered
  ``partial``/``final`` events by re-transcribing the audio accumulated so far.

Partials are re-transcriptions, not transducer deltas: every partial revises
the whole utterance, which is exactly what the local SenseVoice model can
produce. Cadence is deterministic — a partial is scheduled only when at least
``min_partial_bytes`` new audio and ``min_partial_interval_ms`` elapsed since
the previous inference — so tests can inject a clock and assert the sequence
without sleeping. At most one inference runs at a time in a dedicated
background task; the wrapped provider owns the actual decode offload (the
SenseVoice provider runs its native call in ``asyncio.to_thread``), so the
router event loop only ever moves bytes. A cancellation checks
:class:`~atlas.voice.protocol.Cancellation` before and after the provider call
and stops all further scheduling. The final event is produced from the complete
buffered audio and is the last event the session ever publishes.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import (
    FINAL_EVENT,
    PARTIAL_EVENT,
    Cancellation,
    ProviderStatus,
    SpeechToTextProvider,
    StreamEvent,
)
from atlas.voice.wav import (
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_MAX_DURATION_SECONDS,
    PCM_SAMPLE_WIDTH,
    WavAudio,
)

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_MIN_PARTIAL_INTERVAL_MS = 500
DEFAULT_MIN_PARTIAL_BYTES = 3200  # 100 ms of 16 kHz PCM16
DEFAULT_EVENT_QUEUE_SIZE = 64
#: Upper bound on waiting for a cancelled inference coroutine to unwind. The
#: SenseVoice provider propagates cancellation out of ``asyncio.to_thread``
#: immediately (the native thread finishes its own call); this bound keeps a
#: pathological provider from ever wedging finish/close.
DEFAULT_WORKER_JOIN_SECONDS = 2.0

#: Silence / provider noise tolerance: whitespace-only partials are not pushed.
_CANCELLED_MESSAGE = "语音流已取消。"

Clock = Callable[[], float]


class ChunkedAudioBuffer:
    """Bounded PCM16 mono accumulation for one live utterance.

    ``append`` rejects malformed chunks (odd byte count) and audio beyond the
    configured byte/duration bounds with the same ``VoiceErrorCode`` values the
    batch endpoint uses, before any provider sees the audio. ``take_ready``
    coalesces arbitrarily small appends into one snapshot once at least a
    minimum block has arrived, so a microphone driver writing 10 ms frames never
    forces per-frame inference.
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        max_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
        max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
        min_chunk_bytes: int = DEFAULT_MIN_PARTIAL_BYTES,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if max_bytes <= 0 or max_duration_seconds <= 0:
            raise ValueError("audio limits must be positive")
        self.sample_rate = int(sample_rate)
        self.max_bytes = int(max_bytes)
        self.max_duration_seconds = float(max_duration_seconds)
        min_bytes = max(PCM_SAMPLE_WIDTH, int(min_chunk_bytes))
        self.min_chunk_bytes = min_bytes + (min_bytes % PCM_SAMPLE_WIDTH)
        self._data = bytearray()
        self._pending = 0

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate * PCM_SAMPLE_WIDTH

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def pending_bytes(self) -> int:
        """Bytes appended since the last :meth:`take_ready` snapshot."""
        return self._pending

    @property
    def data(self) -> bytes:
        """Immutable snapshot of every accepted byte."""
        return bytes(self._data)

    @property
    def audio_seconds(self) -> float:
        return self.size / self.bytes_per_second

    def append(self, chunk: bytes) -> int:
        """Accept one PCM16 chunk; returns the accepted byte count (0 for empty).

        Raises ``VoiceError`` with ``invalid_audio`` (odd byte count),
        ``audio_too_large`` (byte bound) or ``audio_too_long`` (duration bound).
        """
        if not chunk:
            return 0
        length = len(chunk)
        if length % PCM_SAMPLE_WIDTH:
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO,
                f"PCM16 音频分块长度必须为偶数字节，收到 {length} 字节。",
                status_code=400,
                hint="客户端应按 16 bit 采样对齐发送音频帧。",
            )
        projected = self.size + length
        if projected > self.max_bytes:
            raise VoiceError(
                VoiceErrorCode.AUDIO_TOO_LARGE,
                f"流式音频累计 {projected} 字节超过上限 {self.max_bytes} 字节。",
                status_code=413,
                hint="请缩短本次语音输入后重试。",
            )
        duration = projected / self.bytes_per_second
        if duration > self.max_duration_seconds:
            raise VoiceError(
                VoiceErrorCode.AUDIO_TOO_LONG,
                f"流式音频累计时长 {duration:.2f} 秒超过上限 {self.max_duration_seconds:g} 秒。",
                status_code=413,
                hint="请缩短本次语音输入后重试。",
            )
        self._data.extend(chunk)
        self._pending += length
        return length

    def take_ready(self, *, min_bytes: int | None = None) -> bytes | None:
        """Return the merged snapshot once ``pending`` reaches the minimum block.

        ``None`` means more audio is needed; the pending counter then keeps
        accumulating. Small writes are thereby merged into one inference block.
        """
        threshold = (
            self.min_chunk_bytes if min_bytes is None else max(PCM_SAMPLE_WIDTH, int(min_bytes))
        )
        if self._pending < threshold:
            return None
        self._pending = 0
        return bytes(self._data)

    def reset(self) -> None:
        self._data.clear()
        self._pending = 0


@dataclass(frozen=True)
class StreamOptions:
    """Deterministic partial cadence knobs for :class:`BatchBackedStreamingProvider`."""

    min_partial_interval_ms: int = DEFAULT_MIN_PARTIAL_INTERVAL_MS
    min_partial_bytes: int = DEFAULT_MIN_PARTIAL_BYTES
    queue_size: int = DEFAULT_EVENT_QUEUE_SIZE


class _ClosedSentinel:
    """Queue marker: no further event will ever be published."""

    __slots__ = ()


_CLOSED = _ClosedSentinel()


class BatchBackedStreamingProvider:
    """Live session backed by the existing batch recognizer.

    Each partial is a full re-transcription of the audio heard so far; the final
    is one last transcription of the complete utterance. The wrapped provider
    keeps its own model loading/cancellation behaviour, so this adapter stays
    lazy: constructing it never touches a model.
    """

    def __init__(
        self,
        provider: SpeechToTextProvider,
        *,
        min_partial_interval_ms: int = DEFAULT_MIN_PARTIAL_INTERVAL_MS,
        min_partial_bytes: int = DEFAULT_MIN_PARTIAL_BYTES,
        queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
        clock: Clock = time.monotonic,
    ) -> None:
        self._provider = provider
        self._options = StreamOptions(
            min_partial_interval_ms=max(0, int(min_partial_interval_ms)),
            min_partial_bytes=max(PCM_SAMPLE_WIDTH, int(min_partial_bytes)),
            queue_size=max(1, int(queue_size)),
        )
        self._clock: Clock = clock
        self.id = getattr(provider, "id", None) or "batch"

    @property
    def batch_provider(self) -> SpeechToTextProvider:
        return self._provider

    @property
    def options(self) -> StreamOptions:
        return self._options

    def status(self) -> ProviderStatus:
        """Readiness is the batch provider's; probing must not load a model."""
        return self._provider.status()

    def open_stream(
        self,
        *,
        language: str = "auto",
        cancellation: Cancellation | None = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        provider: str | None = None,
        max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
        max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
    ) -> BatchStreamingSession:
        """Open one utterance; no audio is decoded and no model is loaded here."""
        return BatchStreamingSession(
            self._provider,
            language=language,
            cancellation=cancellation,
            sample_rate=sample_rate,
            provider_hint=provider,
            max_audio_bytes=max_audio_bytes,
            max_duration_seconds=max_duration_seconds,
            options=self._options,
            clock=self._clock,
        )


class BatchStreamingSession:
    """One live utterance over a batch provider (single use, ordered events).

    Only this class mutates ``seq``/``revision``, and only the single active
    inference task publishes partials, so ``next_event`` order is exactly
    production order. ``finish`` marks the session finished *before* cancelling
    an in-flight partial, which guarantees no partial can appear after the final.
    """

    def __init__(
        self,
        provider: SpeechToTextProvider,
        *,
        language: str,
        cancellation: Cancellation | None,
        sample_rate: int,
        provider_hint: str | None,
        max_audio_bytes: int,
        max_duration_seconds: float,
        options: StreamOptions,
        clock: Clock,
    ) -> None:
        self._provider = provider
        self._language = language or "auto"
        self._provider_hint = provider_hint
        self._cancellation = cancellation if cancellation is not None else Cancellation()
        self._clock = clock
        self._buffer = ChunkedAudioBuffer(
            sample_rate=sample_rate,
            max_bytes=max_audio_bytes,
            max_duration_seconds=max_duration_seconds,
            min_chunk_bytes=options.min_partial_bytes,
        )
        self._events: asyncio.Queue[StreamEvent | _ClosedSentinel] = asyncio.Queue(
            maxsize=options.queue_size
        )
        self._min_interval_seconds = options.min_partial_interval_ms / 1000.0
        self._min_partial_bytes = options.min_partial_bytes
        self._seq = 0
        self._revision = 0
        self._last_partial_at: float | None = None
        self._last_partial_bytes = 0
        self._last_text = ""
        self._worker: asyncio.Task[None] | None = None
        self._stopped_worker: asyncio.Task[None] | None = None
        self._final_event: StreamEvent | None = None
        self._finished = False
        self._cancelled = False
        self._closed = False
        self._queue_closed = False
        self._last_partial_error: VoiceError | None = None

    # ── session surface ──────────────────────────────────────────────────

    @property
    def provider_id(self) -> str:
        return getattr(self._provider, "id", None) or "batch"

    @property
    def events_closed(self) -> bool:
        """True once the end-of-events sentinel was observed or published."""
        return self._queue_closed

    @property
    def audio_seconds(self) -> float:
        return self._buffer.audio_seconds

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def feed(self, chunk: bytes) -> None:
        """Buffer audio and schedule a partial when the cadence thresholds allow."""
        if self._cancelled or self._cancellation.is_cancelled:
            raise VoiceError(VoiceErrorCode.CANCELLED, _CANCELLED_MESSAGE, status_code=499)
        if self._closed or self._finished:
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO,
                "语音流已结束，不能再接收音频。",
                status_code=400,
            )
        if not chunk:
            return
        self._buffer.append(chunk)
        self._schedule_partial()

    async def next_event(self, timeout: float | None = None) -> StreamEvent | None:
        """Next published event; ``None`` when the session is over or on timeout."""
        if self._queue_closed and self._events.empty():
            return None
        if timeout is not None:
            try:
                item = await asyncio.wait_for(self._events.get(), timeout)
            except TimeoutError:
                return None
        else:
            item = await self._events.get()
        if isinstance(item, _ClosedSentinel):
            self._queue_closed = True
            return None
        return item

    async def finish(self) -> StreamEvent:
        """Emit the unique final event for the complete buffered audio."""
        if self._final_event is not None:
            return self._final_event
        if self._cancelled or self._cancellation.is_cancelled:
            raise VoiceError(VoiceErrorCode.CANCELLED, _CANCELLED_MESSAGE, status_code=499)
        if self._closed:
            raise VoiceError(VoiceErrorCode.INVALID_AUDIO, "语音流已关闭。", status_code=400)
        # Mark finished first: a cancelled in-flight partial must not reschedule
        # or publish anything once the final event is authoritative.
        self._finished = True
        await self._stop_worker()
        self._cancellation.raise_if_cancelled()
        try:
            text, inference_ms, language, provider_id = await self._transcribe_final()
        except asyncio.CancelledError:
            self._close_queue()
            raise
        except VoiceError:
            self._close_queue()
            raise
        except Exception as exc:  # noqa: BLE001 - sanitized at the router boundary
            self._close_queue()
            raise VoiceError(
                VoiceErrorCode.TRANSCRIPTION_FAILED,
                f"流式语音识别失败：{type(exc).__name__}",
                status_code=500,
                hint="请查看后端日志获取提供方细节。",
            ) from exc
        event = StreamEvent(
            type=FINAL_EVENT,
            seq=self._next_seq(),
            text=text,
            revision=self._revision,
            audio_seconds=self._buffer.audio_seconds,
            language=language,
            provider=provider_id,
            inference_ms=inference_ms,
        )
        self._revision += 1
        self._final_event = event
        self._enqueue(event)
        self._close_queue()
        return event

    def cancel(self, reason: str = "") -> None:
        """Stop scheduling/inference immediately; drop pending partials."""
        if self._cancelled:
            return
        self._cancelled = True
        self._cancellation.cancel(reason or _CANCELLED_MESSAGE)
        worker = self._worker
        self._worker = None
        if worker is not None and not worker.done():
            self._stopped_worker = worker
            worker.cancel()
        if self._queue_closed:
            # A finished stream already published its final + sentinel; leave
            # them for the consumer instead of discarding the final transcript.
            return
        # A consumer must not observe a partial produced before the cancel as if
        # it were fresh; the stream is over, so drain and publish the sentinel.
        while True:
            try:
                self._events.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._close_queue()

    async def close(self) -> None:
        """Cancel remaining work and release the provider-side session state."""
        self.cancel("语音流已关闭。")
        self._closed = True
        workers = [worker for worker in (self._worker, self._stopped_worker) if worker is not None]
        self._worker = None
        self._stopped_worker = None
        for worker in workers:
            if not worker.done():
                worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(worker, DEFAULT_WORKER_JOIN_SECONDS)

    # ── internals ────────────────────────────────────────────────────────

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def _close_queue(self) -> None:
        if self._queue_closed:
            return
        self._queue_closed = True
        self._put(_CLOSED)

    def _enqueue(self, event: StreamEvent) -> None:
        self._put(event)

    def _put(self, item: StreamEvent | _ClosedSentinel) -> None:
        """Bounded publish: under backpressure the oldest preview is dropped."""
        for _ in range(self._events.maxsize + 1):
            try:
                self._events.put_nowait(item)
                return
            except asyncio.QueueFull:
                try:
                    self._events.get_nowait()
                except asyncio.QueueEmpty:
                    pass
        # Cannot happen with a single producer and a consumer that never
        # re-inserts; dropping the preview keeps the stream alive.

    def _schedule_partial(self) -> None:
        if self._finished or self._cancelled or self._cancellation.is_cancelled:
            return
        if self._worker is not None and not self._worker.done():
            return
        if self._buffer.size - self._last_partial_bytes < self._min_partial_bytes:
            return
        now = self._clock()
        if (
            self._last_partial_at is not None
            and now - self._last_partial_at < self._min_interval_seconds
        ):
            return
        self._last_partial_at = now
        self._worker = asyncio.create_task(self._run_partial())

    async def _stop_worker(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None or worker.done():
            return
        worker.cancel()
        self._stopped_worker = worker
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(worker, DEFAULT_WORKER_JOIN_SECONDS)

    async def _run_partial(self) -> None:
        try:
            snapshot_length = self._buffer.size
            snapshot_seconds = self._buffer.audio_seconds
            wav = WavAudio(data=self._buffer.data, sample_rate=self._buffer.sample_rate, channels=1)
            if self._cancelled or self._cancellation.is_cancelled:
                return
            result = await self._provider.transcribe(
                wav, language=self._language, cancellation=self._cancellation
            )
            if self._cancelled or self._finished or self._cancellation.is_cancelled:
                return
            self._last_partial_bytes = max(self._last_partial_bytes, snapshot_length)
            text = _normalize_text(result.text)
            if not text or text == self._last_text:
                # Identical revision already on the wire (or silence): do not
                # publish an empty event and do not burn a revision number.
                return
            self._last_text = text
            event = StreamEvent(
                type=PARTIAL_EVENT,
                seq=self._next_seq(),
                text=text,
                revision=self._revision,
                audio_seconds=snapshot_seconds,
                provider=getattr(result, "provider", None) or self.provider_id,
            )
            self._revision += 1
            self._enqueue(event)
        except asyncio.CancelledError:
            raise
        except VoiceError as exc:
            if exc.code is VoiceErrorCode.CANCELLED:
                return
            self._last_partial_error = exc
        except Exception as exc:  # noqa: BLE001 - partials are best-effort previews
            self._last_partial_error = VoiceError(
                VoiceErrorCode.TRANSCRIPTION_FAILED,
                f"流式语音识别失败：{type(exc).__name__}",
                status_code=500,
            )
        finally:
            self._worker = None
            # Audio may have arrived during inference: schedule the next
            # revision now instead of waiting for another feed.
            self._schedule_partial()

    async def _transcribe_final(self) -> tuple[str, int, str, str]:
        provider_id = self.provider_id
        if self._buffer.size == 0:
            # No audio at all: a valid (empty) final beats a provider error on
            # an empty WAV. The client still learns the stream ended cleanly.
            return "", 0, self._language, provider_id
        wav = WavAudio(data=self._buffer.data, sample_rate=self._buffer.sample_rate, channels=1)
        started = self._clock()
        result = await self._provider.transcribe(
            wav, language=self._language, cancellation=self._cancellation
        )
        self._cancellation.raise_if_cancelled("语音识别已取消，本次结果已丢弃。")
        measured_ms = max(0, round((self._clock() - started) * 1000))
        inference_ms = getattr(result, "inference_ms", None)
        if not isinstance(inference_ms, int) or inference_ms < 0:
            inference_ms = measured_ms
        return (
            _normalize_text(result.text),
            inference_ms,
            getattr(result, "language", None) or self._language,
            getattr(result, "provider", None) or provider_id,
        )


def _normalize_text(text: Any) -> str:
    """Collapse whitespace; providers may return None-ish payloads."""
    return " ".join(str(text or "").split())


__all__ = [
    "BatchBackedStreamingProvider",
    "BatchStreamingSession",
    "ChunkedAudioBuffer",
    "DEFAULT_MIN_PARTIAL_BYTES",
    "DEFAULT_MIN_PARTIAL_INTERVAL_MS",
    "DEFAULT_SAMPLE_RATE",
    "StreamOptions",
]
