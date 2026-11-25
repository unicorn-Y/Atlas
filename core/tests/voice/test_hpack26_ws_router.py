"""HPACK-26: ``WS /api/voice/stream`` wire contract on a standalone FastAPI app.

The client is Starlette's real ``TestClient`` (a real in-process WebSocket), the
providers are real in-process classes, and disconnect cancellation is proven
with a threading ``Event`` the server session sets when ``cancel`` runs.
"""

from __future__ import annotations

import asyncio
import base64
import math
import struct
import threading

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from atlas.api import voice_router as voice_router_module
from atlas.api.voice_router import VoiceLimits, get_lease_manager, get_registry, get_voice_limits
from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import (
    FINAL_EVENT,
    PARTIAL_EVENT,
    Cancellation,
    ProviderStatus,
    StreamEvent,
    TranscriptionResult,
)
from atlas.voice.registry import ProviderRegistry
from atlas.voice.stt_lease import SttLeaseManager
from atlas.voice.wav import WavAudio, encode_wav_pcm16

pytestmark = pytest.mark.unit


def pcm16_chunk(samples: int, *, sample_rate: int = 16000) -> bytes:
    payload = bytearray()
    for index in range(samples):
        value = int(0.25 * 32767 * math.sin(2 * math.pi * 440.0 * index / sample_rate))
        payload += struct.pack("<h", value)
    return bytes(payload)


class FakeStreamSession:
    """Real session: a partial per non-empty feed, one final on finish."""

    CLOSED = object()

    def __init__(
        self,
        provider: FakeStreamingProvider,
        *,
        language: str,
        cancellation: Cancellation,
        sample_rate: int,
        max_audio_bytes: int,
    ) -> None:
        self.provider = provider
        self.language = language
        self.cancellation = cancellation
        self.sample_rate = sample_rate
        self.max_audio_bytes = max_audio_bytes
        self._queue: asyncio.Queue = asyncio.Queue()
        self.seq = 0
        self.revision = 0
        self.total_bytes = 0
        self.last_text = ""
        self.final: StreamEvent | None = None
        self.cancelled = False
        self.finished = False
        self.closed = False
        self.cancel_event = threading.Event()
        self.feed_lengths: list[int] = []

    @property
    def audio_seconds(self) -> float:
        return self.total_bytes / (self.sample_rate * 2)

    def feed(self, chunk: bytes) -> None:
        if self.cancelled or self.cancellation.is_cancelled:
            raise VoiceError(VoiceErrorCode.CANCELLED, "语音流已取消。", status_code=499)
        if self.finished:
            raise VoiceError(VoiceErrorCode.INVALID_AUDIO, "语音流已结束。", status_code=400)
        if not chunk:
            return
        if len(chunk) % 2:
            raise VoiceError(VoiceErrorCode.INVALID_AUDIO, "奇数长度 PCM16。", status_code=400)
        if self.total_bytes + len(chunk) > self.max_audio_bytes:
            raise VoiceError(
                VoiceErrorCode.AUDIO_TOO_LARGE, "流式音频超过上限。", status_code=413
            )
        self.feed_lengths.append(len(chunk))
        self.total_bytes += len(chunk)
        text = f"已听{self.total_bytes}字节"
        if text != self.last_text:
            self.last_text = text
            self._queue.put_nowait(
                StreamEvent(
                    type=PARTIAL_EVENT,
                    seq=self.seq,
                    text=text,
                    revision=self.revision,
                    audio_seconds=self.audio_seconds,
                    provider=self.provider.id,
                )
            )
            self.seq += 1
            self.revision += 1

    async def next_event(self, timeout: float | None = None) -> StreamEvent | None:
        if timeout is not None:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout)
            except TimeoutError:
                return None
        else:
            item = await self._queue.get()
        return None if item is self.CLOSED else item

    async def finish(self) -> StreamEvent:
        if self.cancelled or self.cancellation.is_cancelled:
            raise VoiceError(VoiceErrorCode.CANCELLED, "语音流已取消。", status_code=499)
        if self.final is not None:
            return self.final
        self.finished = True
        self.final = StreamEvent(
            type=FINAL_EVENT,
            seq=self.seq,
            text=f"最终{self.total_bytes}字节",
            revision=self.revision,
            audio_seconds=self.audio_seconds,
            language=self.language,
            provider=self.provider.id,
            inference_ms=3,
        )
        self.seq += 1
        self._queue.put_nowait(self.final)
        self._queue.put_nowait(self.CLOSED)
        return self.final

    def cancel(self, reason: str = "") -> None:
        if self.cancelled:
            self.cancel_event.set()
            return
        self.cancelled = True
        self.cancellation.cancel(reason or "语音流已取消。")
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._queue.put_nowait(self.CLOSED)
        self.cancel_event.set()

    async def close(self) -> None:
        self.closed = True
        self.cancel("语音流已关闭。")


