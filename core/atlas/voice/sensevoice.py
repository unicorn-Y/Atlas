"""Local SenseVoice recognizer behind the provider protocol.

Runtime assets are the same sherpa-onnx SenseVoice int8 release the existing
``/ws/asr`` path downloads (see ``atlas.asr``), resolved from
``ATLAS_VOICE_MODEL_DIR`` or ``<data dir>/models/asr/<model>``. This module never
downloads anything: a missing package or model directory yields a 503
``model_unavailable`` with an actionable hint, so the voice UI can explain the
setup step instead of showing an empty transcript or a stack trace.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import threading
import time
from pathlib import Path
from typing import Any

from atlas.voice.errors import VoiceError, VoiceErrorCode
from atlas.voice.protocol import Cancellation, ProviderStatus, TranscriptionResult
from atlas.voice.wav import WavAudio, decode_pcm16_mono, resample_linear

MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
MODEL_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{MODEL_NAME}.tar.bz2"
TARGET_SAMPLE_RATE = 16000
SENSEVOICE_PROVIDER_ID = "sensevoice-local"
SENSEVOICE_LANGUAGES = ("auto", "zh", "en", "yue", "ja", "ko")
_MODEL_FILE_NAMES = ("model.int8.onnx", "model.onnx")


def default_model_dir() -> Path:
    """Resolve the shared ASR model directory without requiring a configured app."""
    override = os.environ.get("ATLAS_VOICE_MODEL_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from atlas.config import get_config

        return get_config().db_path.parent / "models" / "asr" / MODEL_NAME
    except Exception:  # noqa: BLE001 - a broken config must not break status probing
        return Path("data") / "models" / "asr" / MODEL_NAME


class SenseVoiceProvider:
    """Serial local recognition with lazy model loading and cooperative cancel."""

    id = SENSEVOICE_PROVIDER_ID

    def __init__(self, model_dir: Path | str | None = None, *, num_threads: int = 2) -> None:
        self._model_dir = Path(model_dir) if model_dir is not None else default_model_dir()
        self._num_threads = max(1, int(num_threads))
        self._recognizer: Any | None = None
        self._recognizer_language: str | None = None
        self._lock = threading.Lock()

    @property
    def model_dir(self) -> Path:
        return self._model_dir

    def _model_files(self) -> tuple[Path, Path] | None:
        for name in _MODEL_FILE_NAMES:
            model = self._model_dir / name
            tokens = self._model_dir / "tokens.txt"
            try:
                if (
                    model.is_file()
                    and model.stat().st_size > 0
                    and tokens.is_file()
                    and tokens.stat().st_size > 0
                ):
                    return model, tokens
            except OSError:
                continue
        return None

    def status(self) -> ProviderStatus:
        """Readiness from package presence and model files; never loads the model."""
        try:
            available = importlib.util.find_spec("sherpa_onnx") is not None
        except (ImportError, ValueError):
            available = False
        if not available:
            return ProviderStatus(
                provider=self.id,
                ready=False,
                detail="当前 Python 环境未安装 sherpa-onnx 推理运行时。",
                hint="在 core 依赖环境安装 sherpa-onnx（core/pyproject.toml 已声明）后重启后端。",
            )
        files = self._model_files()
        if files is None:
            return ProviderStatus(
                provider=self.id,
                ready=False,
                detail=f"本地 SenseVoice 模型未就绪：{self._model_dir}",
                hint=(
                    "本地模型或 tokens 文件缺失/为空；重新下载模型或将完整的 SenseVoice int8 模型 "
                    "（model.int8.onnx 与 tokens.txt）放到该目录，"
                    f"或运行既有语音模型下载（来源：{MODEL_URL}）。"
                ),
            )
        return ProviderStatus(
            provider=self.id,
            ready=True,
            detail="本地 SenseVoice 模型已就绪。",
            model=MODEL_NAME,
        )

    async def transcribe(
        self,
        audio: WavAudio,
        *,
        language: str,
        cancellation: Cancellation,
    ) -> TranscriptionResult:
        """Recognize a validated WAV; cancellation is checked around inference.

        sherpa-onnx decoding runs in one worker thread because the binding is
        synchronous. A cancellation arriving during decode cannot interrupt the
        native call, but its result is discarded and the router reports 499; the
        model lock is released when that call returns.
        """
        cancellation.raise_if_cancelled()
        if language not in SENSEVOICE_LANGUAGES:
            raise VoiceError(
                VoiceErrorCode.UNSUPPORTED_LANGUAGE,
                f"不支持的 SenseVoice 语言提示：{language}。",
                status_code=400,
                hint=f"可用语言：{', '.join(SENSEVOICE_LANGUAGES)}。",
            )
        status = self.status()
        if not status.ready:
            raise VoiceError(
                VoiceErrorCode.MODEL_UNAVAILABLE,
                status.detail,
                status_code=503,
                hint=status.hint,
            )
        samples = decode_pcm16_mono(audio)
        if audio.sample_rate != TARGET_SAMPLE_RATE:
            samples = resample_linear(samples, audio.sample_rate, TARGET_SAMPLE_RATE)
        cancellation.raise_if_cancelled()
        started = time.perf_counter()
        text = await asyncio.to_thread(self._decode_sync, samples, language)
        cancellation.raise_if_cancelled("语音识别已取消，本次结果已丢弃。")
        return TranscriptionResult(
            text=text,
            provider=self.id,
            language=language,
            audio_seconds=audio.duration_seconds,
            inference_ms=round((time.perf_counter() - started) * 1000),
            model=MODEL_NAME,
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            self._recognizer = None
            self._recognizer_language = None

    def _decode_sync(self, samples: list[float], language: str) -> str:
        with self._lock:
            recognizer = self._ensure_recognizer(language)
            try:
                stream = recognizer.create_stream()
                stream.accept_waveform(TARGET_SAMPLE_RATE, samples)
                recognizer.decode_stream(stream)
                return clean_transcript(str(stream.result.text or ""))
            except VoiceError:
                raise
            except Exception as exc:  # noqa: BLE001 - sanitize native failure for the client
                raise VoiceError(
                    VoiceErrorCode.TRANSCRIPTION_FAILED,
                    f"本地 SenseVoice 推理失败：{type(exc).__name__}",
                    status_code=500,
                    hint="请检查模型文件是否完整；后端日志包含进一步诊断信息。",
                ) from exc

    def _ensure_recognizer(self, language: str) -> Any:
        if self._recognizer is not None and self._recognizer_language == language:
            return self._recognizer
        files = self._model_files()
        if files is None:
            raise VoiceError(
                VoiceErrorCode.MODEL_UNAVAILABLE,
                f"本地 SenseVoice 模型未就绪：{self._model_dir}",
                status_code=503,
                hint=f"模型文件缺失或为空；请重新下载 SenseVoice 模型后重试（{MODEL_URL}）。",
            )
        try:
            import sherpa_onnx
        except Exception as exc:  # noqa: BLE001 - a broken native package is still "model unavailable"
            raise VoiceError(
                VoiceErrorCode.MODEL_UNAVAILABLE,
                "当前 Python 环境无法加载 sherpa-onnx 推理运行时。",
                status_code=503,
                hint="安装 core 依赖（含 sherpa-onnx）后重启后端。",
            ) from exc
        model_path, tokens_path = files
        try:
            recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(tokens_path),
                num_threads=self._num_threads,
                use_itn=True,
                debug=False,
                language="" if language == "auto" else language,
            )
        except Exception as exc:  # noqa: BLE001 - corrupt assets are a model problem
            raise VoiceError(
                VoiceErrorCode.MODEL_UNAVAILABLE,
                f"本地 SenseVoice 模型加载失败：{type(exc).__name__}",
                status_code=503,
                hint=f"模型文件可能不完整；请重新下载 SenseVoice 模型后重试（{MODEL_URL}）。",
            ) from exc
        self._recognizer = recognizer
        self._recognizer_language = language
        return recognizer


def clean_transcript(text: str) -> str:
    """Collapse whitespace and drop SenseVoice noise/padding outputs."""
    value = " ".join((text or "").split())
    if len(value) < 2:
        return ""
    lowered = value.lower()
    if lowered in {"sil", "noise", "<unk>", "[sil]", "[noise]", "嗯", "啊"}:
        return ""
    halfway = len(value) // 2
    if len(value) >= 8 and value[:halfway] == value[halfway : halfway * 2]:
        return ""
    return value


__all__ = [
    "MODEL_NAME",
    "MODEL_URL",
    "SENSEVOICE_LANGUAGES",
    "SENSEVOICE_PROVIDER_ID",
    "SenseVoiceProvider",
    "clean_transcript",
    "default_model_dir",
]
