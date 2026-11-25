"""PACK-35: bounded WAV intake, SenseVoice cleanup, and the voice HTTP contract.

Every test is unit-scoped: recordings are synthesized with the stdlib ``wave``
module, the 200 path uses an injected fake provider, and no model file, network
call or sherpa-onnx inference is required. The degradation test exercises the
real :class:`SenseVoiceProvider` against a directory that has no model.
"""

from __future__ import annotations

import asyncio
import io
import math
import struct
import wave
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from atlas.api import voice_router as voice_router_module
from atlas.api.voice_router import VoiceLimits, _transcribe_request, get_registry, get_voice_limits
from atlas.voice.errors import VoiceError, VoiceErrorCode, cancelled_error
from atlas.voice.protocol import Cancellation, ProviderStatus, TranscriptionResult
from atlas.voice.registry import ProviderRegistry
from atlas.voice.sensevoice import SenseVoiceProvider, clean_transcript
from atlas.voice.wav import WavAudio, encode_wav_pcm16, validate_wav

pytestmark = pytest.mark.unit


def synthesized_wav(
    seconds: float = 0.4,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    frequency: float = 440.0,
    amplitude: float = 0.25,
    silence: bool = False,
) -> bytes:
    """A real PCM16 WAV built by the stdlib encoder (sine, or pure silence)."""
    frames = max(1, round(seconds * sample_rate))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        payload = bytearray()
        for index in range(frames):
            value = 0 if silence else int(amplitude * 32767 * math.sin(2 * math.pi * frequency * index / sample_rate))
            for _ in range(channels):
                payload += struct.pack("<h", value)
        audio.writeframes(bytes(payload))
    return buffer.getvalue()


class FakeProvider:
    """Deterministic recognizer proving the 200 path without a model."""

    id = "fake-local"

    def __init__(self, text: str = "合成语音转写", *, gate: asyncio.Event | None = None) -> None:
        self.text = text
        self.gate = gate
        self.calls: list[tuple[WavAudio, str, Cancellation]] = []

    def status(self) -> ProviderStatus:
        return ProviderStatus(provider=self.id, ready=True, detail="测试用提供方。", model="fake")

    async def transcribe(
        self,
        audio: WavAudio,
        *,
        language: str,
        cancellation: Cancellation,
    ) -> TranscriptionResult:
        self.calls.append((audio, language, cancellation))
        if self.gate is not None:
            await self.gate.wait()
        cancellation.raise_if_cancelled()
        return TranscriptionResult(
            text=self.text,
            provider=self.id,
            language=language,
            audio_seconds=audio.duration_seconds,
            inference_ms=7,
            model="fake",
        )

    async def close(self) -> None:
        return None


class FakeRequest:
    """Only the Request surface the router uses, with controllable disconnects."""

    def __init__(self, body: bytes, *, content_type: str = "audio/wav", disconnect_after: int | None = None) -> None:
        self._body = body
        self.headers = {
            "content-type": content_type,
            "content-length": str(len(body)),
        }
        self._disconnect_after = disconnect_after
        self.polls = 0

    async def body(self) -> bytes:
        return self._body

    async def is_disconnected(self) -> bool:
        self.polls += 1
        return self._disconnect_after is not None and self.polls > self._disconnect_after