class FakeStreamingProvider:
    """Implements both the batch and the streaming seams (structural fake)."""

    id = "fake-stream"

    def __init__(self) -> None:
        self.sessions: list[FakeStreamSession] = []
        self.transcribe_calls: list[tuple[int, str]] = []

    def status(self) -> ProviderStatus:
        return ProviderStatus(
            provider=self.id, ready=True, detail="测试用流式提供方。", model="fake"
        )

    def open_stream(
        self,
        *,
        language: str = "auto",
        cancellation: Cancellation | None = None,
        sample_rate: int = 16000,
        provider: str | None = None,
        max_audio_bytes: int = 10 * 1024 * 1024,
        max_duration_seconds: float = 60.0,
    ) -> FakeStreamSession:
        session = FakeStreamSession(
            self,
            language=language,
            cancellation=cancellation or Cancellation(),
            sample_rate=sample_rate,
            max_audio_bytes=max_audio_bytes,
        )
        self.sessions.append(session)
        return session

    async def transcribe(
        self, audio: WavAudio, *, language: str, cancellation: Cancellation
    ) -> TranscriptionResult:
        self.transcribe_calls.append((len(audio.data), language))
        cancellation.raise_if_cancelled()
        return TranscriptionResult(
            text="批量转写",
            provider=self.id,
            language=language,
            audio_seconds=audio.duration_seconds,
            inference_ms=2,
        )

    async def close(self) -> None:
        return None


class BatchOnlyProvider:
    """Batch provider without ``open_stream``: the registry must wrap it lazily."""

    id = "batch-only"

    def __init__(self) -> None:
        self.calls: list[int] = []

    def status(self) -> ProviderStatus:
        return ProviderStatus(
            provider=self.id, ready=True, detail="测试用批式提供方。", model="fake"
        )

    async def transcribe(
        self, audio: WavAudio, *, language: str, cancellation: Cancellation
    ) -> TranscriptionResult:
        self.calls.append(len(audio.data))
        cancellation.raise_if_cancelled()
        return TranscriptionResult(
            text=f"批式{len(audio.data)}",
            provider=self.id,
            language=language,
            audio_seconds=audio.duration_seconds,
            inference_ms=4,
        )

    async def close(self) -> None:
        return None


