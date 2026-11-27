"""``/api/voice/*``: bounded batch transcription plus live streaming for PACK-35/HPACK-26.

Batch wire contract (kept in sync with ``frontend/src/renderer/components/voiceInput``):

* request body is raw WAV bytes with ``Content-Type: audio/wav`` (no multipart),
  ``?language=auto|zh|en|yue|ja|ko`` and optional ``?provider=``;
* success is 200 ``{text, provider, language, audio_seconds, inference_ms}``;
* rejection is a 4xx/5xx whose ``detail`` is ``{code, message, hint?}`` with one
  of :class:`atlas.voice.errors.VoiceErrorCode` — a missing model is 503
  ``model_unavailable``, never a 500 traceback and never an empty transcript.

Live wire contract — ``WS /api/voice/stream`` (front-end integration surface):

1. Client opens the socket (optional ``?session_id=<id>``, default ``ws-<uuid>``)
   and sends exactly one JSON start frame first::

       {"type": "start", "language": "auto", "provider": null,
        "sample_rate": 16000, "format": "pcm16"}

   ``language`` defaults to ``"auto"`` (SenseVoice accepts ``auto|zh|en|yue|ja|ko``),
   ``sample_rate`` defaults to 16000 and must be one the batch endpoint accepts,
   ``format`` must be ``"pcm16"`` (16 bit signed little-endian, one channel).
2. Server answers ``{"type": "ready", "session_id": ..., "provider": ...,
   "language": ..., "format": "pcm16", "sample_rate": ..., "max_audio_bytes": ...,
   "max_duration_seconds": ...}``. Audio is only accepted after this frame.
3. Client streams audio as binary frames containing raw PCM16 mono little-endian
   chunks of any even length, or as text frames
   ``{"type": "audio", "data": "<base64 PCM16>"}``. Empty chunks are ignored.
4. Server pushes, in order, ``{"type": "partial", "seq": n, "revision": r,
   "text": ..., "audio_seconds": ...}`` frames while the user speaks, then
   exactly one ``{"type": "final", "seq": n, "revision": r, "text": ...,
   "language": ..., "provider": ..., "audio_seconds": ...,
   "inference_ms": ...}`` frame. ``seq`` starts at 0 and increments by one per
   frame (partials and final share the counter); partial revisions increment per
   distinct transcript; the final is always the last event.
5. Client sends ``{"type": "stop"}`` to finish; server emits the final frame and
   closes. Closing the socket, cancelling the server task, or a transport error
   cancels the provider stream immediately (a cooperative token plus task
   cancellation via :class:`atlas.voice.stt_lease.SttLeaseManager`).
6. Any violation (audio before start, duplicate start, unknown ``type``,
   non-JSON text frame, bad base64, oversized/overlong audio, unknown provider)
   is answered with ``{"type": "error", "code": <VoiceErrorCode>, "message": ...,
   "hint": ...?}`` and the socket closes. A second connection for a session that
   is already streaming gets ``code: "lease_conflict"``.

The router is intentionally not mounted here; the application factory owns
``include_router(voice_router)``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import inspect
import json
import os
import uuid
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from starlette.requests import ClientDisconnect

from atlas.voice.errors import VoiceError, VoiceErrorCode, cancelled_error
from atlas.voice.protocol import Cancellation, TranscriptionResult
from atlas.voice.registry import ProviderRegistry, get_default_registry
from atlas.voice.sensevoice import SENSEVOICE_LANGUAGES
from atlas.voice.stt_lease import SttLeaseManager, SttStreamLease
from atlas.voice.wav import (
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_MAX_DURATION_SECONDS,
    SUPPORTED_CONTENT_TYPES,
    SUPPORTED_SAMPLE_RATES,
    validate_wav,
)

router = APIRouter(prefix="/api/voice", tags=["voice"])

_DISCONNECT_POLL_SECONDS = 0.05

# Live-stream teardown bounds: long enough for a provider to unwind at a
# checkpoint, short enough that a dead transport never wedges the router.
_STREAM_PUMP_DRAIN_SECONDS = 5.0
_STREAM_SESSION_CLOSE_SECONDS = 5.0
_STREAM_FORMAT_PCM16 = "pcm16"
_STREAM_DEFAULT_SAMPLE_RATE = 16000
_STREAM_MAX_SESSION_ID_LENGTH = 160
_STREAM_MAX_PROVIDER_LENGTH = 160
_STREAM_MAX_LANGUAGE_LENGTH = 16
_SEGMENT_RECOGNITION_TIMEOUT_SECONDS = 20.0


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
        max_duration_seconds=_env_float(
            "ATLAS_VOICE_MAX_DURATION_SECONDS", DEFAULT_MAX_DURATION_SECONDS
        ),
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
        result = await asyncio.wait_for(task, timeout=_SEGMENT_RECOGNITION_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        if cancellation.is_cancelled:
            raise cancelled_error() from None
        raise
    except VoiceError:
        raise
    except TimeoutError as exc:
        cancellation.cancel("语音分段识别超时。")
        raise VoiceError(
            VoiceErrorCode.TRANSCRIPTION_FAILED,
            f"语音识别超过 {_SEGMENT_RECOGNITION_TIMEOUT_SECONDS:g} 秒，已停止本次识别。",
            status_code=504,
            hint="请缩短录音，或检查本地模型是否完整后重试。",
        ) from exc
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


# ── live streaming (HPACK-26) ────────────────────────────────────────────

_LEASE_MANAGER: SttLeaseManager | None = None


def get_lease_manager() -> SttLeaseManager:
    """Process-wide streaming lease roster (dependency seam for tests)."""
    global _LEASE_MANAGER
    if _LEASE_MANAGER is None:
        _LEASE_MANAGER = SttLeaseManager()
    return _LEASE_MANAGER


def reset_lease_manager() -> None:
    """Test seam: forget the process-wide lease manager (cancels nothing)."""
    global _LEASE_MANAGER
    _LEASE_MANAGER = None


@dataclass(frozen=True)
class _StreamStart:
    language: str
    provider: str | None
    sample_rate: int


@dataclass
class _VoiceStreamState:
    """Per-connection teardown state; every path funnels through :meth:`shutdown`."""

    session_id: str
    leases: SttLeaseManager
    lease: SttStreamLease | None = None
    session: Any = None
    pump: asyncio.Task[None] | None = None

    async def stop_pump(self) -> None:
        """Cancel the sender task so no frame races the error reply."""
        pump = self.pump
        self.pump = None
        if pump is None:
            return
        if not pump.done():
            pump.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump

    async def drain_pump(self, timeout: float = _STREAM_PUMP_DRAIN_SECONDS) -> None:
        """Wait (bounded) until the sender forwarded the final frame and exited."""
        pump = self.pump
        self.pump = None
        if pump is None:
            return
        try:
            await asyncio.wait_for(pump, timeout)
        except TimeoutError:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump
        except asyncio.CancelledError:
            if not pump.done():
                pump.cancel()
            raise

    async def shutdown(self, reason: str = "语音流连接已结束。") -> None:
        """Cancel lease + session + pump, then forget the lease (idempotent).

        Awaits are individually suppressed so an already-cancelled outer task
        still performs the synchronous cancels and then re-raises its own
        ``CancelledError`` instead of leaking background work.
        """
        lease, session, pump = self.lease, self.session, self.pump
        self.lease = None
        self.session = None
        self.pump = None
        if lease is not None:
            lease.cancel(reason)
        if session is not None:
            session.cancel(reason)
        if pump is not None:
            if not pump.done():
                pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(pump, _STREAM_PUMP_DRAIN_SECONDS)
        if session is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await _close_session(session)
        if lease is not None:
            self.leases.release(lease.lease_id)


@router.websocket("/stream")
async def voice_stream(
    ws: WebSocket,
    registry: Annotated[ProviderRegistry, Depends(get_registry)],
    limits: Annotated[VoiceLimits, Depends(get_voice_limits)],
    leases: Annotated[SttLeaseManager, Depends(get_lease_manager)],
    session_id: str | None = Query(None),
) -> None:
    """Live PCM16 transcription; the module docstring is the wire contract."""
    await ws.accept()
    state = _VoiceStreamState(
        session_id=(session_id or "").strip() or f"ws-{uuid.uuid4()}",
        leases=leases,
    )
    try:
        await _serve_voice_stream(
            ws, registry=registry, limits=limits, leases=leases, state=state
        )
    except WebSocketDisconnect:
        # The client went away: teardown below cancels the provider stream.
        pass
    except VoiceError as exc:
        await state.stop_pump()
        await _send_stream_error(ws, exc)
    finally:
        await state.shutdown()


async def _serve_voice_stream(
    ws: WebSocket,
    *,
    registry: ProviderRegistry,
    limits: VoiceLimits,
    leases: SttLeaseManager,
    state: _VoiceStreamState,
) -> None:
    """Handshake → lease → ready → audio loop → final → lease release."""
    if len(state.session_id) > _STREAM_MAX_SESSION_ID_LENGTH:
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO,
            f"session_id 长度 {len(state.session_id)} 超过上限 {_STREAM_MAX_SESSION_ID_LENGTH}。",
            status_code=400,
        )
    leases.expire_idle()
    start = await _read_stream_start(ws)
    streaming = registry.get_streaming(start.provider)
    cancellation = Cancellation()
    lease = leases.acquire(
        state.session_id,
        provider_id=getattr(streaming, "id", None) or (start.provider or ""),
        cancellation=cancellation,
    )
    state.lease = lease
    try:
        opened = streaming.open_stream(
            language=start.language,
            cancellation=cancellation,
            sample_rate=start.sample_rate,
            provider=start.provider,
            max_audio_bytes=limits.max_audio_bytes,
            max_duration_seconds=limits.max_duration_seconds,
        )
        session = await _maybe_await(opened)
    except BaseException:
        # Opening failed before the session existed: the lease must not leak.
        leases.release(lease.lease_id)
        state.lease = None
        raise
    state.session = session

    pump = asyncio.create_task(_stream_pump(ws, session))
    state.pump = pump
    lease.task = pump
    await ws.send_json({
        "type": "ready",
        "session_id": state.session_id,
        "provider": getattr(streaming, "id", None) or "",
        "language": start.language,
        "format": _STREAM_FORMAT_PCM16,
        "sample_rate": start.sample_rate,
        **limits.to_dict(),
    })

    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code") or 1000)
        payload = message.get("bytes")
        if payload is not None:
            await _stream_feed(session, bytes(payload), leases, lease)
            continue
        text = message.get("text")
        if text is None:
            continue
        frame = _decode_stream_frame(text)
        frame_type = frame.get("type")
        if frame_type == "audio":
            await _stream_feed(session, _decode_audio_frame(frame), leases, lease)
        elif frame_type == "stop":
            break
        elif frame_type == "start":
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO, "重复的 start 帧。", status_code=400
            )
        else:
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO,
                f"未知的帧类型：{frame_type!r}。",
                status_code=400,
                hint="可用帧：start（首个）、audio、stop。",
            )

    # Normal completion: the final is authoritative, so it is produced (and
    # queued) before the lease is cancelled; cancellation only stops leftovers.
    try:
        await asyncio.wait_for(
            _maybe_await(session.finish()), timeout=_SEGMENT_RECOGNITION_TIMEOUT_SECONDS
        )
    except TimeoutError as exc:
        raise VoiceError(
            VoiceErrorCode.TRANSCRIPTION_FAILED,
            "语音最终分段识别超时，已停止本次识别。",
            status_code=504,
            hint="请缩短录音，或检查本地模型是否完整后重试。",
        ) from exc
    await state.drain_pump()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await _close_session(session)
    state.session = None
    lease.cancel("客户端请求停止语音流。")
    leases.release(lease.lease_id)
    state.lease = None
    await _safe_close(ws)


async def _stream_pump(ws: WebSocket, session: Any) -> None:
    """Single sender: every event (partials and the final) goes through here."""
    try:
        while True:
            event = session.next_event()
            if inspect.isawaitable(event):
                event = await event
            if event is None:
                return
            await ws.send_json(event.to_dict())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a closed transport ends the pump silently
        return


async def _stream_feed(
    session: Any,
    chunk: bytes,
    leases: SttLeaseManager,
    lease: SttStreamLease,
) -> None:
    if not chunk:
        return
    leases.touch(lease.lease_id)
    try:
        await asyncio.wait_for(
            _maybe_await(session.feed(chunk)), timeout=_SEGMENT_RECOGNITION_TIMEOUT_SECONDS
        )
    except TimeoutError as exc:
        raise VoiceError(
            VoiceErrorCode.TRANSCRIPTION_FAILED,
            "语音分段识别超时，已停止本次识别。",
            status_code=504,
            hint="请缩短录音，或检查本地模型是否完整后重试。",
        ) from exc


async def _read_stream_start(ws: WebSocket) -> _StreamStart:
    """The first frame must be the one ``start`` JSON object."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code") or 1000)
    if message.get("bytes") is not None:
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO,
            "第一个音频帧之前必须发送 start JSON 帧。",
            status_code=400,
            hint='首帧应为 {"type":"start"}。',
        )
    text = message.get("text")
    if text is None:
        raise VoiceError(VoiceErrorCode.INVALID_AUDIO, "无法识别的首帧。", status_code=400)
    frame = _decode_stream_frame(text)
    if frame.get("type") != "start":
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO,
            "首个 JSON 帧必须是 start。",
            status_code=400,
            hint='首帧应为 {"type":"start","language":"auto","sample_rate":16000}。',
        )
    language = frame.get("language", "auto")
    if language is None:
        language = "auto"
    if not isinstance(language, str):
        raise VoiceError(
            VoiceErrorCode.UNSUPPORTED_LANGUAGE, "language 必须是字符串。", status_code=400
        )
    language = language.strip() or "auto"
    if len(language) > _STREAM_MAX_LANGUAGE_LENGTH:
        raise VoiceError(
            VoiceErrorCode.UNSUPPORTED_LANGUAGE,
            f"language 长度 {len(language)} 超过上限 {_STREAM_MAX_LANGUAGE_LENGTH}。",
            status_code=400,
            hint=f"可用语言：{', '.join(SENSEVOICE_LANGUAGES)}。",
        )
    provider = frame.get("provider")
    if provider is not None:
        if not isinstance(provider, str):
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO, "provider 必须是字符串或 null。", status_code=400
            )
        provider = provider.strip() or None
        if provider is not None and len(provider) > _STREAM_MAX_PROVIDER_LENGTH:
            raise VoiceError(
                VoiceErrorCode.INVALID_AUDIO,
                f"provider 长度超过上限 {_STREAM_MAX_PROVIDER_LENGTH}。",
                status_code=400,
            )
    audio_format = frame.get("format", _STREAM_FORMAT_PCM16)
    if not isinstance(audio_format, str) or audio_format.strip().lower() != _STREAM_FORMAT_PCM16:
        raise VoiceError(
            VoiceErrorCode.UNSUPPORTED_AUDIO,
            f"不支持的流式音频格式：{audio_format!r}。",
            status_code=415,
            hint="当前仅支持 pcm16（16 bit 有符号小端 PCM）。",
        )
    sample_rate = frame.get("sample_rate", _STREAM_DEFAULT_SAMPLE_RATE)
    if (
        isinstance(sample_rate, bool)
        or not isinstance(sample_rate, int)
        or sample_rate not in SUPPORTED_SAMPLE_RATES
    ):
        raise VoiceError(
            VoiceErrorCode.UNSUPPORTED_AUDIO,
            f"不支持的流式采样率：{sample_rate!r}。",
            status_code=415,
            hint=f"支持：{sorted(SUPPORTED_SAMPLE_RATES)}。",
        )
    return _StreamStart(language=language, provider=provider, sample_rate=sample_rate)


