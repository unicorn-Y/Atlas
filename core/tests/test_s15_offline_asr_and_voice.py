from __future__ import annotations

import asyncio
import io
import math
import struct
import wave
from pathlib import Path

import pytest

from atlas.asr import MODEL_NAME, ASRManager, filter_transcription
from atlas.api import voice_router
from atlas.api.voice_router import VoiceLimits, _transcribe_request
from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import Cancellation, ProviderStatus, TranscriptionResult
from atlas.voice.registry import ProviderRegistry
from atlas.voice.sensevoice import SenseVoiceProvider

pytestmark = pytest.mark.unit


def _wav(*, silence: bool = False, seconds: float = 0.25) -> bytes:
    sample_rate = 16000
    data = bytearray()
    for index in range(round(sample_rate * seconds)):
        sample = 0 if silence else int(0.2 * 32767 * math.sin(2 * math.pi * 440 * index / sample_rate))
        data.extend(struct.pack("<h", sample))
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(data)
    return output.getvalue()


def test_synthesized_wav_is_decoded_locally_and_silence_is_skipped(tmp_path: Path) -> None:
    manager = ASRManager()
    manager.root = tmp_path

    class Recognizer:
        def __init__(self) -> None:
            self.calls = 0

        def create_stream(self):
            self.calls += 1
            return self

        def accept_waveform(self, _sample_rate, samples):
            assert len(samples) == 4000

        @property
        def result(self):
            return type("Result", (), {"text": "你好，Atlas"})()

        def decode_stream(self, _stream):
            return None

    recognizer = Recognizer()
    manager._recognizer = recognizer
    assert manager.transcribe_audio_bytes(_wav()) == "你好，Atlas"
    assert manager.transcribe_audio_bytes(_wav(silence=True)) == ""
    assert recognizer.calls == 1
    assert filter_transcription("sil") == ""


def test_download_failure_is_actionable_and_manager_can_retry(monkeypatch, tmp_path: Path) -> None:
    manager = ASRManager()
    manager.root = tmp_path
    calls = 0

    def download_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("offline")

    monkeypatch.setattr(manager, "_download", download_once)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="模型下载失败"):
            await manager.download()
        assert manager.status()["downloading"] is False
        assert "offline" in manager.status()["detail"]
        # Once a valid set of files is present, the normal readiness check
        # allows callers to recover without re-downloading.
        model = tmp_path / MODEL_NAME / "model.int8.onnx"
        model.parent.mkdir()
        model.write_bytes(b"onnx")
        (model.parent / "tokens.txt").write_text("tokens", encoding="utf-8")
        (tmp_path / "silero_vad.onnx").write_bytes(b"vad")
        assert manager.status()["ready"] is True
        await manager.download()
        assert calls == 1

    asyncio.run(run())


def test_sensevoice_status_rejects_empty_assets_with_retry_hint(tmp_path: Path) -> None:
    provider = SenseVoiceProvider(tmp_path)
    (tmp_path / "model.int8.onnx").write_bytes(b"")
    (tmp_path / "tokens.txt").write_text("", encoding="utf-8")
    status = provider.status()
    assert status.ready is False
    assert status.hint and "重新下载" in status.hint


class _Request:
    def __init__(self) -> None:
        self.headers = {"content-type": "audio/wav", "content-length": str(len(_wav()))}

    async def body(self) -> bytes:
        return _wav()

    async def is_disconnected(self) -> bool:
        return False


class _SlowProvider:
    id = "slow"

    def status(self) -> ProviderStatus:
        return ProviderStatus(provider=self.id, ready=True, detail="test")

    async def transcribe(self, _audio, *, language: str, cancellation: Cancellation) -> TranscriptionResult:
        await asyncio.sleep(1)
        return TranscriptionResult(text="", provider=self.id, language=language, audio_seconds=0.25, inference_ms=1000)


def test_voice_request_stops_a_slow_segment(monkeypatch) -> None:
    monkeypatch.setattr(voice_router, "_SEGMENT_RECOGNITION_TIMEOUT_SECONDS", 0.01)
    registry = ProviderRegistry([_SlowProvider()], default_provider="slow")

    async def run() -> None:
        with pytest.raises(VoiceError) as timed_out:
            await _transcribe_request(
                _Request(), registry=registry, limits=VoiceLimits(), language="auto"
            )
        assert timed_out.value.status_code == 504
        assert timed_out.value.code is VoiceErrorCode.TRANSCRIPTION_FAILED
        assert "重试" in (timed_out.value.hint or "")

    asyncio.run(run())