def build_app(
    provider,
    *,
    limits: VoiceLimits | None = None,
    leases: SttLeaseManager | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(voice_router_module.router)
    registry = ProviderRegistry([provider], default_provider=provider.id)
    app.dependency_overrides[get_registry] = lambda: registry
    if limits is not None:
        app.dependency_overrides[get_voice_limits] = lambda: limits
    app.dependency_overrides[get_lease_manager] = lambda: leases or SttLeaseManager()
    return app


def _drain_until_final(ws, *, max_frames: int = 5) -> list[dict]:
    frames: list[dict] = []
    for _ in range(max_frames):
        frame = ws.receive_json()
        frames.append(frame)
        if frame["type"] in ("final", "error"):
            return frames
    raise AssertionError(f"no final/error frame within {max_frames} frames: {frames}")


# ── streaming happy paths ───────────────────────────────────────────────


def test_ws_stream_start_partials_stop_and_final() -> None:
    provider = FakeStreamingProvider()
    manager = SttLeaseManager()
    app = build_app(provider, leases=manager)
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start", "language": "zh", "sample_rate": 16000})
            ready = ws.receive_json()
            assert ready["type"] == "ready"
            assert ready["provider"] == "fake-stream"
            assert ready["language"] == "zh"
            assert ready["format"] == "pcm16"
            assert ready["sample_rate"] == 16000
            assert ready["max_audio_bytes"] > 0
            assert ready["max_duration_seconds"] > 0
            assert ready["session_id"].startswith("ws-")

            for _ in range(3):
                ws.send_bytes(pcm16_chunk(80))
            partials = [ws.receive_json() for _ in range(3)]
            assert [frame["type"] for frame in partials] == ["partial"] * 3
            assert [frame["seq"] for frame in partials] == [0, 1, 2]
            assert [frame["revision"] for frame in partials] == [0, 1, 2]
            assert [frame["text"] for frame in partials] == [
                "已听160字节",
                "已听320字节",
                "已听480字节",
            ]
            assert all("language" not in frame for frame in partials)

            ws.send_json({"type": "stop"})
            final = ws.receive_json()
            assert final["type"] == "final"
            assert final["seq"] == 3
            assert final["revision"] == 3
            assert final["text"] == "最终480字节"
            assert final["language"] == "zh"
            assert final["provider"] == "fake-stream"
            assert final["inference_ms"] == 3
            assert final["audio_seconds"] == pytest.approx(480 / 32000)
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    # Normal stop released the session lease.
    assert manager.status()["total"] == 0
    assert provider.sessions[0].cancelled is True


def test_ws_text_audio_frames_and_stop_without_audio() -> None:
    provider = FakeStreamingProvider()
    app = build_app(provider)
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            encoded = base64.b64encode(pcm16_chunk(80)).decode("ascii")
            ws.send_json({"type": "audio", "data": encoded})
            partial = ws.receive_json()
            assert partial["type"] == "partial" and partial["text"] == "已听160字节"
            ws.send_json({"type": "stop"})
            final = ws.receive_json()
            assert final["type"] == "final"
            assert final["text"] == "最终160字节"
            assert provider.sessions[0].feed_lengths == [160]

        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "stop"})
            final = ws.receive_json()
            assert final["type"] == "final"
            assert final["seq"] == 0 and final["revision"] == 0
            assert final["text"] == "最终0字节"
            assert final["audio_seconds"] == 0.0
            assert provider.sessions[1].feed_lengths == []


def test_ws_empty_chunks_and_empty_base64_are_ignored() -> None:
    provider = FakeStreamingProvider()
    app = build_app(provider)
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(b"")
            ws.send_json({"type": "audio", "data": ""})
            ws.send_json({"type": "stop"})
            final = ws.receive_json()
            assert final["type"] == "final"
            assert final["text"] == "最终0字节"
            assert provider.sessions[0].feed_lengths == []


def test_ws_disconnect_cancels_provider_stream_and_lease() -> None:
    provider = FakeStreamingProvider()
    manager = SttLeaseManager()
    app = build_app(provider, leases=manager)
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream?session_id=disc-1") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(pcm16_chunk(80))
            # The server session exists as soon as the ready frame was observed.
            session = provider.sessions[0]
        # Leaving the block closes the socket; the router must cancel the lease.
        assert session.cancel_event.wait(2.0) is True
    assert session.cancelled is True
    assert session.cancellation.is_cancelled
    assert manager.status()["active"] == 0


# ── protocol violations ────────────────────────────────────────────────


def _expect_error_and_close(ws, code: str) -> dict:
    frame = ws.receive_json()
    assert frame["type"] == "error", frame
    assert frame["code"] == code
    assert frame["message"]
    with pytest.raises(WebSocketDisconnect):
        ws.receive_json()
    return frame


def test_ws_audio_before_start_is_rejected() -> None:
    provider = FakeStreamingProvider()
    with TestClient(build_app(provider)) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_bytes(pcm16_chunk(10))
            _expect_error_and_close(ws, VoiceErrorCode.INVALID_AUDIO.value)
    assert provider.sessions == []


def test_ws_duplicate_start_and_unknown_type_are_rejected() -> None:
    provider = FakeStreamingProvider()
    with TestClient(build_app(provider)) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "start"})
            _expect_error_and_close(ws, VoiceErrorCode.INVALID_AUDIO.value)

        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "pause"})
            _expect_error_and_close(ws, VoiceErrorCode.INVALID_AUDIO.value)


