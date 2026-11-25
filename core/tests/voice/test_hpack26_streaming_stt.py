"""HPACK-26: chunked PCM16 intake and batch-backed ordered partial/final events.

Every collaborator is a real in-process class (no mocks): PCM frames are built
with ``struct``, the recognizer returns deterministic text derived from the
number of bytes it saw, and time is an injected counter. The tests therefore
assert the exact event sequence, cadence gating, dedup and cancellation
behaviour without sleeping or loading a model.
"""

from __future__ import annotations

import asyncio
import math
import struct

import pytest

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import (
    FINAL_EVENT,
    PARTIAL_EVENT,
    Cancellation,
    ProviderStatus,
    StreamEvent,
    TranscriptionResult,
)
from atlas.voice.streaming_stt import (
    BatchBackedStreamingProvider,
    ChunkedAudioBuffer,
)
from atlas.voice.wav import WavAudio

pytestmark = pytest.mark.unit


class FakeClock:
    """Deterministic monotonic clock; only tests advance it."""

    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def pcm16_chunk(samples: int, *, sample_rate: int = 16000, frequency: float = 440.0) -> bytes:
    """Real PCM16 mono little-endian sine frames."""
    payload = bytearray()
    for index in range(samples):
        value = int(0.25 * 32767 * math.sin(2 * math.pi * frequency * index / sample_rate))
        payload += struct.pack("<h", value)
    return bytes(payload)


class RecordingProvider:
    """Real batch provider double: deterministic text from the audio length."""

    id = "fake-batch"

    def __init__(self, text_factory=None, *, gate: asyncio.Event | None = None) -> None:
        self._text_factory = text_factory or (lambda length: f"听写{length}")
        self.gate = gate
        self.calls: list[tuple[int, int, str, Cancellation]] = []
        self.started = asyncio.Event()
        self.closed = False

    def status(self) -> ProviderStatus:
        return ProviderStatus(
            provider=self.id, ready=True, detail="测试用批式提供方。", model="fake"
        )

    async def transcribe(
        self,
        audio: WavAudio,
        *,
        language: str,
        cancellation: Cancellation,
    ) -> TranscriptionResult:
        self.calls.append((len(audio.data), audio.sample_rate, language, cancellation))
        self.started.set()
        cancellation.raise_if_cancelled()
        if self.gate is not None:
            await self.gate.wait()
        cancellation.raise_if_cancelled()
        return TranscriptionResult(
            text=self._text_factory(len(audio.data)),
            provider=self.id,
            language=language,
            audio_seconds=audio.duration_seconds,
            inference_ms=5,
            model="fake",
        )

    async def close(self) -> None:
        self.closed = True


def _streaming(
    provider: RecordingProvider,
    *,
    clock: FakeClock | None = None,
    min_partial_interval_ms: int = 0,
    min_partial_bytes: int = 160,
) -> BatchBackedStreamingProvider:
    return BatchBackedStreamingProvider(
        provider,
        min_partial_interval_ms=min_partial_interval_ms,
        min_partial_bytes=min_partial_bytes,
        clock=clock or FakeClock(),
    )


def _open(
    streaming: BatchBackedStreamingProvider,
    cancellation: Cancellation | None = None,
    *,
    max_audio_bytes: int = 10 * 1024 * 1024,
    max_duration_seconds: float = 60.0,
):
    return streaming.open_stream(
        language="zh",
        cancellation=cancellation or Cancellation(),
        max_audio_bytes=max_audio_bytes,
        max_duration_seconds=max_duration_seconds,
    )


# ── ChunkedAudioBuffer ──────────────────────────────────────────────────


def test_chunked_buffer_coalesces_small_chunks_and_reports_duration() -> None:
    buffer = ChunkedAudioBuffer(min_chunk_bytes=160, max_bytes=10_000, max_duration_seconds=1.0)
    assert buffer.append(b"") == 0
    assert buffer.pending_bytes == 0
    assert buffer.take_ready() is None

    assert buffer.append(pcm16_chunk(40)) == 80
    assert buffer.take_ready() is None  # 80 < min block 160
    assert buffer.pending_bytes == 80

    assert buffer.append(pcm16_chunk(40)) == 80
    merged = buffer.take_ready()
    assert merged is not None
    assert len(merged) == 160  # the two small writes merged into one block
    assert buffer.size == 160
    assert buffer.pending_bytes == 0
    assert buffer.sample_rate == 16000
    assert buffer.audio_seconds == pytest.approx(160 / 32000)

    buffer.reset()
    assert buffer.size == 0 and buffer.pending_bytes == 0


