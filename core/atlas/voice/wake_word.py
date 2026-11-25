"""Wake-word detection: engine abstraction, energy gate and a thread-safe detector.

There is no model download and no optional dependency in the default path.  The
built-in ``energy`` engine is a real detector for a local experiment harness
(a loud, voiced frame fires it); ``null`` never fires.  Model engines are named
but deliberately **not** auto-installed: asking for ``openwakeword`` or
``porcupine`` without the package raises :class:`WakeWordUnavailable` with a
diagnosable ``detail`` and no silent fallback to ``energy``.

Frames are mono 16-bit PCM.  The detector validates the byte length, computes
the frame RMS/peak, applies the energy gate, asks the engine, and debounces the
result with a monotonic cooldown so one utterance cannot fire twice while the
caller is still reacting.  All state is guarded by one re-entrant lock; the
clock is injectable for deterministic tests.

The detector is deliberately independent of microphones: a capture loop (or a
browser/desktop client streaming PCM) calls :meth:`WakeWordDetector.process`
and owns the device.
"""

from __future__ import annotations

import array
import importlib.util
import logging
import math
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16000
DEFAULT_FRAME_MS = 20  # 320 samples, 640 bytes at 16 kHz
DEFAULT_ENERGY_THRESHOLD = 0.02  # normalized RMS
DEFAULT_PEAK_THRESHOLD = 0.05  # normalized peak
DEFAULT_COOLDOWN_MS = 1500

_SUPPORTED_RATE_MIN = 8000
_SUPPORTED_RATE_MAX = 96000

_ENGINE_NAMES = ("energy", "null")
_OPTIONAL_ENGINES: dict[str, tuple[str, str]] = {
    # registry alias -> (import module, human label)
    "openwakeword": ("openwakeword", "openWakeWord"),
    "oww": ("openwakeword", "openWakeWord"),
    "porcupine": ("pvporcupine", "Porcupine"),
    "pvporcupine": ("pvporcupine", "Porcupine"),
}


class WakeWordError(RuntimeError):
    """One wake-word failure with a stable code and a fixed, loggable message."""

    def __init__(self, code: str, message: str, *, detail: str = "") -> None:
        self.code = str(code)
        self.message = str(message)
        self.detail = str(detail)
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"success": False, "code": self.code, "error": self.message}
        if self.detail:
            body["detail"] = self.detail
        return body


class WakeWordUnavailable(WakeWordError):  # noqa: N818 - name fixed by the batch contract
    """The requested engine is unknown, not installed, or not adapted."""


class WakeWordFrameError(WakeWordError):
    """The supplied frame is not mono PCM16 of the configured length."""


@dataclass(frozen=True)
class WakeEvent:
    """One confirmed wake (debounced by the detector)."""

    score: float
    engine: str
    at: float

    def to_dict(self) -> dict[str, Any]:
        return {"score": round(float(self.score), 6), "engine": self.engine, "at": self.at}


@runtime_checkable
class WakeWordEngine(Protocol):
    """One hotword backend over a stream of PCM16 frames."""

    name: str

    def open(self) -> None: ...

    def process(self, frame: bytes, sample_rate: int) -> bool: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...


def pcm16_levels(frame: bytes) -> tuple[float, float]:
    """``(rms, peak)`` of a PCM16 mono frame, both normalised to ``0..1``.

    Pure stdlib (``array``): no audio dependency is loaded for the energy
    engine, which is what keeps this module usable in a bare unit lane.
    """
    samples = array.array("h")
    samples.frombytes(frame)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0, 0.0
    total = 0.0
    peak = 0
    for sample in samples:
        magnitude = -sample if sample < 0 else sample
        if magnitude > peak:
            peak = magnitude
        normalised = sample / 32768.0
        total += normalised * normalised
    rms = math.sqrt(total / len(samples))
    return min(1.0, rms), min(1.0, peak / 32768.0)


def validate_pcm16_frame(
    frame: Any, sample_rate: Any, *, expected_bytes: int | None = None
) -> bytes:
    """Public frame check shared by the detector and the live session."""
    return _validate_frame(frame, sample_rate, expected_bytes=expected_bytes)


