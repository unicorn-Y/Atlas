"""HPACK-42: full-duplex live voice session — states, transcripts, barge-in, cancel.

Every test drives the real state machine with real asyncio tasks and real PCM
frames; TTS is a genuine async callable (never a Mock) whose cancellation is
observed, and the barge-in trigger is the real energy detector.
"""
from __future__ import annotations

import array
import asyncio
import math
import sys

import pytest

from atlas.voice.live_mode import (
    LiveVoiceError,
    LiveVoiceSession,
    LiveVoiceState,
    TranscriptEntry,
)
from atlas.voice.wake_word import WakeWordDetector

pytestmark = pytest.mark.unit

FRAME_RATE = 16000
FRAME_SAMPLES = 320


def pcm_frame(samples: list[float]) -> bytes:
    values = array.array("h")
    for sample in samples:
        clamped = max(-1.0, min(1.0, float(sample)))
        values.append(int(round(clamped * 32767.0)))
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()


def silence_frame() -> bytes:
    return pcm_frame([0.0] * FRAME_SAMPLES)


def sine_frame(*, amplitude: float = 0.5) -> bytes:
    return pcm_frame(
        [
            amplitude * math.sin(2 * math.pi * 300.0 * index / FRAME_RATE)
            for index in range(FRAME_SAMPLES)
        ]
    )


class InstantTts:
    """A real async playback callable that returns immediately."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.cancel_calls = 0

    async def speak(self, text: str) -> bytes:
        self.calls.append(text)
        return b"audio"

    def cancel(self) -> None:
        self.cancel_calls += 1


class BlockingTts:
    """A real async playback callable that never finishes; proves cancellation."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.started = asyncio.Event()
        self.cancelled = False
        self.cancel_calls = 0

    async def speak(self, text: str) -> bytes:
        self.calls.append(text)
        self.started.set()
        try:
            await asyncio.Event().wait()  # held until cancelled
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return b"never"

    def cancel(self) -> None:
        self.cancel_calls += 1


async def test_full_state_machine_and_transcripts() -> None:
    frames: list[bytes] = []
    tts = InstantTts()
    session = LiveVoiceSession(
        stt_feed=frames.append, tts_speak=tts.speak, tts_cancel=tts.cancel
    )
    try:
        session.start()
        assert session.state is LiveVoiceState.LISTENING

        frame = sine_frame()
        feed = session.on_audio_frame(frame)
        assert feed["fed"] is True
        assert frames == [frame]

        session.partial_transcript("hel")
        partial = session.partial_transcript("hello")
        assert partial.revision == 1

        final = session.finalize_transcript("hello there")
        assert final.final is True
        assert final.text == "hello there"
        assert session.state is LiveVoiceState.THINKING

        task = await session.speak("hi there")
        assert task is not None
        await asyncio.wait_for(task, timeout=1.0)
        assert await session.wait_until(LiveVoiceState.LISTENING, timeout=1.0)

        transitions = [entry["to"] for entry in session.history()]
        assert transitions == ["listening", "transcribing", "thinking", "speaking", "listening"]
        assert tts.calls == ["hi there"]
        roles = [(entry["role"], entry["text"], entry["final"]) for entry in session.transcripts()]
        assert roles == [("user", "hello there", True), ("assistant", "hi there", True)]
    finally:
        session.close()


async def test_partial_updates_same_seq_and_final_lands_it() -> None:
    session = LiveVoiceSession(tts_speak=InstantTts().speak)
    try:
        session.start()
        first = session.partial_transcript("Hello")
        second = session.partial_transcript("Hello world")
        assert isinstance(second, TranscriptEntry)
        assert second.seq == first.seq
        assert second.revision == first.revision + 1
        assert len(session.transcripts()) == 1

        final = session.finalize_transcript("Hello world!")
        assert final.seq == first.seq
        assert final.final is True
        assert final.revision == second.revision + 1
        assert len(session.transcripts()) == 1
        assert session.transcripts()[0]["text"] == "Hello world!"
    finally:
        session.close()