def test_chunked_buffer_rejects_odd_length_and_bounds() -> None:
    buffer = ChunkedAudioBuffer(max_bytes=64, max_duration_seconds=60.0)
    with pytest.raises(VoiceError) as odd:
        buffer.append(b"\x00\x01\x02")
    assert odd.value.code is VoiceErrorCode.INVALID_AUDIO
    assert odd.value.status_code == 400
    assert odd.value.hint

    assert buffer.append(b"\x00" * 64) == 64
    with pytest.raises(VoiceError) as large:
        buffer.append(b"\x00\x00")
    assert large.value.code is VoiceErrorCode.AUDIO_TOO_LARGE
    assert large.value.status_code == 413

    duration_buffer = ChunkedAudioBuffer(max_bytes=10_000, max_duration_seconds=0.005)
    assert duration_buffer.append(b"\x00" * 160) == 160
    with pytest.raises(VoiceError) as long:
        duration_buffer.append(b"\x00\x00")
    assert long.value.code is VoiceErrorCode.AUDIO_TOO_LONG
    assert long.value.status_code == 413
    assert "秒" in long.value.message


def test_chunked_buffer_rejects_non_positive_configuration() -> None:
    with pytest.raises(ValueError):
        ChunkedAudioBuffer(sample_rate=0)
    with pytest.raises(ValueError):
        ChunkedAudioBuffer(max_bytes=0)
    with pytest.raises(ValueError):
        ChunkedAudioBuffer(max_duration_seconds=0)


# ── partial/final ordering ──────────────────────────────────────────────


async def test_stream_emits_monotonic_partials_then_one_final() -> None:
    provider = RecordingProvider()
    clock = FakeClock()
    streaming = _streaming(provider, clock=clock)
    session = _open(streaming)

    partials = []
    for _ in range(3):
        session.feed(pcm16_chunk(80))  # 160 bytes each
        event = await session.next_event(timeout=1.0)
        assert event is not None
        partials.append(event)

    final = await session.finish()

    assert [event.type for event in partials] == [PARTIAL_EVENT] * 3
    assert [event.seq for event in partials] == [0, 1, 2]
    assert [event.revision for event in partials] == [0, 1, 2]
    assert [event.text for event in partials] == ["听写160", "听写320", "听写480"]
    assert [event.audio_seconds for event in partials] == pytest.approx([0.005, 0.01, 0.015])

    assert final.type == FINAL_EVENT
    assert final.seq == 3
    assert final.revision == 3  # next revision after the three partial revisions
    assert final.text == "听写480"
    assert final.language == "zh"
    assert final.provider == provider.id
    assert final.inference_ms == 5
    assert final.audio_seconds == pytest.approx(480 / 32000)
    assert final.to_dict()["type"] == "final"
    assert "hint" not in final.to_dict()

    # The final is published through next_event too, and it is the last event.
    assert await session.next_event(timeout=1.0) == final
    assert await session.next_event(timeout=0.05) is None
    assert session.events_closed

    # Final inference saw the complete audio exactly once.
    assert [length for length, _, _, _ in provider.calls] == [160, 320, 480, 480]
    assert provider.calls[-1][1] == 16000
    assert provider.calls[-1][2] == "zh"


async def test_partial_cadence_respects_min_bytes_and_injected_interval() -> None:
    provider = RecordingProvider(lambda length: f"t{length}")
    clock = FakeClock()
    streaming = _streaming(
        provider, clock=clock, min_partial_interval_ms=100, min_partial_bytes=320
    )
    session = _open(streaming)

    session.feed(pcm16_chunk(80))  # 160 bytes < 320
    assert await session.next_event(timeout=0.02) is None
    assert provider.calls == []

    session.feed(pcm16_chunk(80))  # 320 bytes: first partial is immediately due
    first = await session.next_event(timeout=1.0)
    assert first is not None and first.revision == 0 and first.text == "t320"
    assert len(provider.calls) == 1

    clock.advance(0.02)  # interval (100 ms) has not elapsed yet
    session.feed(pcm16_chunk(80))
    session.feed(pcm16_chunk(80))  # 640 bytes total, 320 pending
    assert await session.next_event(timeout=0.02) is None
    assert len(provider.calls) == 1

    clock.advance(0.2)
    session.feed(pcm16_chunk(80))  # 800 bytes total, 480 pending
    second = await session.next_event(timeout=1.0)
    assert second is not None and second.revision == 1 and second.text == "t800"

    final = await session.finish()
    assert final.text == "t800"
    assert final.revision == 2