def _validate_frame(frame: Any, sample_rate: Any, *, expected_bytes: int | None) -> bytes:
    if isinstance(frame, memoryview):
        payload = frame.tobytes()
    elif isinstance(frame, (bytes, bytearray)):
        payload = bytes(frame)
    else:
        raise WakeWordFrameError(
            "wake_frame_invalid",
            "唤醒词帧必须是 PCM16 bytes。",
            detail=f"type={type(frame).__name__}",
        )
    if not payload:
        raise WakeWordFrameError("wake_frame_invalid", "唤醒词帧不能为空。")
    if len(payload) % 2:
        raise WakeWordFrameError(
            "wake_frame_invalid",
            "唤醒词帧长度不是完整 PCM16 采样。",
            detail=f"bytes={len(payload)}",
        )
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int):
        raise WakeWordFrameError("wake_frame_invalid", "采样率必须是整数。")
    if not _SUPPORTED_RATE_MIN <= sample_rate <= _SUPPORTED_RATE_MAX:
        raise WakeWordFrameError(
            "wake_frame_invalid",
            "采样率超出支持范围。",
            detail=(
                f"sample_rate={sample_rate}; "
                f"supported={_SUPPORTED_RATE_MIN}-{_SUPPORTED_RATE_MAX}"
            ),
        )
    if expected_bytes is not None and len(payload) != expected_bytes:
        raise WakeWordFrameError(
            "wake_frame_invalid",
            "唤醒词帧长度与配置的帧长不一致。",
            detail=f"bytes={len(payload)}; expected={expected_bytes}",
        )
    return payload


class EnergyWakeWordEngine:
    """A real, dependency-free loudness detector.

    It is honest about what it is: an energy threshold, not a phonetic model.
    Useful for tests and for a local "speak to interrupt" experiment, and the
    only built-in that can actually fire.
    """

    name = "energy"

    def __init__(
        self,
        *,
        threshold: float = DEFAULT_ENERGY_THRESHOLD,
        peak_threshold: float = DEFAULT_PEAK_THRESHOLD,
    ) -> None:
        self.threshold = max(0.0, min(1.0, float(threshold)))
        self.peak_threshold = max(0.0, min(1.0, float(peak_threshold)))
        self.last_score = 0.0
        self.last_peak = 0.0
        self.opened = False

    def open(self) -> None:
        self.opened = True

    def process(self, frame: bytes, sample_rate: int) -> bool:
        # The detector already validated the frame; direct callers still get a
        # check so a misuse is diagnosable instead of accidental.
        _validate_frame(frame, sample_rate, expected_bytes=None)
        rms, peak = pcm16_levels(frame)
        self.last_score, self.last_peak = rms, peak
        return rms >= self.threshold and peak >= self.peak_threshold

    def reset(self) -> None:
        self.last_score = 0.0
        self.last_peak = 0.0

    def close(self) -> None:
        self.opened = False


class NullWakeWordEngine:
    """Never fires; the explicit "disabled" backend."""

    name = "null"

    def __init__(self, **_options: Any) -> None:
        self.opened = False

    def open(self) -> None:
        self.opened = True

    def process(self, frame: bytes, sample_rate: int) -> bool:
        return False

    def reset(self) -> None:
        return None

    def close(self) -> None:
        self.opened = False


def get_wake_word_engine(name: str, **options: Any) -> WakeWordEngine:
    """Build a built-in engine or refuse an unavailable one explicitly.

    Optional engines are probed with ``importlib.util.find_spec`` only.  This
    function never installs a package, never downloads a model and never falls
    back to another engine.
    """
    key = str(name or "").strip().lower()
    if key == "energy":
        return EnergyWakeWordEngine(
            threshold=float(options.get("threshold", DEFAULT_ENERGY_THRESHOLD)),
            peak_threshold=float(options.get("peak_threshold", DEFAULT_PEAK_THRESHOLD)),
        )
    if key == "null":
        return NullWakeWordEngine()
    if key in _OPTIONAL_ENGINES:
        module, label = _OPTIONAL_ENGINES[key]
        try:
            installed = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):  # a broken/partial install still counts as absent
            installed = False
        if not installed:
            raise WakeWordUnavailable(
                "wake_engine_not_installed",
                f"{label} 唤醒词引擎未安装，本批不会自动安装。",
                detail=f"package={module}",
            )
        raise WakeWordUnavailable(
            "wake_engine_unavailable",
            f"{label} 已安装但本构建没有集成该引擎的适配器。",
            detail=f"package={module}; adapter=missing",
        )
    raise WakeWordUnavailable(
        "wake_engine_unknown",
        f"未知唤醒词引擎 {key!r}。",
        detail=f"available={list(_ENGINE_NAMES)}",
    )


