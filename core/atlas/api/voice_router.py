"""``POST /api/voice/transcribe`` and readiness for PACK-35.

Wire contract (kept in sync with ``frontend/src/renderer/components/voiceInput``):

* request body is raw WAV bytes with ``Content-Type: audio/wav`` (no multipart),
  ``?language=auto|zh|en|yue|ja|ko`` and optional ``?provider=``;
* success is 200 ``{text, provider, language, audio_seconds, inference_ms}``;
* rejection is a 4xx/5xx whose ``detail`` is ``{code, message, hint?}`` with one
  of :class:`atlas.voice.errors.VoiceErrorCode` — a missing model is 503
  ``model_unavailable``, never a 500 traceback and never an empty transcript.

The router is intentionally not mounted here; the application factory owns
``include_router(voice_router)``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.requests import ClientDisconnect

from atlas.voice.errors import VoiceError, VoiceErrorCode, cancelled_error
from atlas.voice.protocol import Cancellation, TranscriptionResult
from atlas.voice.registry import ProviderRegistry, get_default_registry
from atlas.voice.sensevoice import SENSEVOICE_LANGUAGES
from atlas.voice.wav import (
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_MAX_DURATION_SECONDS,
    SUPPORTED_CONTENT_TYPES,
    validate_wav,
)

router = APIRouter(prefix="/api/voice", tags=["voice"])

_DISCONNECT_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class VoiceLimits:
    """Per-deployment intake bounds; overridable through FastAPI dependencies."""

    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES
    max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_audio_bytes": self.max_audio_bytes,
            "max_duration_seconds": self.max_duration_seconds,
        }


def _env_int(name: str, fallback: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def _env_float(name: str, fallback: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def get_voice_limits() -> VoiceLimits:
    """Current deployment limits (env-tunable, sane defaults for a voice note)."""
    return VoiceLimits(
        max_audio_bytes=_env_int("ATLAS_VOICE_MAX_AUDIO_BYTES", DEFAULT_MAX_AUDIO_BYTES),
        max_duration_seconds=_env_float("ATLAS_VOICE_MAX_DURATION_SECONDS", DEFAULT_MAX_DURATION_SECONDS),
    )


def get_registry() -> ProviderRegistry:
    """FastAPI dependency seam; tests override it with a fake-provider registry."""
    return get_default_registry()


@router.get("/status")
def voice_status(
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    limits: Annotated[VoiceLimits, Depends(get_voice_limits)],
) -> dict[str, Any]:
    """Provider readiness plus the limits the renderer should mirror."""
    statuses = registry.statuses()
    return {
        "default_provider": registry.default_provider,
        "providers": [status.to_dict() for status in statuses],
        "supported_languages": list(SENSEVOICE_LANGUAGES),
        "accepted_content_types": sorted(SUPPORTED_CONTENT_TYPES),
        **limits.to_dict(),
    }


@router.post("/transcribe")
async def transcribe(
    request: Request,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    limits: Annotated[VoiceLimits, Depends(get_voice_limits)],
    language: str = Query("auto", max_length=16),
    provider: str | None = Query(None, max_length=160),
) -> dict[str, Any]:
    """Validate one recording and return its transcript, or a diagnosable error."""
    try:
        result = await _transcribe_request(
            request,
            registry=registry,
            limits=limits,
            language=language,
            provider_id=provider,
        )
    except VoiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_detail()) from exc
    return result.to_dict()


async def _transcribe_request(
    request: Request,
    *,
    registry: ProviderRegistry,
    limits: VoiceLimits,
    language: str,
    provider_id: str | None = None,
) -> TranscriptionResult:
    """Body validation, provider resolution, and disconnect-aware execution."""
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in SUPPORTED_CONTENT_TYPES:
        raise VoiceError(
            VoiceErrorCode.UNSUPPORTED_AUDIO,
            f"不支持的 Content-Type：{content_type or '缺失'}。",
            status_code=415,
            hint="请以 audio/wav 发送单声道 16 kHz PCM16 WAV 字节。",
        )
    declared = _content_length(request.headers.get("content-length"))
    if declared is not None and declared > limits.max_audio_bytes:
        raise VoiceError(
            VoiceErrorCode.AUDIO_TOO_LARGE,
            f"录音大小 {declared} 字节超过上限 {limits.max_audio_bytes} 字节。",
            status_code=413,
            hint="请缩短录音后重试。",
        )
    try:
        payload = await request.body()
    except ClientDisconnect as exc:
        raise cancelled_error("客户端在发送音频时断开。") from exc
    audio = validate_wav(
        payload,
        max_audio_bytes=limits.max_audio_bytes,
        max_duration_seconds=limits.max_duration_seconds,
    )
    selected = registry.get(provider_id)

    cancellation = Cancellation()
    task = asyncio.create_task(
        selected.transcribe(audio, language=language, cancellation=cancellation)
    )
    watcher = asyncio.create_task(_watch_disconnect(request, cancellation, task))
    try:
        result = await task
    except asyncio.CancelledError:
        if cancellation.is_cancelled:
            raise cancelled_error() from None
        raise
    except VoiceError:
        raise
    except Exception as exc:  # noqa: BLE001 - sanitize provider failure for the wire
        raise VoiceError(
            VoiceErrorCode.TRANSCRIPTION_FAILED,
            f"语音识别失败：{type(exc).__name__}",
            status_code=500,
            hint="请查看后端日志获取提供方细节。",
        ) from exc
    finally:
        # An outer task cancellation (server shutdown, transport abort) must not
        # leave native inference running: cancel the provider task too and wait
        # for its cleanup, without replacing the exception already propagating.
        pending = not task.done()
        if pending:
            task.cancel()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        if pending:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
    return result


async def _watch_disconnect(
    request: Request,
    cancellation: Cancellation,
    task: asyncio.Task[TranscriptionResult],
) -> None:
    """Cancel inference when the client stops listening (browser cancel/close)."""
    try:
        while not await request.is_disconnected():
            await asyncio.sleep(_DISCONNECT_POLL_SECONDS)
    except Exception:  # noqa: BLE001 - a closed transport is itself a disconnect
        return
    cancellation.cancel("客户端已断开，语音识别已取消。")
    task.cancel()


def _content_length(value: str | None) -> int | None:
    if not value:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None


__all__ = ["VoiceLimits", "get_registry", "get_voice_limits", "router"]