def _decode_stream_frame(text: str) -> dict[str, Any]:
    try:
        frame = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO,
            f"WebSocket 帧不是合法 JSON：{exc.msg}。",
            status_code=400,
        ) from exc
    if not isinstance(frame, dict):
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO, "WebSocket 帧必须是 JSON 对象。", status_code=400
        )
    return frame


def _decode_audio_frame(frame: dict[str, Any]) -> bytes:
    data = frame.get("data")
    if data is None:
        return b""
    if not isinstance(data, str):
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO, "audio 帧的 data 必须是 base64 字符串。", status_code=400
        )
    if not data:
        return b""
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VoiceError(
            VoiceErrorCode.INVALID_AUDIO, "audio 帧的 data 不是合法 base64。", status_code=400
        ) from exc


async def _send_stream_error(ws: WebSocket, exc: VoiceError) -> None:
    payload: dict[str, Any] = {"type": "error", **exc.to_detail()}
    with contextlib.suppress(Exception):
        await ws.send_json(payload)
    with contextlib.suppress(Exception):
        await ws.close()


async def _safe_close(ws: WebSocket) -> None:
    with contextlib.suppress(Exception):
        await ws.close()


async def _close_session(
    session: Any, timeout: float = _STREAM_SESSION_CLOSE_SECONDS
) -> None:
    """Bounded session close; the coroutine is scheduled before any await so an
    outer cancellation can never leave an un-awaited coroutine behind."""
    task = asyncio.ensure_future(_maybe_await(session.close()))
    try:
        await asyncio.wait_for(task, timeout)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    except asyncio.CancelledError:
        task.cancel()
        raise


async def _maybe_await(value: Any) -> Any:
    """Accept sync and async provider seams (``feed``/``finish``/``open_stream``)."""
    if inspect.isawaitable(value):
        return await value
    return value


__all__ = [
    "VoiceLimits",
    "get_lease_manager",
    "get_registry",
    "get_voice_limits",
    "reset_lease_manager",
    "router",
]