def build_app(registry: ProviderRegistry, limits: VoiceLimits | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(voice_router_module.router)
    app.dependency_overrides[get_registry] = lambda: registry
    if limits is not None:
        app.dependency_overrides[get_voice_limits] = lambda: limits
    return app


def fake_registry(provider: FakeProvider) -> ProviderRegistry:
    return ProviderRegistry([provider], default_provider=provider.id)


def test_wav_validator_accepts_synthesized_sine_and_silence() -> None:
    sine = validate_wav(synthesized_wav(0.5))
    assert sine.sample_rate == 16000
    assert sine.channels == 1
    assert sine.frames == 8000
    assert sine.duration_seconds == pytest.approx(0.5, abs=1e-6)
    assert any(abs(sample) > 0.1 for sample in _mono(sine))

    silence = validate_wav(synthesized_wav(0.25, silence=True))
    assert silence.duration_seconds == pytest.approx(0.25, abs=1e-6)
    assert all(sample == 0 for sample in _mono(silence))


def test_wav_validator_accepts_stereo_44k_and_encoder_round_trip() -> None:
    stereo = validate_wav(synthesized_wav(0.2, sample_rate=44100, channels=2))
    assert (stereo.sample_rate, stereo.channels) == (44100, 2)
    assert stereo.frames == 8820

    encoded = encode_wav_pcm16([0.0, 0.5, -0.5, 1.0], 16000)
    decoded = validate_wav(encoded)
    assert decoded.frames == 4
    assert decoded.duration_seconds == pytest.approx(0.00025)
    assert _mono(decoded)[1] == pytest.approx(0.5, abs=1e-4)


def test_wav_validator_rejects_corruption_encoding_and_truncation() -> None:
    canonical = synthesized_wav(0.1)

    with pytest.raises(VoiceError) as empty:
        validate_wav(b"")
    assert empty.value.code is VoiceErrorCode.INVALID_AUDIO

    with pytest.raises(VoiceError) as not_wav:
        validate_wav(b"not a wave file")
    assert not_wav.value.code is VoiceErrorCode.INVALID_AUDIO

    corrupt_riff = bytearray(canonical)
    corrupt_riff[4:8] = (len(canonical) - 16).to_bytes(4, "little")
    with pytest.raises(VoiceError) as riff:
        validate_wav(bytes(corrupt_riff))
    assert riff.value.code is VoiceErrorCode.INVALID_AUDIO
    assert "RIFF" in riff.value.message

    with pytest.raises(VoiceError) as truncated:
        validate_wav(canonical[:-2])
    assert truncated.value.code is VoiceErrorCode.INVALID_AUDIO

    eight_bit = _wav_with_format(sample_rate=16000, channels=1, sample_width=1)
    with pytest.raises(VoiceError) as bits:
        validate_wav(eight_bit)
    assert bits.value.code is VoiceErrorCode.UNSUPPORTED_AUDIO
    assert "16 bit" in bits.value.message

    three_channel = _wav_with_format(sample_rate=16000, channels=3, sample_width=2)
    with pytest.raises(VoiceError) as channels:
        validate_wav(three_channel)
    assert channels.value.code is VoiceErrorCode.UNSUPPORTED_AUDIO

    odd_rate = _wav_with_format(sample_rate=11025, channels=1, sample_width=2)
    with pytest.raises(VoiceError) as rate:
        validate_wav(odd_rate)
    assert rate.value.code is VoiceErrorCode.UNSUPPORTED_AUDIO
    assert "11025" in rate.value.message


def test_wav_validator_enforces_parameterized_byte_and_duration_limits() -> None:
    one_second = synthesized_wav(1.0)
    with pytest.raises(VoiceError) as large:
        validate_wav(one_second, max_audio_bytes=len(one_second) - 1)
    assert large.value.code is VoiceErrorCode.AUDIO_TOO_LARGE
    assert large.value.status_code == 413

    with pytest.raises(VoiceError) as long:
        validate_wav(one_second, max_duration_seconds=0.5)
    assert long.value.code is VoiceErrorCode.AUDIO_TOO_LONG
    assert long.value.status_code == 413
    assert long.value.hint


def test_status_endpoint_reports_sensevoice_degradation_without_model(tmp_path: Path) -> None:
    registry = ProviderRegistry(
        [SenseVoiceProvider(tmp_path / "missing-model")], default_provider="sensevoice-local"
    )
    with TestClient(build_app(registry, VoiceLimits(max_audio_bytes=2048, max_duration_seconds=5))) as client:
        response = client.get("/api/voice/status")
    assert response.status_code == 200
    body = response.json()
    assert body["default_provider"] == "sensevoice-local"
    assert body["max_audio_bytes"] == 2048
    assert body["max_duration_seconds"] == 5
    assert "max_audio_bytes" in body and "audio_seconds" not in body
    provider = body["providers"][0]
    assert provider["id"] == "sensevoice-local"
    assert provider["ready"] is False
    assert "SenseVoice" in provider["detail"]
    assert provider["hint"]


def test_transcribe_synthesized_wav_through_fake_provider() -> None:
    provider = FakeProvider("你好，Atlas。")
    recording = synthesized_wav(0.4)
    with TestClient(build_app(fake_registry(provider))) as client:
        response = client.post(
            "/api/voice/transcribe?language=zh",
            content=recording,
            headers={"content-type": "audio/wav"},
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "text": "你好，Atlas。",
        "provider": "fake-local",
        "language": "zh",
        "audio_seconds": 0.4,
        "inference_ms": 7,
        "model": "fake",
    }
    assert len(provider.calls) == 1
    audio, language, cancellation = provider.calls[0]
    assert language == "zh"
    assert audio.duration_seconds == pytest.approx(0.4)
    assert cancellation.is_cancelled is False


def test_transcribe_accepts_stereo_44k_and_octet_stream() -> None:
    provider = FakeProvider()
    recording = synthesized_wav(0.2, sample_rate=44100, channels=2)
    with TestClient(build_app(fake_registry(provider))) as client:
        response = client.post(
            "/api/voice/transcribe",
            content=recording,
            headers={"content-type": "application/octet-stream; charset=binary"},
        )
    assert response.status_code == 200, response.text
    audio, _, _ = provider.calls[0]
    assert (audio.sample_rate, audio.channels) == (44100, 2)


def test_transcribe_rejects_unsupported_content_type_and_corrupt_wav() -> None:
    provider = FakeProvider()
    with TestClient(build_app(fake_registry(provider))) as client:
        wrong_type = client.post(
            "/api/voice/transcribe",
            content=synthesized_wav(0.1),
            headers={"content-type": "text/plain"},
        )
        corrupt = client.post(
            "/api/voice/transcribe",
            content=b"definitely not a wav",
            headers={"content-type": "audio/wav"},
        )
    assert wrong_type.status_code == 415
    assert wrong_type.json()["detail"]["code"] == "unsupported_audio"
    assert corrupt.status_code == 400
    assert corrupt.json()["detail"]["code"] == "invalid_audio"
    assert provider.calls == []


def test_transcribe_rejects_oversized_and_overlong_recordings() -> None:
    provider = FakeProvider()
    recording = synthesized_wav(0.5)
    with TestClient(build_app(fake_registry(provider), VoiceLimits(max_audio_bytes=512, max_duration_seconds=60))) as client:
        too_large = client.post(
            "/api/voice/transcribe",
            content=recording,
            headers={"content-type": "audio/wav"},
        )
    assert too_large.status_code == 413
    assert too_large.json()["detail"]["code"] == "audio_too_large"

    with TestClient(build_app(fake_registry(provider), VoiceLimits(max_duration_seconds=0.1))) as client:
        too_long = client.post(
            "/api/voice/transcribe",
            content=recording,
            headers={"content-type": "audio/wav"},
        )
    assert too_long.status_code == 413
    assert too_long.json()["detail"]["code"] == "audio_too_long"
    assert provider.calls == []


def test_transcribe_unknown_provider_is_explicit() -> None:
    provider = FakeProvider()
    with TestClient(build_app(fake_registry(provider))) as client:
        response = client.post(
            "/api/voice/transcribe?provider=cloud-missing",
            content=synthesized_wav(0.1),
            headers={"content-type": "audio/wav"},
        )
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["code"] == "provider_unknown"
    assert "cloud-missing" in detail["message"]
    assert provider.calls == []


def test_missing_model_degrades_with_503_model_unavailable(tmp_path: Path) -> None:
    registry = ProviderRegistry(
        [SenseVoiceProvider(tmp_path / "no-model-here")], default_provider="sensevoice-local"
    )
    with TestClient(build_app(registry)) as client:
        response = client.post(
            "/api/voice/transcribe?language=auto",
            content=synthesized_wav(0.3),
            headers={"content-type": "audio/wav"},
        )
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "model_unavailable"
    assert "SenseVoice" in detail["message"]
    assert detail["hint"]
    assert "Traceback" not in response.text


def test_cancelled_provider_maps_to_499_on_the_wire() -> None:
    class CancelledProvider(FakeProvider):
        async def transcribe(self, audio: WavAudio, *, language: str, cancellation: Cancellation) -> TranscriptionResult:
            raise cancelled_error()

    with TestClient(build_app(fake_registry(CancelledProvider()))) as client:
        response = client.post(
            "/api/voice/transcribe",
            content=synthesized_wav(0.2),
            headers={"content-type": "audio/wav"},
        )
    assert response.status_code == 499
    assert response.json()["detail"]["code"] == "cancelled"


def test_unexpected_provider_failure_is_sanitized() -> None:
    class ExplodingProvider(FakeProvider):
        async def transcribe(self, audio: WavAudio, *, language: str, cancellation: Cancellation) -> TranscriptionResult:
            raise RuntimeError("secret backend detail")

    with TestClient(build_app(fake_registry(ExplodingProvider()))) as client:
        response = client.post(
            "/api/voice/transcribe",
            content=synthesized_wav(0.2),
            headers={"content-type": "audio/wav"},
        )
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "transcription_failed"
    assert "RuntimeError" in detail["message"]
    assert "secret backend detail" not in response.text
    assert "Traceback" not in response.text


def test_unsupported_language_is_rejected_before_loading(tmp_path: Path) -> None:
    provider = SenseVoiceProvider(tmp_path / "no-model-here")
    audio = validate_wav(synthesized_wav(0.2))
    with pytest.raises(VoiceError) as rejected:
        asyncio.run(provider.transcribe(audio, language="fr", cancellation=Cancellation()))
    assert rejected.value.code is VoiceErrorCode.UNSUPPORTED_LANGUAGE
    assert rejected.value.status_code == 400


def test_cancelled_token_prevents_inference_even_without_a_model(tmp_path: Path) -> None:
    provider = SenseVoiceProvider(tmp_path / "no-model-here")
    audio = validate_wav(synthesized_wav(0.2))
    cancellation = Cancellation()
    cancellation.cancel("用户取消。")
    with pytest.raises(VoiceError) as aborted:
        asyncio.run(provider.transcribe(audio, language="auto", cancellation=cancellation))
    assert aborted.value.code is VoiceErrorCode.CANCELLED
    assert aborted.value.status_code == 499


def test_disconnect_cancels_in_flight_inference_and_maps_to_499() -> None:
    class WaitingProvider(FakeProvider):
        async def transcribe(
            self,
            audio: WavAudio,
            *,
            language: str,
            cancellation: Cancellation,
        ) -> TranscriptionResult:
            self.calls.append((audio, language, cancellation))
            await cancellation.wait()
            raise cancelled_error()

    waiting = WaitingProvider()
    recording = synthesized_wav(0.2)
    request = FakeRequest(recording, disconnect_after=0)

    async def run() -> None:
        with pytest.raises(VoiceError) as aborted:
            await _transcribe_request(
                request,  # type: ignore[arg-type] - duck-typed test double
                registry=fake_registry(waiting),
                limits=VoiceLimits(),
                language="auto",
            )
        assert aborted.value.code is VoiceErrorCode.CANCELLED
        assert aborted.value.status_code == 499
        assert request.polls >= 1

    asyncio.run(run())
    assert len(waiting.calls) == 1
    assert waiting.calls[0][2].is_cancelled


def test_production_registry_selects_sensevoice_and_degrades_without_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The real dependency seam must build before a model exists.

    ``get_default_registry`` is what ``GET /api/voice/status`` resolves in
    production. Constructing a registry with a default id *before* registering
    that provider raised ``ValueError`` at request time, which no fake-registry
    test could see; the endpoint must instead report the documented 503 state.
    """
    monkeypatch.setenv("ATLAS_VOICE_MODEL_DIR", str(tmp_path / "missing-model"))
    from atlas.voice import registry as registry_module

    registry_module.reset_default_registry()
    try:
        default = registry_module.get_default_registry()
        assert default.default_provider == "sensevoice-local"
        assert default.provider_ids == ["sensevoice-local"]
        status = default.statuses()[0]
        assert status.ready is False
        assert status.hint
    finally:
        registry_module.reset_default_registry()


def test_router_outer_cancellation_also_stops_the_provider() -> None:
    class WaitingProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.stopped = asyncio.Event()

        async def transcribe(self, audio: WavAudio, *, language: str, cancellation: Cancellation) -> TranscriptionResult:
            self.started.set()
            try:
                await asyncio.sleep(3600)
            finally:
                self.stopped.set()
            return TranscriptionResult(text="", provider=self.id, language=language,
                                       audio_seconds=audio.duration_seconds, inference_ms=0)

    async def run() -> None:
        provider = WaitingProvider()
        request = FakeRequest(synthesized_wav(0.2), disconnect_after=None)
        routing = asyncio.create_task(
            _transcribe_request(
                request,  # type: ignore[arg-type] - duck-typed test double
                registry=fake_registry(provider),
                limits=VoiceLimits(),
                language="auto",
            )
        )
        await provider.started.wait()
        routing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await routing
        assert provider.stopped.is_set()

    asyncio.run(run())


def test_provider_busy_after_disconnect_events_are_idempotent() -> None:
    cancellation = Cancellation()
    cancellation.cancel("first")
    cancellation.cancel("second")
    assert cancellation.reason == "first"
    assert cancellation.is_cancelled


def test_clean_transcript_drops_sensevoice_noise() -> None:
    assert clean_transcript("  你好，   世界。 ") == "你好， 世界。"
    assert clean_transcript("sil") == ""
    assert clean_transcript("啊") == ""
    assert clean_transcript("你好你好你好你好") == ""
    assert clean_transcript("嗯") == ""


def _mono(audio: WavAudio) -> list[float]:
    from atlas.voice.wav import decode_pcm16_mono

    return decode_pcm16_mono(audio)


def _wav_with_format(*, sample_rate: int, channels: int, sample_width: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(sample_width)
        audio.setframerate(sample_rate)
        audio.writeframes(b"\x00" * (channels * sample_width * 64))
    return buffer.getvalue()