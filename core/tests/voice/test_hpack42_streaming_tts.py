"""HPACK-42: sentence splitting and cancellable sentence-streaming synthesis.

The synthesizer is a real async fake that records every sentence and can delay,
block or fail; the splitter is exercised with Chinese/English text, abbreviations
and over-long sentences.  No model, no audio device and no sleep-based waiting.
"""
from __future__ import annotations

import asyncio

import pytest

from atlas.voice.streaming_tts import (
    SentenceSplitter,
    StreamingTts,
    SynthesisError,
    split_sentences,
)
from atlas.voice.wav import encode_wav_pcm16

pytestmark = pytest.mark.unit

WAV_50MS = encode_wav_pcm16([0.0] * 800, 16000)  # 800 samples @ 16 kHz = 50 ms


class RecordingSynth:
    """A real async synthesizer: records calls, supports delay, gate and failure."""

    def __init__(
        self,
        *,
        fail_on: set[str] | None = None,
        milestone: int | None = None,
        reached: asyncio.Event | None = None,
        gate_after: int | None = None,
    ) -> None:
        self.sentences: list[str] = []
        self.fail_on = set(fail_on or ())
        self.milestone = milestone
        self.reached = reached
        self.gate_after = gate_after
        self.gate = asyncio.Event()
        self.cancel_calls = 0

    async def synthesize(self, sentence: str) -> bytes:
        self.sentences.append(sentence)
        if (
            self.reached is not None
            and self.milestone is not None
            and len(self.sentences) >= self.milestone
            and not self.reached.is_set()
        ):
            self.reached.set()
        if self.gate_after is not None and len(self.sentences) > self.gate_after:
            await self.gate.wait()
        if sentence in self.fail_on:
            raise RuntimeError("synthesis exploded")
        return WAV_50MS

    def cancel(self) -> None:
        self.cancel_calls += 1


# ---------------------------------------------------------------------------
# SentenceSplitter
# ---------------------------------------------------------------------------
def test_splitter_handles_chinese_and_english_punctuation() -> None:
    assert split_sentences("你好。世界！真的吗？好的；结束. Done! Next? Yes;") == [
        "你好。",
        "世界！",
        "真的吗？",
        "好的；",
        "结束.",
        "Done!",
        "Next?",
        "Yes;",
    ]
    assert split_sentences("第一行\n第二行") == ["第一行", "第二行"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Dr. Smith. He left.", ["Dr. Smith.", "He left."]),
        ("Use e.g. this one. Then stop.", ["Use e.g. this one.", "Then stop."]),
        ("The U.S. economy grew. Next.", ["The U.S. economy grew.", "Next."]),
        ("Pi is 3.14 exactly. Yes.", ["Pi is 3.14 exactly.", "Yes."]),
        ("Wait... what? Done.", ["Wait...", "what?", "Done."]),
    ],
)
def test_abbreviations_and_numbers_do_not_split(text: str, expected: list[str]) -> None:
    assert split_sentences(text) == expected


def test_long_sentence_falls_back_to_a_soft_break() -> None:
    text = ", ".join(f"segment{index:02d}" + "x" * 20 for index in range(10)) + "."
    chunks = split_sentences(text, max_sentence_chars=60)
    assert len(chunks) > 1
    assert all(len(chunk) <= 60 for chunk in chunks)
    assert chunks[0].endswith(",")
    assert chunks[-1].endswith(".")


def test_streaming_feed_waits_for_disambiguation_and_flush_drains() -> None:
    splitter = SentenceSplitter()
    assert splitter.feed("Hello") == []
    assert splitter.feed(" world.") == []  # final period: wait for the next delta
    assert splitter.feed(" Next") == ["Hello world."]
    assert splitter.feed("", final=True) == ["Next"]
    assert splitter.pending == ""


def test_flush_returns_the_tail_only() -> None:
    splitter = SentenceSplitter()
    assert splitter.feed("no terminator yet") == []
    assert splitter.flush() == ["no terminator yet"]
    assert splitter.flush() == []