class WakeWordDetector:
    """Energy gate + engine verdict + de-bounced event emission."""

    def __init__(
        self,
        engine: WakeWordEngine | str = "energy",
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_ms: int | None = DEFAULT_FRAME_MS,
        energy_threshold: float = DEFAULT_ENERGY_THRESHOLD,
        peak_threshold: float = DEFAULT_PEAK_THRESHOLD,
        cooldown_ms: int = DEFAULT_COOLDOWN_MS,
        energy_gate: bool = True,
        clock: Any = time.monotonic,
    ) -> None:
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int):
            raise WakeWordFrameError("wake_frame_invalid", "采样率必须是整数。")
        if not _SUPPORTED_RATE_MIN <= sample_rate <= _SUPPORTED_RATE_MAX:
            raise WakeWordFrameError(
                "wake_frame_invalid",
                "采样率超出支持范围。",
                detail=f"sample_rate={sample_rate}",
            )
        if frame_ms is not None and (
            isinstance(frame_ms, bool)
            or not isinstance(frame_ms, int)
            or frame_ms <= 0
        ):
            raise WakeWordFrameError("wake_frame_invalid", "frame_ms 必须是正整数或 None。")
        if cooldown_ms < 0:
            raise ValueError("cooldown_ms must be non-negative")
        if isinstance(engine, str):
            built = get_wake_word_engine(
                engine, threshold=energy_threshold, peak_threshold=peak_threshold
            )
        else:
            built = engine
        if not callable(getattr(built, "process", None)):
            raise WakeWordUnavailable(
                "wake_engine_unavailable", "唤醒词引擎缺少 process()。", detail=type(built).__name__
            )
        self._engine = built
        self.sample_rate = sample_rate
        self.frame_bytes = (
            int(sample_rate * 2 * frame_ms / 1000) if frame_ms is not None else None
        )
        self.energy_threshold = float(energy_threshold)
        self.peak_threshold = float(peak_threshold)
        self.cooldown_ms = int(cooldown_ms)
        self.energy_gate = bool(energy_gate)
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        self._frames = 0
        self._gated = 0
        self._engine_hits = 0
        self._fired = 0
        self._suppressed = 0
        self._last_at: float | None = None
        self._last_event: WakeEvent | None = None
        self._engine.open()

    @property
    def engine_name(self) -> str:
        return str(getattr(self._engine, "name", type(self._engine).__name__))

    @property
    def engine(self) -> WakeWordEngine:
        return self._engine

    def process(self, frame: bytes, sample_rate: int | None = None) -> WakeEvent | None:
        """Feed one PCM16 frame; return a :class:`WakeEvent` when it fires."""
        rate = self.sample_rate if sample_rate is None else sample_rate
        with self._lock:
            if self._closed:
                raise WakeWordError("wake_detector_closed", "唤醒词检测器已关闭。")
            payload = _validate_frame(frame, rate, expected_bytes=self.frame_bytes)
            self._frames += 1
            rms, peak = pcm16_levels(payload)
            if self.energy_gate and (rms < self.energy_threshold or peak < self.peak_threshold):
                self._gated += 1
                return None
            try:
                triggered = bool(self._engine.process(payload, rate))
            except WakeWordError:
                raise
            except Exception as exc:  # noqa: BLE001 - a third-party engine failure is typed
                log.debug("wake_word.engine_failed", extra={"error_type": type(exc).__name__})
                raise WakeWordError(
                    "wake_engine_failed",
                    "唤醒词引擎处理失败。",
                    detail=f"engine={self.engine_name}; error={type(exc).__name__}",
                ) from None
            if not triggered:
                return None
            self._engine_hits += 1
            now = float(self._clock())
            if self._last_at is not None and (now - self._last_at) * 1000.0 < self.cooldown_ms:
                self._suppressed += 1
                return None
            self._last_at = now
            self._fired += 1
            event = WakeEvent(score=rms, engine=self.engine_name, at=now)
            self._last_event = event
            return event

    def reset(self) -> None:
        """Clear engine buffers, cooldown and counters."""
        with self._lock:
            self._engine.reset()
            self._frames = 0
            self._gated = 0
            self._engine_hits = 0
            self._fired = 0
            self._suppressed = 0
            self._last_at = None
            self._last_event = None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            event = self._last_event
            return {
                "engine": self.engine_name,
                "sample_rate": self.sample_rate,
                "frame_bytes": self.frame_bytes,
                "energy_threshold": self.energy_threshold,
                "peak_threshold": self.peak_threshold,
                "cooldown_ms": self.cooldown_ms,
                "energy_gate": self.energy_gate,
                "closed": self._closed,
                "frames": self._frames,
                "gated": self._gated,
                "engine_hits": self._engine_hits,
                "fired": self._fired,
                "suppressed": self._suppressed,
                "last_event": event.to_dict() if event is not None else None,
            }

    def close(self) -> None:
        """Release the engine; idempotent, and ``process`` refuses afterwards."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._engine.close()
            except Exception as exc:  # noqa: BLE001 - close is best effort
                log.debug("wake_word.close_failed", extra={"error_type": type(exc).__name__})

    def __enter__(self) -> WakeWordDetector:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


__all__ = [
    "DEFAULT_COOLDOWN_MS",
    "DEFAULT_ENERGY_THRESHOLD",
    "DEFAULT_FRAME_MS",
    "DEFAULT_PEAK_THRESHOLD",
    "DEFAULT_SAMPLE_RATE",
    "EnergyWakeWordEngine",
    "NullWakeWordEngine",
    "WakeEvent",
    "WakeWordDetector",
    "WakeWordEngine",
    "WakeWordError",
    "WakeWordFrameError",
    "WakeWordUnavailable",
    "get_wake_word_engine",
    "pcm16_levels",
    "validate_pcm16_frame",
]
