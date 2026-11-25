"""Detached Google Meet notetaker worker (``python -m atlas.meetings.google_meet.worker``).

The worker owns one meeting run.  It writes a heartbeat to ``status.json``
(``joining → joined → transcribing → leaving → ended | failed``) and appends
caption lines to ``transcript.txt``; the parent never blocks on it.

Backends are pluggable: ``browser`` drives headless Chromium (Playwright) and
scrapes Meet's live-caption region; ``stub`` emits deterministic captions so the
whole state machine can be exercised without a browser
(``ATLAS_MEET_BACKEND=stub``).  Captions attributed to the bot's own guest name
(a fake-microphone echo) are excluded.

Shutdown is cooperative: ``leave.request`` in the run directory, SIGTERM/SIGINT,
or ``duration_limit_s`` all end the run.  A ``finally`` block always writes the
terminal state and removes the ``.active.json`` guard, and (when
``audio.wav`` exists and the local ASR model is ready) appends a final
transcription of the recorded audio.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

from atlas.meetings.google_meet import models
from atlas.meetings.google_meet.process_manager import pid_alive
from atlas.meetings.google_meet.transcript import append_line, count_lines

logger = logging.getLogger(__name__)

_ECHO_SPEAKERS = {"unknown", "you"}

_CAPTION_OBSERVER_JS = """
() => {
  window.__atlasCaptionLog = window.__atlasCaptionLog || [];
  if (window.__atlasCaptionWired) {
    return window.__atlasCaptionLog.splice(0);
  }
  window.__atlasCaptionWired = true;
  window.__atlasCaptionSeen = window.__atlasCaptionSeen || new Set();
  const collect = () => {
    const nodes = document.querySelectorAll(
      'div[jsname="tgaKEf"], [aria-live="polite"] div'
    );
    nodes.forEach((node) => {
      const raw = (node.innerText || '').trim();
      if (!raw) return;
      const parts = raw.split('\\n').map((part) => part.trim()).filter(Boolean);
      if (!parts.length) return;
      const speaker = parts.length > 1 ? parts[0] : '';
      const body = parts.length > 1 ? parts.slice(1).join(' ') : parts[0];
      const key = speaker + '|' + body;
      if (window.__atlasCaptionSeen.has(key)) return;
      window.__atlasCaptionSeen.add(key);
      window.__atlasCaptionLog.push({
        ts: Date.now() / 1000.0, speaker: speaker, text: body, final: true
      });
    });
  };
  new MutationObserver(collect).observe(document.body, {
    subtree: true, childList: true, characterData: true
  });
  collect();
  return window.__atlasCaptionLog.splice(0);
}
"""


def _looks_like_human_speaker(speaker: str, bot_guest_name: str) -> bool:
    """Exclude our own fake-microphone echo and ambiguous/unknown labels."""
    value = str(speaker or "").strip()
    if not value:
        return False
    lowered = value.lower()
    bot = str(bot_guest_name or "").strip().lower()
    return lowered not in _ECHO_SPEAKERS and lowered != bot


class StubBackend:
    """Deterministic caption source for tests and for machines without a browser."""

    name = "stub"

    def __init__(self, config: models.MeetConfig) -> None:
        self.config = config
        self._index = 0
        self._speakers = ("Alice", "Bob", config.guest_name, "Unknown", "")

    async def start(self) -> None:
        return None

    async def next_captions(self) -> list[dict[str, Any]]:
        speaker = self._speakers[self._index % len(self._speakers)]
        number = self._index + 1
        self._index += 1
        return [
            {
                "ts": time.time(),
                "speaker": speaker,
                "text": f"模拟字幕 {number}：本周进度同步与风险确认。",
                "final": True,
            }
        ]

    async def close(self) -> None:
        return None


class BrowserBackend:
    """Headless Chromium + Meet live-captions scraping (best effort)."""

    name = "browser"

    def __init__(self, config: models.MeetConfig) -> None:
        self.config = config
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=not self.config.headed,
            args=[
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        self._context = await self._browser.new_context(
            permissions=["microphone"],
            viewport={"width": 1280, "height": 800},
        )
        self._page = await self._context.new_page()
        await self._page.goto(
            self.config.meeting_url, wait_until="domcontentloaded", timeout=30_000
        )
        await self._click_join()
        await self._page.evaluate(_CAPTION_OBSERVER_JS)

    async def _click_join(self) -> None:
        from playwright.async_api import Error as PlaywrightError

        selectors = (
            'button:has-text("Join now")',
            'button:has-text("立即加入")',
            'button:has-text("Ask to join")',
            'button:has-text("请求加入")',
        )
        for selector in selectors:
            try:
                await self._page.click(selector, timeout=2000)
                return
            except PlaywrightError:
                logger.warning("[meet] join selector not present: %s", selector)
        logger.warning("[meet] no join button matched; waiting in the lobby")

    async def next_captions(self) -> list[dict[str, Any]]:
        if self._page is None:
            return []
        rows = await self._page.evaluate(_CAPTION_OBSERVER_JS)
        return [row for row in rows if isinstance(row, dict)]

    async def close(self) -> None:
        for closer in (
            getattr(self._context, "close", None),
            getattr(self._browser, "close", None),
            getattr(self._playwright, "stop", None),
        ):
            if closer is None:
                continue
            try:
                await closer()
            except Exception:
                logger.debug("[meet] browser teardown step failed", exc_info=True)


def _select_backend(config: models.MeetConfig) -> StubBackend | BrowserBackend:
    # The environment override exists so tests (and headless deployments) can
    # force the stub without editing the per-run config document.
    requested = (
        os.environ.get("ATLAS_MEET_BACKEND") or config.backend or "auto"
    ).strip().lower()
    if requested in {"", "auto"}:
        requested = "browser" if importlib.util.find_spec("playwright") else "stub"
    if requested == "browser":
        return BrowserBackend(config)
    if requested == "stub":
        return StubBackend(config)
    logger.warning("[meet] unknown backend %r; using stub", requested)
    return StubBackend(config)


def _write_status(
    config: models.MeetConfig,
    state: str,
    *,
    detail: str = "",
    started_at: float | None = None,
) -> None:
    if not config.status_path:
        return
    elapsed = max(0.0, time.time() - started_at) if started_at else 0.0
    document = models.StatusDoc(
        state=state,
        detail=detail,
        run_id=config.run_id,
        meeting_url=config.meeting_url,
        updated_at=time.time(),
        transcript_lines=count_lines(config.transcript_path),
        elapsed_s=round(elapsed, 1),
    )
    models.write_json_atomic(config.status_path, document.as_dict())


def _control_path(config: models.MeetConfig) -> Path:
    if config.control_path:
        return Path(config.control_path)
    return Path(config.run_dir) / "leave.request"


def _install_stop_handlers(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event, reason: dict[str, str]
) -> None:
    def _request(sig: int) -> None:
        reason.setdefault("value", f"signal_{int(sig)}")
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows event loops do not implement POSIX signal handlers; the
            # parent terminates the process directly when a soft stop fails.
            logger.debug("[meet] signal handler unavailable for %s", sig)


async def _run_caption_loop(
    config: models.MeetConfig,
    backend: StubBackend | BrowserBackend,
    stop: asyncio.Event,
    started_at: float,
) -> str:
    interval = max(0.02, float(config.caption_interval_s or 0.1))
    control = _control_path(config)
    limit_s = int(config.duration_limit_s or 0)
    deadline = started_at + limit_s if limit_s > 0 else None
    produced = 0
    while not stop.is_set():
        if control.exists():
            return "leave_requested"
        if deadline is not None and time.time() >= deadline:
            return "duration_limit"
        if config.parent_pid and not pid_alive(config.parent_pid):
            return "parent_exited"
        captions = await backend.next_captions()
        wrote = False
        for caption in captions:
            if not isinstance(caption, dict) or not caption.get("final", True):
                continue
            speaker = str(caption.get("speaker") or "")
            if not _looks_like_human_speaker(speaker, config.guest_name):
                continue
            text = str(caption.get("text") or "").strip()
            if not text:
                continue
            append_line(
                config.transcript_path,
                speaker=speaker,
                text=text,
                final=True,
                ts=caption.get("ts"),
            )
            produced += 1
            wrote = True
            if produced >= max(1, int(config.max_caption_lines or 2000)):
                return "caption_limit"
        if wrote:
            _write_status(
                config,
                models.STATE_TRANSCRIBING,
                detail=f"captions={produced}",
                started_at=started_at,
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
    return "stop_requested"


async def _maybe_transcribe_audio(config: models.MeetConfig) -> str:
    """Append a local-ASR fallback line for ``audio.wav`` when the model is ready."""
    audio_path = Path(config.run_dir) / "audio.wav"
    if not audio_path.is_file():
        return "audio=none"
    try:
        from atlas.asr import ASRManager
    except ImportError:
        logger.warning("[meet] local ASR module unavailable; skipping audio fallback")
        return "asr=unavailable"
    try:
        manager = ASRManager()
        if not bool(manager.status().get("ready")):
            return "asr=model_not_ready"
        payload = audio_path.read_bytes()
        text = await asyncio.to_thread(manager.transcribe_audio_bytes, payload)
    except (OSError, ValueError, RuntimeError):
        logger.warning("[meet] local ASR fallback failed", exc_info=True)
        return "asr=failed"
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return "asr=empty"
    append_line(config.transcript_path, speaker="local-asr", text=cleaned, final=True)
    return "asr=transcribed"


def _cleanup_active(config: models.MeetConfig) -> None:
    """Remove our guard record only when it still belongs to this run."""
    if not config.active_path:
        return
    record = models.read_json(config.active_path)
    if record is None:
        return
    if str(record.get("token") or "") != str(config.token or ""):
        logger.warning("[meet] active record belongs to another run; leaving it")
        return
    with contextlib.suppress(FileNotFoundError, PermissionError):
        Path(config.active_path).unlink()


async def run(config: models.MeetConfig) -> int:
    """Execute one meeting run; returns the process exit code."""
    started_at = time.time()
    backend: StubBackend | BrowserBackend | None = None
    state = models.STATE_FAILED
    detail = ""
    stop = asyncio.Event()
    reason: dict[str, str] = {}
    _install_stop_handlers(asyncio.get_running_loop(), stop, reason)
    try:
        models.validate_meeting_url(config.meeting_url)
        Path(config.run_dir).mkdir(parents=True, exist_ok=True)
        Path(config.transcript_path).parent.mkdir(parents=True, exist_ok=True)
        if not Path(config.transcript_path).exists():
            Path(config.transcript_path).touch()
        _write_status(config, models.STATE_JOINING, started_at=started_at)
        backend = _select_backend(config)
        await backend.start()
        _write_status(config, models.STATE_JOINED, detail="joined", started_at=started_at)
        hold = max(0.0, float(config.join_hold_s or 0.0))
        if hold:
            await asyncio.sleep(hold)
        _write_status(config, models.STATE_TRANSCRIBING, started_at=started_at)
        detail = await _run_caption_loop(config, backend, stop, started_at)
        if stop.is_set() and reason.get("value"):
            detail = reason["value"]
        _write_status(config, models.STATE_LEAVING, detail=detail, started_at=started_at)
        state = models.STATE_ENDED
    except models.MeetingUrlError as exc:
        detail = f"invalid_url: {exc}"
        logger.warning("[meet] refusing invalid meeting URL: %s", exc)
    except asyncio.CancelledError:
        detail = "cancelled"
        raise
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        logger.exception("[meet] worker failed")
    finally:
        if backend is not None:
            await backend.close()
        asr_detail = await _maybe_transcribe_audio(config)
        final_detail = "; ".join(part for part in (detail, asr_detail) if part)
        _write_status(config, state, detail=final_detail, started_at=started_at)
        _cleanup_active(config)
    return 0 if state == models.STATE_ENDED else 1


def load_config(path: str | Path) -> models.MeetConfig:
    data = models.read_json(path)
    if data is None:
        raise ValueError(f"cannot read meeting worker config: {path}")
    return models.MeetConfig.from_dict(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="atlas.meetings.google_meet.worker")
    parser.add_argument("--config", required=True, help="path to the run config JSON")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = load_config(args.config)
    except (OSError, ValueError, TypeError) as exc:
        sys.stderr.write(f"google_meet worker: {exc}\n")
        return 2
    try:
        return asyncio.run(run(config))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BrowserBackend",
    "StubBackend",
    "main",
    "run",
    "_looks_like_human_speaker",
]