async def test_identical_and_empty_partial_texts_are_not_republished() -> None:
    provider = RecordingProvider(lambda _length: "稳定文本")
    session = _open(_streaming(provider))

    session.feed(pcm16_chunk(80))
    first = await session.next_event(timeout=1.0)
    assert first is not None and first.text == "稳定文本" and first.revision == 0

    session.feed(pcm16_chunk(80))
    assert await session.next_event(timeout=0.05) is None  # same revision text: silent
    assert len(provider.calls) == 2  # inference ran; only publication was deduped

    final = await session.finish()
    assert final.text == "稳定文本"
    assert final.revision == 1  # no second partial revision was burned

    silent = RecordingProvider(lambda _length: "")
    silent_session = _open(_streaming(silent))
    silent_session.feed(pcm16_chunk(80))
    assert await silent_session.next_event(timeout=0.05) is None
    silent_final = await silent_session.finish()
    assert silent_final.text == ""
    assert silent_final.revision == 0


async def test_finish_without_audio_is_a_clean_empty_final() -> None:
    provider = RecordingProvider()
    session = _open(_streaming(provider))

    final = await session.finish()
    assert final.type == FINAL_EVENT
    assert final.seq == 0
    assert final.revision == 0
    assert final.text == ""
    assert final.audio_seconds == 0.0
    assert final.inference_ms == 0
    assert provider.calls == []  # no empty WAV is handed to the recognizer
    assert await session.next_event(timeout=1.0) == final
    assert await session.next_event(timeout=0.05) is None


async def test_stream_surfaces_buffer_limits_and_feed_after_finish() -> None:
    provider = RecordingProvider()
    session = _open(_streaming(provider), max_audio_bytes=400, max_duration_seconds=60.0)
    with pytest.raises(VoiceError) as odd:
        session.feed(b"\x00\x00\x00")
    assert odd.value.code is VoiceErrorCode.INVALID_AUDIO

    assert session.feed(b"\x00" * 400) is None  # accepted; feed only schedules
    assert session.audio_seconds == pytest.approx(400 / 32000)
    with pytest.raises(VoiceError) as large:
        session.feed(b"\x00\x00")
    assert large.value.code is VoiceErrorCode.AUDIO_TOO_LARGE

    long_session = _open(_streaming(provider), max_audio_bytes=10_000, max_duration_seconds=0.005)
    long_session.feed(b"\x00" * 160)
    assert long_session.audio_seconds == pytest.approx(0.005)
    with pytest.raises(VoiceError) as long:
        long_session.feed(b"\x00\x00")
    assert long.value.code is VoiceErrorCode.AUDIO_TOO_LONG

    finished_session = _open(_streaming(provider))
    await finished_session.finish()
    with pytest.raises(VoiceError) as after_finish:
        finished_session.feed(b"\x00\x00")
    assert after_finish.value.status_code == 400

    # Leave no inference task behind: close cancels/awaits any scheduled work.
    await session.close()
    await long_session.close()
    await finished_session.close()


# ── cancellation ────────────────────────────────────────────────────────


async def test_cancel_stops_provider_calls_and_publishes_nothing() -> None:
    gate = asyncio.Event()
    provider = RecordingProvider(gate=gate)
    cancellation = Cancellation()
    session = _open(_streaming(provider), cancellation=cancellation)

    session.feed(pcm16_chunk(80))
    await asyncio.wait_for(provider.started.wait(), 1.0)
    assert len(provider.calls) == 1

    session.cancel("用户停止了语音输入。")
    assert cancellation.is_cancelled
    assert cancellation.reason == "用户停止了语音输入。"

    await session.close()
    assert await session.next_event(timeout=0.05) is None

    with pytest.raises(VoiceError) as cancelled:
        await session.finish()
    assert cancelled.value.code is VoiceErrorCode.CANCELLED
    assert cancelled.value.status_code == 499

    with pytest.raises(VoiceError) as feed_after_cancel:
        session.feed(pcm16_chunk(10))
    assert feed_after_cancel.value.code is VoiceErrorCode.CANCELLED

    # The cancelled in-flight inference never reached a second provider call.
    assert len(provider.calls) == 1