async def test_barge_in_during_speech_cancels_the_playback_task() -> None:
    tts = BlockingTts()
    wake = WakeWordDetector(
        "energy", cooldown_ms=0, clock=lambda: 0.0
    )  # real detector as the barge trigger
    session = LiveVoiceSession(
        tts_speak=tts.speak, tts_cancel=tts.cancel, barge_in=wake
    )
    try:
        session.start()
        session.finalize_transcript("tell me a story")
        task = await session.speak("once upon a time")
        assert task is not None
        await asyncio.wait_for(tts.started.wait(), timeout=1.0)
        assert session.state is LiveVoiceState.SPEAKING

        quiet = session.on_audio_frame(silence_frame())
        assert quiet["barge_in"] is False
        assert session.state is LiveVoiceState.SPEAKING

        loud = session.on_audio_frame(sine_frame(amplitude=0.5))
        assert loud["barge_in"] is True
        assert session.state is LiveVoiceState.LISTENING

        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1.0)
        assert task.cancelled() is True
        assert tts.cancelled is True
        assert tts.cancel_calls == 1
        assert session.events(kind="barge_in")[0]["interrupted"] is True
        assert session.history()[-1]["reason"] == "interrupt:barge_in"
    finally:
        session.close()
        wake.close()


async def test_interrupt_and_wait_cancels_and_returns_to_listening() -> None:
    tts = BlockingTts()
    session = LiveVoiceSession(tts_speak=tts.speak, tts_cancel=tts.cancel)
    try:
        session.start()
        session.finalize_transcript("go")
        task = await session.speak("working on it")
        assert task is not None
        await asyncio.wait_for(tts.started.wait(), timeout=1.0)

        assert await session.interrupt_and_wait("user", timeout=1.0) is True
        assert task.cancelled() is True
        assert session.state is LiveVoiceState.LISTENING
        assert session.interrupt("again") is False  # not speaking any more
        assert session.history()[-1]["to"] == "listening"
    finally:
        session.close()


async def test_close_is_idempotent_and_cancels_playback() -> None:
    tts = BlockingTts()
    session = LiveVoiceSession(tts_speak=tts.speak)
    session.start()
    session.finalize_transcript("go")
    task = await session.speak("bye")
    await asyncio.wait_for(tts.started.wait(), timeout=1.0)

    assert session.close() is True
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1.0)
    assert task.cancelled() is True
    assert session.state is LiveVoiceState.CLOSED
    assert session.close() is False

    with pytest.raises(LiveVoiceError) as info:
        session.start()
    assert info.value.code == "live_closed"
    with pytest.raises(LiveVoiceError):
        session.finalize_transcript("late")


async def test_buffers_are_bounded() -> None:
    session = LiveVoiceSession(tts_speak=InstantTts().speak, max_events=5, max_transcripts=3)
    try:
        session.start()
        for index in range(10):
            session.finalize_transcript(f"line {index}")
        assert len(session.transcripts()) <= 3
        assert len(session.events()) <= 5
        assert len(session.history()) <= 5
    finally:
        session.close()


async def test_invalid_transitions_and_missing_tts_are_typed_refusals() -> None:
    session = LiveVoiceSession()
    with pytest.raises(LiveVoiceError) as no_tts:
        await session.speak("hello")
    assert no_tts.value.code == "live_no_tts"

    with_tts = LiveVoiceSession(tts_speak=InstantTts().speak)
    try:
        with_tts.start()
        with pytest.raises(LiveVoiceError) as invalid:
            await with_tts.speak("too early")  # listening, not thinking
        assert invalid.value.code == "live_invalid_transition"
    finally:
        with_tts.close()
        session.close()


async def test_stt_feed_failure_is_isolated() -> None:
    def broken_feed(pcm: bytes) -> None:
        raise RuntimeError("recognizer gone")

    session = LiveVoiceSession(stt_feed=broken_feed, tts_speak=InstantTts().speak)
    try:
        session.start()
        result = session.on_audio_frame(sine_frame())
        assert result["fed"] is False
        assert session.state is LiveVoiceState.LISTENING
        assert session.events(kind="stt_feed_failed")[0]["error"] == "RuntimeError"
    finally:
        session.close()


async def test_audio_outside_listening_is_ignored() -> None:
    session = LiveVoiceSession(tts_speak=InstantTts().speak)
    try:
        assert session.on_audio_frame(sine_frame())["ignored"] is True
        session.start()
        session.finalize_transcript("done")
        assert session.on_audio_frame(sine_frame())["ignored"] is True  # thinking
    finally:
        session.close()


async def test_history_records_every_transition_with_reasons() -> None:
    tts = InstantTts()
    session = LiveVoiceSession(tts_speak=tts.speak)
    try:
        session.start()
        session.finalize_transcript("question")
        task = await session.speak("answer")
        await asyncio.wait_for(task, timeout=1.0)
        assert await session.wait_until(LiveVoiceState.LISTENING, timeout=1.0)
        reasons = [entry["reason"] for entry in session.history()]
        assert reasons == [
            "start",
            "transcript_final",
            "transcript_ready",
            "speech_started",
            "speech_finished",
        ]
        assert all("at" in entry and entry["at"] >= 0 for entry in session.history())
    finally:
        session.close()
