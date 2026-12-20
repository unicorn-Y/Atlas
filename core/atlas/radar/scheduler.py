"""Async per-source polling. Ingestion and intelligence do not block the event loop."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
import re
from datetime import datetime, timezone
from time import monotonic, time

from .sources.base import DEFAULT_TIMEOUT, PLUGINS, QuietSkip, RateLimit, SourceError
from .sources.registry import validate_source


def _safe_error(exc):
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(exc, SourceError):
        code = str(exc)
        if re.fullmatch(r"http_[1-5][0-9]{2}",code) or code in {
            "unsafe_destination","unsupported_proxy","invalid_headers","unsupported_encoding",
            "response_too_large","timeout","invalid_feed","channel_preview_unavailable",
        }:
            return code
    return "collection_failed"


@dataclass
class _HostState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0
    next_start: float = 0.0
    blocked_until: float = 0.0
    status: int = 429


class _HostGate:
    """Pace actual request destinations, including each retry and redirect hop."""

    def __init__(self):
        self.hosts = {}

    async def __call__(self, host, operation):
        host = host.rstrip(".").lower()
        if host not in self.hosts:
            now = monotonic()
            self.hosts = {key: value for key, value in self.hosts.items()
                          if value.users or value.next_start > now or value.blocked_until > time()}
        state = self.hosts.setdefault(host, _HostState())
        state.users += 1
        try:
            await state.lock.acquire()
        except BaseException:
            state.users -= 1
            raise
        try:
            if state.blocked_until > time():
                exc = RateLimit(state.status, None)
                exc.not_before = state.blocked_until
                raise exc
            delay = state.next_start - monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        except BaseException:
            state.lock.release()
            state.users -= 1
            raise

        async def run_and_release():
            try:
                return await operation()
            except RateLimit as exc:
                state.status = exc.status
                state.blocked_until = max(time() + 1.5, exc.not_before)
                raise
            finally:
                # Spacing after completion also covers delay obtaining a worker thread.
                state.next_start = monotonic() + 1.5
                state.lock.release()
                state.users -= 1

        # Cancelling the waiter cannot cancel a blocking socket read in its worker.
        # Hold the host lock until that read actually finishes, without starting more hops.
        worker = asyncio.create_task(run_and_release())
        worker.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return await asyncio.shield(worker)


class RadarScheduler:
    def __init__(self, db, *, fetcher=None, pipeline=None):
        self.db = db
        self.fetcher = fetcher  # internal test seam; never serialized or user-configurable
        self.pipeline = pipeline
        self.task = None
        self._active = set()
        self._next = {}
        self._gate = asyncio.Semaphore(4)
        self._host_gate = _HostGate()
        self._project_lock = asyncio.Lock()

    def _project(self):
        if self.pipeline is None:
            from .pipeline import run_pipeline
            return run_pipeline(self.db)
        return self.pipeline(self.db)

    async def _project_batch(self, results):
        if any(row["status"]=="ok" and row["items_fetched"] for row in results):
            try:
                async with self._project_lock:
                    await asyncio.to_thread(self._project)
            except Exception:
                for row in results:
                    if row["status"]=="ok" and row["items_fetched"]:
                        row["status"] = "error"
                        await asyncio.to_thread(self.db.record_health, row["source_id"], "error", row["items_fetched"], "pipeline_failed")
        return results

    async def poll_source(self, source_id):
        rows = await self._project_batch([await self._poll(source_id)])
        return rows[0]

    async def poll_all_enabled(self):
        sources = await asyncio.to_thread(self.db.list_sources)
        return await self._project_batch(await asyncio.gather(*(self._poll(s.id) for s in sources if s.enabled)))

    async def _poll(self, source_id):
        def receipt(status,count=0):
            return {"source_id":source_id,"status":status,"items_fetched":count}
        if source_id in self._active:
            return receipt("busy")
        self._active.add(source_id)
        try:
            async with self._gate:
                s = await asyncio.to_thread(self.db.get_source, source_id)
                if not s:
                    return receipt("not_found")
                if not s.enabled:
                    return receipt("disabled")
                min_sec = 900 if s.kind=="playwright" else 120 if s.kind=="github" and not os.getenv("GITHUB_TOKEN") else 30
                until = await asyncio.to_thread(self.db.retry_until,source_id)
                if time() < until:
                    self._next[source_id] = monotonic() + min(86400, until-time())
                    return receipt("cooldown")
                # Honour floors and server failures across restarts, including manually triggered calls.
                health = next((h for h in await asyncio.to_thread(self.db.list_health) if h.source_id==s.id), None)
                if health and health.last_attempt_at:
                    backoff = min(86400,min_sec * 2**min(health.consecutive_failures,9)) if health.last_error in ("http_429","http_403") else min_sec
                    if (datetime.now(timezone.utc)-datetime.fromisoformat(health.last_attempt_at)).total_seconds() < backoff:
                        self._next[s.id] = max(self._next.get(s.id,0),monotonic()+min_sec)
                        return receipt("cooldown")
                status, error, count, retry_at = "ok", "", 0, 0
                try:
                    validate_source(s)
                    source = PLUGINS[s.kind](s, self.fetcher, host_gate=self._host_gate)
                    batch = await asyncio.wait_for(source.collect(),timeout=min(120,s.config_json.get("timeout_sec",DEFAULT_TIMEOUT)*12))
                    # Do not insert if the operator has removed/disabled/replaced the source while fetching.
                    if await asyncio.to_thread(self.db.get_source,s.id) != s:
                        return receipt("changed")
                    count = len(set(await asyncio.to_thread(self.db.upsert_items, batch)))
                except QuietSkip as exc:
                    status = str(exc) if str(exc) in {"disabled","unconfigured","missing_optional_dep"} else "unconfigured"
                except Exception as exc:
                    status,error = "error",_safe_error(exc)
                    if isinstance(exc, RateLimit):
                        retry_at = exc.not_before
                await asyncio.to_thread(self.db.record_health, s.id,status,count,error,retry_at)
                self._next[s.id] = monotonic() + max(min_sec,s.poll_interval_sec)
                return receipt(status,count)
        finally:
            self._active.discard(source_id)

    async def _loop(self):
        while True:
            try:
                sources = await asyncio.to_thread(self.db.list_sources)
                now = monotonic()
                due = [s for s in sources if s.enabled and now >= self._next.get(s.id,0)]
                await self._project_batch(await asyncio.gather(*(self._poll(s.id) for s in due)))
            except Exception:
                # e.g. a temporarily unavailable volume; retry next tick. Cancellation propagates.
                pass
            await asyncio.sleep(5)

    async def start(self):
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._loop(),name="atlas-radar")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