async def test_external_cancellation_token_stops_after_current_checkpoint() -> None:
    gate = asyncio.Event()
    provider = RecordingProvider(lambda length: f"t{length}", gate=gate)
    cancellation = Cancellation()
    session = _open(_streaming(provider), cancellation=cancellation)

    session.feed(pcm16_chunk(80))
    await asyncio.wait_for(provider.started.wait(), 1.0)

    cancellation.cancel("客户端断开了。")
    gate.set()  # let the provider return; the session must discard the result

    assert await session.next_event(timeout=0.2) is None
    with pytest.raises(VoiceError) as cancelled:
        await session.finish()
    assert cancelled.value.code is VoiceErrorCode.CANCELLED
    assert len(provider.calls) == 1  # no further inference was scheduled


async def test_cancel_after_finish_keeps_the_published_final() -> None:
    provider = RecordingProvider()
    session = _open(_streaming(provider))
    session.feed(pcm16_chunk(80))
    assert await session.next_event(timeout=1.0) is not None
    final = await session.finish()

    session.cancel("stop path also cancels the lease")
    assert await session.next_event(timeout=1.0) == final
    assert await session.next_event(timeout=0.05) is None


# ── adapter surface ─────────────────────────────────────────────────────


def test_adapter_is_lazy_and_delegates_status() -> None:
    provider = RecordingProvider()
    streaming = _streaming(provider)
    assert streaming.id == provider.id
    assert streaming.batch_provider is provider
    assert streaming.status().ready is True

    session = _open(streaming)
    assert provider.calls == []  # opening a stream never loads/uses the model
    assert session.audio_seconds == 0.0
    assert session.provider_id == provider.id
    assert session.cancelled is False


def test_stream_event_to_dict_shape() -> None:
    partial = StreamEvent(type=PARTIAL_EVENT, seq=2, text="你好", revision=1, audio_seconds=0.25)
    assert partial.to_dict() == {
        "type": "partial",
        "seq": 2,
        "revision": 1,
        "text": "你好",
        "audio_seconds": 0.25,
    }
    final = StreamEvent(
        type=FINAL_EVENT,
        seq=3,
        text="你好，Atlas。",
        revision=2,
        audio_seconds=0.5,
        language="zh",
        provider="fake-batch",
        inference_ms=42,
    )
    assert final.to_dict() == {
        "type": "final",
        "seq": 3,
        "revision": 2,
        "text": "你好，Atlas。",
        "audio_seconds": 0.5,
        "language": "zh",
        "provider": "fake-batch",
        "inference_ms": 42,
    }
    reason_event = StreamEvent(type=PARTIAL_EVENT, seq=0, text="x", reason="preview")
    assert reason_event.to_dict()["reason"] == "preview"


# ── registry resolution ────────────────────────────────────────────────


def test_registry_get_streaming_wraps_and_caches_a_batch_provider() -> None:
    from atlas.voice.registry import ProviderRegistry

    provider = RecordingProvider()
    registry = ProviderRegistry([provider], default_provider=provider.id)
    streaming = registry.get_streaming()
    assert isinstance(streaming, BatchBackedStreamingProvider)
    assert streaming.batch_provider is provider
    assert registry.get_streaming(provider.id) is streaming  # cached per provider
    assert provider.calls == []  # resolution/opening never loads a model

    registry.unregister(provider.id)
    assert registry.provider_ids == []
    with pytest.raises(VoiceError) as empty:
        registry.get_streaming()
    assert empty.value.code is VoiceErrorCode.PROVIDER_UNKNOWN
    assert empty.value.status_code == 503


def test_registry_get_streaming_keeps_unknown_provider_semantics() -> None:
    from atlas.voice.registry import ProviderRegistry

    provider = RecordingProvider()
    registry = ProviderRegistry([provider], default_provider=provider.id)
    with pytest.raises(VoiceError) as unknown:
        registry.get_streaming("cloud-missing")
    assert unknown.value.code is VoiceErrorCode.PROVIDER_UNKNOWN
    assert unknown.value.status_code == 404
    assert "cloud-missing" in unknown.value.message


def test_registry_uses_a_native_streaming_provider_directly() -> None:
    from atlas.voice.registry import ProviderRegistry

    class NativeStreamingProvider(RecordingProvider):
        def open_stream(self, **_kwargs):
            return object()

    provider = NativeStreamingProvider()
    registry = ProviderRegistry([provider], default_provider=provider.id)
    assert registry.get_streaming() is provider
    assert registry.statuses()[0].ready is True


async def test_empty_feed_is_ignored_without_inference_or_events() -> None:
    provider = RecordingProvider()
    session = _open(_streaming(provider))
    session.feed(b"")
    assert await session.next_event(timeout=0.05) is None
    assert provider.calls == []
    await session.close()
