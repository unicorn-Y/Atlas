"""Incremental sentence cutting and sentence-by-sentence streaming synthesis.

Two independent pieces:

* :class:`SentenceSplitter` cuts LLM/agent output into speakable sentences as
  tokens arrive.  It understands Chinese and English terminators
  (``。！？；.!?;`` and newlines), keeps the punctuation, does not split on
  common abbreviations (``Mr.``, ``Dr.``, ``e.g.``, ``U.S.``), and bounds an
  over-long sentence at the last comma/space (hard cut only when there is no
  soft break).  ``feed(text)`` returns the sentences that are ready now;
  ``flush()``/``feed(text, final=True)`` drain the tail.
* :class:`StreamingTts` synthesizes those sentences in order through an
  injected backend and yields ``{seq, sentence, audio, duration_ms}``.  The
  producer runs ahead of the consumer through a **bounded** queue (that is the
  backpressure), one failed sentence becomes an ``error`` item and does not
  abort the stream by default, and :meth:`StreamingTts.cancel` stops the
  producer, clears the queue and calls the backend's ``cancel()`` when it has
  one.

No audio device is opened here; playback belongs to the caller.  The default
backend wraps :mod:`atlas.tts_local` and runs its blocking engine in a worker
thread, but tests inject a real fake synthesizer and never load a model.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import threading
import wave
from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger(__name__)

DEFAULT_MAX_SENTENCE_CHARS = 120
DEFAULT_MIN_CHUNK_CHARS = 12
DEFAULT_QUEUE_SIZE = 8
CONSUMER_POLL_SECONDS = 0.05

#: Lower-case tokens (no trailing dot) that end an abbreviation, not a sentence.
ABBREVIATIONS = frozenset(
    {
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "eg",
        "ie", "cf", "al", "approx", "fig", "figs", "no", "nos", "vol", "vols",
        "pp", "p", "sec", "sect", "ch", "chap", "art", "para", "dept", "univ",
        "inc", "ltd", "co", "corp", "est", "jan", "feb", "mar", "apr", "jun",
        "jul", "aug", "sep", "sept", "oct", "nov", "dec", "am", "pm",
    }
)

_CJK_TERMINATORS = frozenset("。！？；")
_ASCII_TERMINATORS = frozenset(".!?;")
_SOFT_BREAKS = frozenset(",，:： ")


class SynthesisError(RuntimeError):
    """A refused or failed synthesis request with a stable code."""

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


def _has_content(text: str) -> bool:
    return any(char.isalnum() or ord(char) > 0x2E80 for char in text)


class SentenceSplitter:
    """Incremental, bilingual, abbreviation-aware sentence cutter."""

    def __init__(
        self,
        *,
        max_sentence_chars: int = DEFAULT_MAX_SENTENCE_CHARS,
        min_chunk_chars: int = DEFAULT_MIN_CHUNK_CHARS,
    ) -> None:
        if max_sentence_chars < 8:
            raise ValueError("max_sentence_chars must be at least 8")
        self.max_sentence_chars = int(max_sentence_chars)
        self.min_chunk_chars = max(1, min(int(min_chunk_chars), self.max_sentence_chars))
        self._buffer = ""
        self._lock = threading.RLock()

    # -- public ------------------------------------------------------------
    def feed(self, text: str, *, final: bool = False) -> list[str]:
        """Absorb ``text``; return every complete sentence ready to synthesize."""
        if not isinstance(text, str):
            raise TypeError("SentenceSplitter.feed() takes str")
        with self._lock:
            self._buffer += text
            ready = self._extract()
            self._split_long(ready)
            if final:
                tail = self._buffer.strip()
                self._buffer = ""
                if tail and _has_content(tail):
                    ready.append(tail)
            return ready

    def flush(self) -> list[str]:
        return self.feed("", final=True)

    def reset(self) -> None:
        with self._lock:
            self._buffer = ""

    @property
    def pending(self) -> str:
        with self._lock:
            return self._buffer

    # -- internals ---------------------------------------------------------
    def _extract(self) -> list[str]:
        out: list[str] = []
        while True:
            boundary = self._find_boundary(self._buffer)
            if boundary is None:
                break
            head = self._buffer[:boundary].strip()
            self._buffer = self._buffer[boundary:].lstrip()
            if head and _has_content(head):
                out.append(head)
        return out

    def _find_boundary(self, text: str) -> int | None:
        for index, char in enumerate(text):
            if char == "\n":
                return index + 1
            if char in _CJK_TERMINATORS:
                return index + 1
            if char not in _ASCII_TERMINATORS:
                continue
            if char == ".":
                end = index
                while end < len(text) and text[end] == ".":
                    end += 1
                if end - index >= 3:  # an ellipsis ends the sentence
                    return end
                if index == len(text) - 1:
                    # Cannot tell a final period from an abbreviation yet; wait
                    # for the next delta (or ``final=True``).
                    return None
                if not text[index + 1].isspace():
                    continue  # 3.14, U.S.A, domain names: no boundary
                if self._is_abbreviation(text[:index]):
                    continue
                return index + 1
            # ! ? ;
            if index == len(text) - 1:
                return None
            if not text[index + 1].isspace():
                continue
            return index + 1
        return None

    @staticmethod
    def _is_abbreviation(prefix: str) -> bool:
        trimmed = prefix.rstrip()
        if not trimmed:
            return False
        token = ""
        for char in reversed(trimmed):
            if char.isalnum() or char in ".-&'":
                token = char + token
            else:
                break
        if not token:
            return False
        lowered = token.lower()
        if lowered in ABBREVIATIONS:
            return True
        # Single initial ("J. Smith") and dotted acronyms/abbreviations
        # ("U.S", "e.g", "i.e", "Ph.D").
        if len(token) == 1 and token.isalpha() and token.isupper():
            return True
        return all(part.isalpha() for part in token.split(".") if part) and token.count(".") >= 1

    def _split_long(self, out: list[str]) -> None:
        while len(self._buffer) > self.max_sentence_chars:
            window = self._buffer[: self.max_sentence_chars]
            cut = 0
            for index in range(len(window) - 1, self.min_chunk_chars - 1, -1):
                if window[index] in _SOFT_BREAKS:
                    cut = index + 1
                    break
            if cut <= 0:
                cut = self.max_sentence_chars
            head = self._buffer[:cut].strip()
            self._buffer = self._buffer[cut:].lstrip()
            if head and _has_content(head):
                out.append(head)


def split_sentences(
    text: str, *, max_sentence_chars: int = DEFAULT_MAX_SENTENCE_CHARS
) -> list[str]:
    """One-shot convenience wrapper over :class:`SentenceSplitter`."""
    return SentenceSplitter(max_sentence_chars=max_sentence_chars).feed(text, final=True)


@runtime_checkable
class SynthBackend(Protocol):
    """One sentence in, bytes (or an awaitable of bytes) out."""

    def synthesize(self, sentence: str) -> Any: ...


class LocalTtsSynthBackend:
    """Wrap :class:`atlas.tts_local.LocalTTS` behind the sentence contract."""

    name = "tts_local"

    def __init__(self) -> None:
        self._engine: Any = None

    async def synthesize(self, sentence: str) -> bytes:
        if self._engine is None:
            from atlas.tts_local import get_local_tts

            self._engine = get_local_tts()
        result = await self._engine.synthesize(sentence)
        if not isinstance(result, Mapping) or not result.get("ok") or not result.get("data"):
            raise SynthesisError("synth_failed", "本地语音合成失败。", detail="tts_local")
        return bytes(result["data"])

    def cancel(self) -> None:
        # LocalTTS has no interruptible engine; the sentence boundary already
        # bounds the latency to one sentence.
        return None


def _wav_duration_ms(audio: bytes) -> int:
    try:
        with wave.open(io.BytesIO(audio), "rb") as handle:
            rate = int(handle.getframerate())
            frames = int(handle.getnframes())
        return int(round(frames * 1000 / rate)) if rate > 0 else 0
    except (wave.Error, EOFError, OSError, ValueError, TypeError):
        return 0


class StreamingTts:
    """Sentence pipeline with a bounded queue and a hard cancel."""

    def __init__(
        self,
        backend: SynthBackend | None = None,
        *,
        splitter: SentenceSplitter | None = None,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        continue_on_error: bool = True,
    ) -> None:
        self._backend: SynthBackend = backend if backend is not None else LocalTtsSynthBackend()
        self._splitter = splitter if splitter is not None else SentenceSplitter()
        self._queue_size = max(1, int(queue_size))
        self.continue_on_error = bool(continue_on_error)
        self._queue: asyncio.Queue[dict[str, Any] | None] | None = None
        self._producer: asyncio.Task[Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancelled = False
        self._active = False
        self._synth_ok = 0
        self._synth_failed = 0
        self._yielded = 0
        self._lock = threading.RLock()

    # -- state -------------------------------------------------------------
    @property
    def queue_size(self) -> int:
        return self._queue_size

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queue_size": self._queue_size,
                "active": self._active,
                "cancelled": self._cancelled,
                "synthesized": self._synth_ok,
                "failed": self._synth_failed,
                "yielded": self._yielded,
            }

    # -- stream ------------------------------------------------------------
    def speak(self, text: str) -> AsyncIterator[dict[str, Any]]:
        """Start a new stream and return its async iterator."""
        with self._lock:
            if self._active:
                raise SynthesisError("synth_busy", "已有一个语音合成流在进行。")
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                raise SynthesisError(
                    "synth_no_loop", "流式语音合成需要在事件循环中启动。"
                ) from None
            self._cancelled = False
            self._active = True
            self._synth_ok = 0
            self._synth_failed = 0
            self._yielded = 0
            self._queue = asyncio.Queue(maxsize=self._queue_size)
            self._loop = loop
            self._producer = loop.create_task(self._produce(str(text)))
        return self._consume()

    async def _produce(self, text: str) -> None:
        sentences = self._splitter.feed(text, final=True)
        sequence = 0
        for sentence in sentences:
            if self._cancelled:
                break
            sequence += 1
            try:
                audio = await self._synthesize(sentence)
            except asyncio.CancelledError:
                raise
            except SynthesisError as exc:
                self._note_failure()
                await self._offer(
                    {
                        "seq": sequence,
                        "sentence": sentence,
                        "audio": b"",
                        "duration_ms": 0,
                        "error": exc.code,
                    }
                )
                if not self.continue_on_error:
                    break
                continue
            except Exception as exc:  # noqa: BLE001 - one bad sentence is isolated
                log.debug("streaming_tts.sentence_failed", extra={"error_type": type(exc).__name__})
                self._note_failure()
                await self._offer(
                    {
                        "seq": sequence,
                        "sentence": sentence,
                        "audio": b"",
                        "duration_ms": 0,
                        "error": "synthesis_failed",
                    }
                )
                if not self.continue_on_error:
                    break
                continue
            self._note_success()
            await self._offer(
                {
                    "seq": sequence,
                    "sentence": sentence,
                    "audio": audio,
                    "duration_ms": _wav_duration_ms(audio),
                }
            )
        try:
            queue = self._queue
            if queue is not None and not self._cancelled:
                await queue.put(None)
        except asyncio.CancelledError:
            raise

    async def _offer(self, item: dict[str, Any]) -> None:
        queue = self._queue
        if queue is None:
            return
        await queue.put(item)

    async def _synthesize(self, sentence: str) -> bytes:
        backend = self._backend
        synthesize = getattr(backend, "synthesize", None)
        if not callable(synthesize):
            raise SynthesisError("synth_failed", "语音合成后端不可用。")
        value = synthesize(sentence)
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, Mapping):
            if not value.get("ok") or not value.get("data"):
                raise SynthesisError("synth_failed", "语音合成后端没有返回音频。")
            value = value["data"]
        if isinstance(value, (bytes, bytearray)) and value:
            return bytes(value)
        raise SynthesisError("synth_failed", "语音合成后端返回了非音频结果。")

    async def _consume(self) -> AsyncIterator[dict[str, Any]]:
        completed = False
        try:
            while True:
                with self._lock:
                    cancelled = self._cancelled
                if cancelled:
                    break
                queue = self._queue
                if queue is None:
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=CONSUMER_POLL_SECONDS)
                except TimeoutError:
                    with self._lock:
                        cancelled = self._cancelled
                        producer = self._producer
                    if cancelled:
                        break
                    if producer is not None and producer.done() and queue.empty():
                        break
                    continue
                if item is None:
                    completed = True
                    break
                with self._lock:
                    if self._cancelled:
                        break
                    self._yielded += 1
                yield item
        finally:
            with self._lock:
                producer = self._producer
            if not completed:
                self.cancel()
            if producer is not None and not producer.done():
                self._cancel_task(producer)
            with self._lock:
                self._active = False
                self._producer = None

    # -- cancel ------------------------------------------------------------
    def cancel(self) -> bool:
        """Stop the producer now, drop queued audio and cancel the backend."""
        with self._lock:
            if self._cancelled:
                return False
            self._cancelled = True
            producer = self._producer
            loop = self._loop
        self._drain_now_or_soon(loop)
        self._cancel_task(producer)
        self._cancel_backend(loop)
        return True

    def _drain_now_or_soon(self, loop: asyncio.AbstractEventLoop | None) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            self._drain()
        elif loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._drain)
            except RuntimeError:  # pragma: no cover - loop closed between checks
                pass

    def _drain(self) -> None:
        queue = self._queue
        if queue is None:
            return
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    @staticmethod
    def _cancel_task(task: asyncio.Task[Any] | None) -> None:
        if task is None or task.done():
            return
        try:
            owner = task.get_loop()
            running = asyncio.get_running_loop()
        except RuntimeError:
            owner, running = None, None
        if owner is None or owner.is_closed():
            return
        if running is owner:
            task.cancel()
            return
        try:
            owner.call_soon_threadsafe(task.cancel)
        except RuntimeError:  # pragma: no cover
            return

    def _cancel_backend(self, loop: asyncio.AbstractEventLoop | None) -> None:
        stop = getattr(self._backend, "cancel", None)
        if not callable(stop):
            return
        try:
            value = stop()
        except Exception as exc:  # noqa: BLE001 - backend stop is best effort
            log.debug(
                "streaming_tts.backend_cancel_failed",
                extra={"error_type": type(exc).__name__},
            )
            return
        if inspect.isawaitable(value):
            try:
                if loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(lambda: asyncio.ensure_future(value))
                else:
                    asyncio.ensure_future(value)
            except RuntimeError:
                if inspect.iscoroutine(value):
                    value.close()

    # -- counters ----------------------------------------------------------
    def _note_success(self) -> None:
        with self._lock:
            self._synth_ok += 1

    def _note_failure(self) -> None:
        with self._lock:
            self._synth_failed += 1


__all__ = [
    "ABBREVIATIONS",
    "DEFAULT_MAX_SENTENCE_CHARS",
    "DEFAULT_MIN_CHUNK_CHARS",
    "DEFAULT_QUEUE_SIZE",
    "LocalTtsSynthBackend",
    "SentenceSplitter",
    "StreamingTts",
    "SynthBackend",
    "SynthesisError",
    "split_sentences",
]
