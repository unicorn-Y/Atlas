"""Full-duplex live voice session: state machine, transcripts, barge-in.

``LiveVoiceSession`` owns the conversation state and nothing else.  It does not
import the streaming STT/TTS providers; callers inject callables
(``stt_feed``, ``tts_speak``, optional ``tts_cancel`` and a barge-in trigger), so
the same machine drives a fake in tests and a provider in production.

    idle -> listening -> transcribing -> thinking -> speaking -> listening

* ``listening`` — ``on_audio_frame`` feeds the injected ``stt_feed`` and
  ``partial_transcript`` updates one sequence's text in place.
* ``transcribing`` — entered when a final transcript arrives; the text is
  handed to the agent, then
* ``thinking`` — the caller runs its turn.
* ``speaking`` — ``speak()`` starts the injected TTS callable as a cancellable
  task (sync callables run in a worker thread, async ones on the loop).
  ``on_audio_frame`` during ``speaking`` is a barge-in probe: frame energy
  above the threshold, or a True from the injected wake-word trigger, cancels
  the playback task and returns to ``listening`` immediately.
* ``interrupt()``/``interrupt_and_wait()`` are the explicit versions of the same
  transition; both cancel the task and record the reason.

Transcripts and events live in bounded deques, transitions are recorded in
``history()``, and every public mutation is guarded by one re-entrant lock so a
capture thread can feed frames while the loop drives a turn.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from atlas.voice.wake_word import DEFAULT_SAMPLE_RATE, pcm16_levels, validate_pcm16_frame

log = logging.getLogger(__name__)

DEFAULT_BARGE_IN_RMS = 0.03
DEFAULT_MAX_EVENTS = 200
DEFAULT_MAX_TRANSCRIPTS = 200
STATE_POLL_SECONDS = 0.005


class LiveVoiceState(StrEnum):
    """Every state the session can occupy; ``closed`` is terminal."""

    IDLE = "idle"
    LISTENING = "listening"
    TRANSCRIBING = "transcribing"
    THINKING = "thinking"
    SPEAKING = "speaking"
    CLOSED = "closed"


_ALLOWED_TRANSITIONS: dict[LiveVoiceState, frozenset[LiveVoiceState]] = {
    LiveVoiceState.IDLE: frozenset({LiveVoiceState.LISTENING, LiveVoiceState.CLOSED}),
    LiveVoiceState.LISTENING: frozenset(
        {LiveVoiceState.TRANSCRIBING, LiveVoiceState.CLOSED}
    ),
    LiveVoiceState.TRANSCRIBING: frozenset(
        {LiveVoiceState.THINKING, LiveVoiceState.LISTENING, LiveVoiceState.CLOSED}
    ),
    LiveVoiceState.THINKING: frozenset(
        {LiveVoiceState.SPEAKING, LiveVoiceState.LISTENING, LiveVoiceState.CLOSED}
    ),
    LiveVoiceState.SPEAKING: frozenset(
        {LiveVoiceState.LISTENING, LiveVoiceState.CLOSED}
    ),
    LiveVoiceState.CLOSED: frozenset(),
}

_ERROR_MESSAGES: dict[str, str] = {
    "live_closed": "实时语音会话已关闭。",
    "live_invalid_transition": "实时语音状态迁移无效。",
    "live_no_loop": "实时语音播放需要运行中的事件循环。",
    "live_no_tts": "实时语音会话没有注入 TTS 播放函数。",
    "live_stt_failed": "实时语音的 STT 输入失败。",
}


class LiveVoiceError(RuntimeError):
    """One refused live-session operation with a stable code."""

    def __init__(self, code: str, *, detail: str = "") -> None:
        self.code = str(code)
        self.message = _ERROR_MESSAGES.get(self.code, _ERROR_MESSAGES["live_invalid_transition"])
        self.detail = str(detail)
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"success": False, "code": self.code, "error": self.message}
        if self.detail:
            body["detail"] = self.detail
        return body


@dataclass(frozen=True)
class TranscriptEntry:
    """One transcript line; ``revision`` increments while the text is partial."""

    seq: int
    role: str
    text: str
    final: bool
    at: float
    revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "role": self.role,
            "text": self.text,
            "final": self.final,
            "at": self.at,
            "revision": self.revision,
        }


class LiveVoiceSession:
    """Conversation state machine with cancellable speech and barge-in."""

    def __init__(
        self,
        *,
        stt_feed: Callable[[bytes], Any] | None = None,
        tts_speak: Callable[[str], Any] | None = None,
        tts_cancel: Callable[[], Any] | None = None,
        barge_in: Any = None,
        barge_in_rms: float = DEFAULT_BARGE_IN_RMS,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_transcripts: int = DEFAULT_MAX_TRANSCRIPTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stt_feed = stt_feed
        self._tts_speak = tts_speak
        self._tts_cancel = tts_cancel
        self._barge_in = barge_in
        self._barge_in_rms = max(0.0, min(1.0, float(barge_in_rms)))
        self._sample_rate = int(sample_rate)
        self._clock = clock
        self._lock = threading.RLock()
        self._state = LiveVoiceState.IDLE
        self._history: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_events)))
        self._events: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_events)))
        self._transcripts: deque[TranscriptEntry] = deque(
            maxlen=max(1, int(max_transcripts))
        )
        self._transcript_seq = 0
        self._event_seq = 0
        self._speech_task: asyncio.Task[Any] | None = None
        self._speech_loop: asyncio.AbstractEventLoop | None = None

    # -- introspection -----------------------------------------------------
    @property
    def state(self) -> LiveVoiceState:
        with self._lock:
            return self._state

    @property
    def speech_task(self) -> asyncio.Task[Any] | None:
        with self._lock:
            return self._speech_task

    def history(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(entry) for entry in self._history]

    def events(self, *, kind: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            snapshot = [dict(entry) for entry in self._events]
        if kind is not None:
            snapshot = [entry for entry in snapshot if entry.get("kind") == kind]
        if limit is not None and limit >= 0:
            snapshot = snapshot[-int(limit):] if limit else []
        return snapshot

    def transcripts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [entry.to_dict() for entry in self._transcripts]

    def _record(self, kind: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._event_seq += 1
            entry: dict[str, Any] = {
                "seq": self._event_seq,
                "kind": str(kind),
                "state": str(self._state),
                "at": float(self._clock()),
            }
            entry.update(fields)
            self._events.append(entry)
            return dict(entry)

    def _transition(self, target: LiveVoiceState, reason: str = "") -> None:
        with self._lock:
            current = self._state
            if current is LiveVoiceState.CLOSED:
                raise LiveVoiceError("live_closed")
            if target is current:
                return
            if target not in _ALLOWED_TRANSITIONS[current]:
                raise LiveVoiceError(
                    "live_invalid_transition",
                    detail=f"{current.value}->{target.value}",
                )
            self._state = target
            self._history.append(
                {
                    "from": current.value,
                    "to": target.value,
                    "reason": str(reason),
                    "at": float(self._clock()),
                }
            )

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """``idle -> listening`` (idempotent while already listening)."""
        with self._lock:
            self._transition(LiveVoiceState.LISTENING, "start")
        self._record("started")

    def close(self) -> bool:
        """Terminal close; idempotent.  Cancels a running playback task."""
        with self._lock:
            if self._state is LiveVoiceState.CLOSED:
                return False
            previous = self._state
            task, loop = self._speech_task, self._speech_loop
            self._speech_task = None
            self._state = LiveVoiceState.CLOSED
            self._history.append(
                {
                    "from": previous.value,
                    "to": LiveVoiceState.CLOSED.value,
                    "reason": "close",
                    "at": float(self._clock()),
                }
            )
        self._cancel_task(task, loop)
        self._fire_tts_cancel()
        self._record("closed")
        return True

    # -- transcripts -------------------------------------------------------
    def _last_open(self, role: str) -> tuple[int, TranscriptEntry] | None:
        for index in range(len(self._transcripts) - 1, -1, -1):
            candidate = self._transcripts[index]
            if candidate.role == role:
                return None if candidate.final else (index, candidate)
        return None

    def _upsert(
        self, role: str, text: str, *, final: bool
    ) -> TranscriptEntry:
        role_text = str(role)
        text_text = str(text)
        with self._lock:
            open_entry = self._last_open(role_text)
            if open_entry is not None:
                index, previous = open_entry
                entry = replace(
                    previous,
                    text=text_text,
                    final=bool(final),
                    revision=previous.revision + 1,
                    at=float(self._clock()),
                )
                self._transcripts[index] = entry
                return entry
            self._transcript_seq += 1
            entry = TranscriptEntry(
                seq=self._transcript_seq,
                role=role_text,
                text=text_text,
                final=bool(final),
                at=float(self._clock()),
                revision=0,
            )
            self._transcripts.append(entry)
            return entry

    def partial_transcript(self, text: str, *, role: str = "user") -> TranscriptEntry:
        """Update the open partial for ``role`` in place (same seq, revision+1)."""
        with self._lock:
            if self._state is LiveVoiceState.CLOSED:
                raise LiveVoiceError("live_closed")
            entry = self._upsert(role, text, final=False)
        self._record(
            "transcript", role=entry.role, transcript_seq=entry.seq,
            final=False, revision=entry.revision,
        )
        return entry

    def finalize_transcript(self, text: str, *, role: str = "user") -> TranscriptEntry:
        """Land the final text; a user final advances listening→thinking."""
        with self._lock:
            if self._state is LiveVoiceState.CLOSED:
                raise LiveVoiceError("live_closed")
            entry = self._upsert(role, text, final=True)
            if entry.role == "user":
                if self._state is LiveVoiceState.LISTENING:
                    self._transition(LiveVoiceState.TRANSCRIBING, "transcript_final")
                if self._state is LiveVoiceState.TRANSCRIBING:
                    self._transition(LiveVoiceState.THINKING, "transcript_ready")
        self._record(
            "transcript", role=entry.role, transcript_seq=entry.seq,
            final=True, revision=entry.revision,
        )
        return entry

    # -- speech ------------------------------------------------------------
    async def speak(self, text: str) -> asyncio.Task[Any] | None:
        """Start speaking ``text`` and return the cancellable playback task.

        ``thinking -> speaking`` happens before the task starts; when the task
        finishes the session returns to ``listening`` (unless an interrupt or
        ``close()`` already moved it).
        """
        speak = self._tts_speak
        if not callable(speak):
            raise LiveVoiceError("live_no_tts")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise LiveVoiceError("live_no_loop") from None
        with self._lock:
            if self._state is not LiveVoiceState.THINKING:
                raise LiveVoiceError(
                    "live_invalid_transition",
                    detail=f"{self._state.value}->speaking",
                )
            entry = self._upsert("assistant", text, final=True)
            self._transition(LiveVoiceState.SPEAKING, "speech_started")
        task = loop.create_task(self._speech_work(str(text), speak))
        with self._lock:
            self._speech_task = task
            self._speech_loop = loop
        task.add_done_callback(self._on_speech_done)
        self._record("speech_started", transcript_seq=entry.seq, chars=len(str(text)))
        return task

    async def _speech_work(self, text: str, speak: Callable[[str], Any]) -> Any:
        try:
            if inspect.iscoroutinefunction(speak):
                value = speak(text)
            else:
                value = await asyncio.to_thread(speak, text)
            if inspect.isawaitable(value):
                value = await value
            self._record("speech_done")
            return value
        except asyncio.CancelledError:
            self._record("speech_cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - a playback failure is an event
            log.debug("live_voice.speech_failed", extra={"error_type": type(exc).__name__})
            self._record("speech_failed", error=type(exc).__name__)
            return None

    def _on_speech_done(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            if self._speech_task is task:
                self._speech_task = None
            state = self._state
            cancelled = task.cancelled()
        self._record("speech_finished", cancelled=cancelled)
        if state is LiveVoiceState.SPEAKING:
            try:
                self._transition(LiveVoiceState.LISTENING, "speech_finished")
            except LiveVoiceError:
                return

    def _cancel_task(
        self, task: asyncio.Task[Any] | None, loop: asyncio.AbstractEventLoop | None
    ) -> None:
        if task is None or task.done():
            return
        target_loop = loop
        if target_loop is None:
            try:
                target_loop = task.get_loop()
            except (AttributeError, RuntimeError):
                target_loop = None
        if target_loop is None or target_loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is target_loop:
            task.cancel()
            return
        try:
            target_loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:  # pragma: no cover - loop closed between checks
            return

    def _fire_tts_cancel(self) -> None:
        stop = self._tts_cancel
        if not callable(stop):
            return
        try:
            value = stop()
        except Exception as exc:  # noqa: BLE001 - a player stop is best effort
            log.debug("live_voice.tts_cancel_failed", extra={"error_type": type(exc).__name__})
            return
        if inspect.isawaitable(value):
            try:
                asyncio.ensure_future(value)
            except RuntimeError:
                if inspect.iscoroutine(value):
                    value.close()

    def interrupt(self, reason: str = "interrupt") -> bool:
        """Cancel current playback and go ``speaking -> listening``.

        Safe from any thread: when the caller is not on the playback loop, the
        cancellation is scheduled onto it.
        """
        with self._lock:
            if self._state is not LiveVoiceState.SPEAKING:
                return False
            task, loop = self._speech_task, self._speech_loop
            self._transition(LiveVoiceState.LISTENING, f"interrupt:{reason}")
        self._record("interrupt", reason=str(reason))
        self._cancel_task(task, loop)
        self._fire_tts_cancel()
        return True

    async def interrupt_and_wait(self, reason: str = "interrupt", *, timeout: float = 1.0) -> bool:
        """Interrupt, then await the cancelled task (bounded by ``timeout``)."""
        with self._lock:
            task = self._speech_task
        interrupted = self.interrupt(reason)
        if task is not None:
            try:
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True),
                    timeout=max(0.0, float(timeout)),
                )
            except (TimeoutError, asyncio.CancelledError):
                pass
        return interrupted

    # -- audio -------------------------------------------------------------
    def on_audio_frame(self, pcm: bytes, *, sample_rate: int | None = None) -> dict[str, Any]:
        """Feed one PCM16 frame: STT input while listening, barge probe while speaking."""
        rate = self._sample_rate if sample_rate is None else int(sample_rate)
        payload = validate_pcm16_frame(pcm, rate)
        state = self.state
        if state is LiveVoiceState.SPEAKING:
            rms, _peak = pcm16_levels(payload)
            triggered = rms >= self._barge_in_rms or self._barge_trigger(payload, rate)
            if triggered:
                interrupted = self.interrupt("barge_in")
                self._record("barge_in", energy=round(rms, 6), interrupted=interrupted)
                return {"state": state.value, "barge_in": True, "energy": rms}
            return {"state": state.value, "barge_in": False, "energy": rms}
        if state is LiveVoiceState.LISTENING:
            fed = self._feed_stt(payload)
            return {"state": state.value, "fed": fed}
        return {"state": state.value, "ignored": True}

    def _feed_stt(self, payload: bytes) -> bool:
        feed = self._stt_feed
        if not callable(feed):
            return False
        try:
            value = feed(payload)
        except Exception as exc:  # noqa: BLE001 - a broken feed is an event, not a crash
            log.debug("live_voice.stt_feed_failed", extra={"error_type": type(exc).__name__})
            self._record("stt_feed_failed", error=type(exc).__name__)
            return False
        if inspect.isawaitable(value):
            try:
                asyncio.ensure_future(value)
            except RuntimeError:
                if inspect.iscoroutine(value):
                    value.close()
                self._record("stt_feed_failed", error="no_running_loop")
                return False
        return True

    def _barge_trigger(self, payload: bytes, rate: int) -> bool:
        trigger = self._barge_in
        if trigger is None:
            return False
        try:
            if callable(trigger):
                value = trigger(payload)
            else:
                process = getattr(trigger, "process", None)
                if not callable(process):
                    return False
                value = process(payload, rate)
        except Exception as exc:  # noqa: BLE001 - a failed trigger is just "no"
            log.debug("live_voice.barge_trigger_failed", extra={"error_type": type(exc).__name__})
            return False
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            return False
        return bool(value)

    # -- waiting -----------------------------------------------------------
    async def wait_until(self, state: LiveVoiceState | str, *, timeout: float = 2.0) -> bool:
        """Await (bounded) until the session occupies ``state``."""
        target = LiveVoiceState(state) if isinstance(state, str) else state
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            if self.state is target:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(STATE_POLL_SECONDS, remaining))

    def describe(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state.value,
                "transcripts": len(self._transcripts),
                "events": len(self._events),
                "history": len(self._history),
                "speaking": self._speech_task is not None and not self._speech_task.done(),
                "barge_in_rms": self._barge_in_rms,
                "sample_rate": self._sample_rate,
            }

    def __enter__(self) -> LiveVoiceSession:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


__all__ = [
    "DEFAULT_BARGE_IN_RMS",
    "DEFAULT_MAX_EVENTS",
    "DEFAULT_MAX_TRANSCRIPTS",
    "LiveVoiceError",
    "LiveVoiceSession",
    "LiveVoiceState",
    "TranscriptEntry",
]
