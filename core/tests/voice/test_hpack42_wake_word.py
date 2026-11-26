"""HPACK-42: real PCM16 wake-word detection, energy gate, cooldown and refusals.

No microphone, no model and no optional wake-word package is required: every
frame is generated here with the stdlib and fed through the real detector.
"""
from __future__ import annotations

import array
import importlib.util
import math
import sys
import threading

import pytest

from atlas.voice.wake_word import (
    DEFAULT_SAMPLE_RATE,
    WakeWordDetector,
    WakeWordError,
    WakeWordFrameError,
    WakeWordUnavailable,
    get_wake_word_engine,
    pcm16_levels,
)

pytestmark = pytest.mark.unit

FRAME_RATE = DEFAULT_SAMPLE_RATE
FRAME_SAMPLES = 320  # 20 ms at 16 kHz -> the detector's default 640-byte frame


def pcm_frame(samples: list[float]) -> bytes:
    """Pack float samples in [-1, 1] as little-endian PCM16."""
    values = array.array("h")
    for sample in samples:
        clamped = max(-1.0, min(1.0, float(sample)))
        values.append(int(round(clamped * (32768.0 if clamped < 0 else 32767.0))))
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()


def silence_frame(samples: int = FRAME_SAMPLES) -> bytes:
    return pcm_frame([0.0] * samples)


def sine_frame(
    *, amplitude: float = 0.4, frequency: float = 300.0, samples: int = FRAME_SAMPLES
) -> bytes:
    return pcm_frame(
        [
            amplitude * math.sin(2 * math.pi * frequency * index / FRAME_RATE)
            for index in range(samples)
        ]
    )


def impulse_frame(*, amplitude: float = 0.9, samples: int = FRAME_SAMPLES) -> bytes:
    """One loud sample and a silent tail: high peak, low RMS."""
    return pcm_frame([amplitude] + [0.0] * (samples - 1))


class FakeClock:
    """Injectable monotonic clock; the detector must never sleep."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def test_energy_engine_fires_on_voiced_frame_and_gates_silence() -> None:
    clock = FakeClock(100.0)
    detector = WakeWordDetector("energy", clock=clock)
    try:
        assert detector.process(silence_frame()) is None
        event = detector.process(sine_frame())
        assert event is not None
        assert event.engine == "energy"
        assert event.score > 0.2
        assert event.at == 100.0
        stats = detector.stats()
        assert stats["fired"] == 1
        assert stats["gated"] == 1
        assert stats["frames"] == 2
        assert stats["last_event"]["engine"] == "energy"
    finally:
        detector.close()


def test_cooldown_suppresses_a_second_fire_until_it_elapses() -> None:
    clock = FakeClock(10.0)
    detector = WakeWordDetector("energy", cooldown_ms=1500, clock=clock)
    try:
        first = detector.process(sine_frame())
        assert first is not None
        clock.now = 10.4
        assert detector.process(sine_frame()) is None
        clock.now = 11.6
        third = detector.process(sine_frame())
        assert third is not None
        assert detector.stats()["suppressed"] == 1
        assert detector.stats()["fired"] == 2
    finally:
        detector.close()


def test_single_sample_step_fails_the_rms_gate() -> None:
    detector = WakeWordDetector(
        "energy", energy_threshold=0.1, peak_threshold=0.05, clock=FakeClock()
    )
    try:
        assert detector.process(impulse_frame()) is None
        stats = detector.stats()
        assert stats["gated"] == 1
        assert stats["engine_hits"] == 0
        assert stats["fired"] == 0
    finally:
        detector.close()


def test_peak_gate_rejects_a_frame_with_enough_rms_but_no_peak() -> None:
    flat = pcm_frame([0.2] * FRAME_SAMPLES)
    detector = WakeWordDetector(
        "energy", energy_threshold=0.01, peak_threshold=0.5, clock=FakeClock()
    )
    try:
        assert detector.process(flat) is None
        assert detector.stats()["gated"] == 1
    finally:
        detector.close()


def test_null_engine_never_fires_even_without_the_energy_gate() -> None:
    detector = WakeWordDetector("null", energy_gate=False, clock=FakeClock())
    try:
        assert detector.process(sine_frame(amplitude=0.9)) is None
        assert detector.stats()["engine_hits"] == 0
        assert detector.stats()["fired"] == 0
    finally:
        detector.close()


@pytest.mark.parametrize(
    ("name", "module"),
    [("openwakeword", "openwakeword"), ("porcupine", "pvporcupine")],
)
def test_optional_engines_are_explicitly_unavailable_without_install(
    name: str, module: str
) -> None:
    installed = importlib.util.find_spec(module) is not None
    with pytest.raises(WakeWordUnavailable) as info:
        get_wake_word_engine(name)
    assert info.value.code in {"wake_engine_not_installed", "wake_engine_unavailable"}
    if not installed:
        assert info.value.code == "wake_engine_not_installed"
        assert f"package={module}" in info.value.detail


def test_unknown_engine_is_refused_with_the_available_names() -> None:
    with pytest.raises(WakeWordUnavailable) as info:
        get_wake_word_engine("mystery-hotword")
    assert info.value.code == "wake_engine_unknown"
    assert "energy" in info.value.detail


@pytest.mark.parametrize("frame", [b"", b"\x00\x01\x02", "not-bytes", 12345])
def test_invalid_frames_are_refused(frame: object) -> None:
    detector = WakeWordDetector("energy", clock=FakeClock())
    try:
        with pytest.raises(WakeWordFrameError) as info:
            detector.process(frame)  # type: ignore[arg-type]
        assert info.value.code == "wake_frame_invalid"
    finally:
        detector.close()


def test_frame_length_and_sample_rate_are_validated() -> None:
    detector = WakeWordDetector("energy", clock=FakeClock())
    try:
        with pytest.raises(WakeWordFrameError) as short:
            detector.process(b"\x00\x01")  # one sample, not the configured 20 ms
        assert "expected=640" in short.value.detail
        with pytest.raises(WakeWordFrameError):
            detector.process(sine_frame(), sample_rate=100)
    finally:
        detector.close()


def test_reset_and_close_release_engine_state() -> None:
    detector = WakeWordDetector("energy", clock=FakeClock(5.0))
    assert detector.process(sine_frame()) is not None
    detector.reset()
    stats = detector.stats()
    assert stats["fired"] == 0
    assert stats["frames"] == 0
    assert stats["last_event"] is None
    detector.close()
    detector.close()  # idempotent
    with pytest.raises(WakeWordError) as info:
        detector.process(sine_frame())
    assert info.value.code == "wake_detector_closed"


def test_pcm16_levels_reports_normalized_rms_and_peak() -> None:
    assert pcm16_levels(silence_frame()) == (0.0, 0.0)
    rms, peak = pcm16_levels(sine_frame(amplitude=0.5, frequency=100.0))
    assert 0.33 < rms < 0.37  # 0.5 / sqrt(2)
    assert 0.49 <= peak <= 0.51


def test_detector_is_thread_safe_and_fires_once_under_one_cooldown() -> None:
    detector = WakeWordDetector(
        "energy", cooldown_ms=10_000, clock=FakeClock(0.0)
    )
    frame = sine_frame()
    errors: list[BaseException] = []

    def feed() -> None:
        try:
            for _ in range(50):
                detector.process(frame)
        except BaseException as exc:  # noqa: BLE001 - surface thread failures
            errors.append(exc)

    threads = [threading.Thread(target=feed) for _ in range(4)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        stats = detector.stats()
        assert stats["frames"] == 200
        assert stats["fired"] == 1
        assert stats["suppressed"] == 199
    finally:
        detector.close()