def test_ws_bad_json_bad_base64_and_bad_format_are_diagnosable() -> None:
    provider = FakeStreamingProvider()
    with TestClient(build_app(provider)) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_text("not-json")
            _expect_error_and_close(ws, VoiceErrorCode.INVALID_AUDIO.value)

        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "audio", "data": "%%%not-base64%%%"})
            _expect_error_and_close(ws, VoiceErrorCode.INVALID_AUDIO.value)

        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start", "format": "opus"})
            frame = _expect_error_and_close(ws, VoiceErrorCode.UNSUPPORTED_AUDIO.value)
            assert frame["hint"]

        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start", "sample_rate": 12345})
            _expect_error_and_close(ws, VoiceErrorCode.UNSUPPORTED_AUDIO.value)


def test_ws_unknown_provider_is_a_provider_unknown_error() -> None:
    provider = FakeStreamingProvider()
    with TestClient(build_app(provider)) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start", "provider": "cloud-missing"})
            frame = _expect_error_and_close(ws, VoiceErrorCode.PROVIDER_UNKNOWN.value)
            assert "cloud-missing" in frame["message"]


def test_ws_session_id_conflict_is_lease_conflict() -> None:
    provider = FakeStreamingProvider()
    manager = SttLeaseManager()
    pre_acquired = manager.acquire("dup-session", provider_id=provider.id)
    try:
        with TestClient(build_app(provider, leases=manager)) as client:
            with client.websocket_connect("/api/voice/stream?session_id=dup-session") as ws:
                ws.send_json({"type": "start"})
                frame = _expect_error_and_close(ws, "lease_conflict")
                assert "dup-session" in frame["message"]
    finally:
        manager.release(pre_acquired.lease_id)
    assert provider.sessions == []


# ── batch-backed wrapper through the registry ──────────────────────────


def test_ws_batch_only_provider_is_wrapped_and_streams_one_final() -> None:
    provider = BatchOnlyProvider()
    app = build_app(
        provider, limits=VoiceLimits(max_audio_bytes=1024 * 1024, max_duration_seconds=60)
    )
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start", "language": "zh"})
            ready = ws.receive_json()
            assert ready["provider"] == "batch-only"
            ws.send_bytes(pcm16_chunk(1600))  # 3200 bytes = one wrapped partial block
            ws.send_json({"type": "stop"})
            frames = _drain_until_final(ws)
            final = frames[-1]
            assert final["type"] == "final"
            assert final["text"] == "批式3200"
            assert final["provider"] == "batch-only"
            assert final["language"] == "zh"
            assert final["audio_seconds"] == pytest.approx(0.1)
            assert final["inference_ms"] == 4
            if len(frames) > 1:
                assert frames[0]["type"] == "partial"
                assert frames[0]["text"] == "批式3200"
                assert frames[0]["seq"] == 0
                assert final["seq"] == 1
    assert provider.calls[-1] == 3200


def test_ws_wrapper_enforces_stream_byte_limit_with_error_frame() -> None:
    provider = BatchOnlyProvider()
    app = build_app(provider, limits=VoiceLimits(max_audio_bytes=1024, max_duration_seconds=60))
    with TestClient(app) as client:
        with client.websocket_connect("/api/voice/stream") as ws:
            ws.send_json({"type": "start"})
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(pcm16_chunk(1024))  # 2048 bytes > 1024 limit
            frame = _expect_error_and_close(ws, VoiceErrorCode.AUDIO_TOO_LARGE.value)
            assert frame["hint"]
    assert provider.calls == []


# ── the batch endpoints are unchanged ──────────────────────────────────


def test_post_transcribe_still_returns_the_batch_envelope() -> None:
    provider = FakeStreamingProvider()
    recording = encode_wav_pcm16([0.0] * 8000, 16000)
    with TestClient(build_app(provider)) as client:
        response = client.post(
            "/api/voice/transcribe?language=zh",
            content=recording,
            headers={"content-type": "audio/wav"},
        )
        wrong_type = client.post(
            "/api/voice/transcribe",
            content=recording,
            headers={"content-type": "text/plain"},
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "text": "批量转写",
        "provider": "fake-stream",
        "language": "zh",
        "audio_seconds": 0.5,
        "inference_ms": 2,
    }
    assert provider.transcribe_calls == [(16000, "zh")]
    assert wrong_type.status_code == 415
    assert wrong_type.json()["detail"]["code"] == "unsupported_audio"
    assert provider.transcribe_calls == [(16000, "zh")]