# ---------------------------------------------------------------------------
# StreamingTts
# ---------------------------------------------------------------------------
async def test_sentences_are_synthesized_in_order_with_metadata() -> None:
    synth = RecordingSynth()
    tts = StreamingTts(synth)
    items = [item async for item in tts.speak("One. Two! 三。四？")]
    assert [item["seq"] for item in items] == [1, 2, 3, 4]
    assert [item["sentence"] for item in items] == ["One.", "Two!", "三。", "四？"]
    assert synth.sentences == ["One.", "Two!", "三。", "四？"]
    assert all(item["audio"] == WAV_50MS for item in items)
    assert all(item["duration_ms"] == 50 for item in items)
    assert tts.stats()["yielded"] == 4
    assert tts.stats()["active"] is False


async def test_cancel_stops_further_synthesis_and_clears_the_queue() -> None:
    started_second = asyncio.Event()
    synth = RecordingSynth(milestone=2, reached=started_second, gate_after=1)
    tts = StreamingTts(synth, queue_size=4)
    stream = tts.speak("One. Two. Three. Four.")
    first = await stream.__anext__()
    assert first["sentence"] == "One."
    # The producer has already entered sentence two and is blocked there.
    await asyncio.wait_for(started_second.wait(), timeout=2.0)
    assert synth.sentences == ["One.", "Two."]
    calls_at_cancel = len(synth.sentences)

    assert tts.cancel() is True
    assert tts.cancelled is True
    rest = [item async for item in stream]
    assert rest == []
    await asyncio.sleep(0)  # let the cancelled producer unwind
    assert len(synth.sentences) == calls_at_cancel
    assert synth.cancel_calls == 1
    assert tts.stats()["active"] is False


async def test_single_sentence_failure_is_isolated_and_stream_continues() -> None:
    synth = RecordingSynth(fail_on={"Two."})
    tts = StreamingTts(synth)
    items = [item async for item in tts.speak("One. Two. Three.")]
    assert [item["seq"] for item in items] == [1, 2, 3]
    assert items[0]["audio"] == WAV_50MS
    assert items[1]["error"] == "synthesis_failed"
    assert items[1]["audio"] == b""
    assert items[2]["audio"] == WAV_50MS
    assert tts.stats()["failed"] == 1
    assert tts.stats()["synthesized"] == 2


async def test_failure_can_terminate_the_stream_by_design() -> None:
    synth = RecordingSynth(fail_on={"Two."})
    tts = StreamingTts(synth, continue_on_error=False)
    items = [item async for item in tts.speak("One. Two. Three.")]
    assert len(items) == 2
    assert items[1]["error"] == "synthesis_failed"
    assert synth.sentences == ["One.", "Two."]  # Three. was never synthesized


async def test_bounded_queue_applies_backpressure_to_the_producer() -> None:
    reached = asyncio.Event()
    synth = RecordingSynth(milestone=3, reached=reached)
    tts = StreamingTts(synth, queue_size=2)
    stream = tts.speak("One. Two. Three. Four. Five.")
    await asyncio.wait_for(reached.wait(), timeout=2.0)
    # Queue holds two items; the producer is blocked offering the third.
    assert len(synth.sentences) == 3
    items = [item async for item in stream]
    assert len(items) == 5
    assert len(synth.sentences) == 5


async def test_concurrent_stream_is_refused_and_later_stream_recovers() -> None:
    tts = StreamingTts(RecordingSynth(), queue_size=2)
    first = tts.speak("One. Two.")
    with pytest.raises(SynthesisError) as info:
        tts.speak("Again.")
    assert info.value.code == "synth_busy"
    assert len([item async for item in first]) == 2
    recovered = [item async for item in tts.speak("Three.")]
    assert [item["sentence"] for item in recovered] == ["Three."]


def test_speak_without_a_running_loop_is_refused() -> None:
    tts = StreamingTts(RecordingSynth())
    with pytest.raises(SynthesisError) as info:
        tts.speak("One.")
    assert info.value.code == "synth_no_loop"
