"""Controlled warming on Atlas ModelRouter with route and generation fencing."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from weakref import WeakKeyDictionary
from typing import Any

import httpx

from atlas.models.usage_meter import measure_usage

from .cache_clock import CacheClock
from .route_learner import RouteLearner

log = logging.getLogger(__name__)
RouteKey = tuple[str, str, str]


@dataclass(frozen=True, slots=True, eq=False)
class CacheWitness:
    session_id: str
    route: RouteKey
    generation: int


@dataclass(slots=True)
class _WarmRun:
    stream: Any
    worker: asyncio.Task[bool]
    cancelled: bool = False


def route_cache_key(route: Any) -> RouteKey:
    provider = "/".join((route.provider, route.api_mode, getattr(route, "provider_id", "") or ""))
    credential = sha256((route.key or "").encode()).hexdigest()[:16]
    model = f"{route.wire_model or route.model}:{credential}"
    return CacheClock.route_key(provider, route.base_url or "", model)


def _has_cache_usage(usage: Any) -> bool:
    measurement = measure_usage(usage)
    return bool(measurement.cache_read_tokens or measurement.cache_write_tokens)


def _drain_warming_stream(stream: Any) -> bool:
    used = False
    try:
        for chunk in stream:
            usage = chunk.get("usage") if isinstance(chunk, dict) else getattr(chunk, "usage", None)
            if usage is not None:
                used |= _has_cache_usage(usage)
        return used
    finally:
        stream.close()


class PromptCacheLifecycle:
    def __init__(
        self,
        clock: CacheClock | None = None,
        learner: RouteLearner | None = None,
        *,
        warm_lead_seconds: float = 30.0,
        max_sessions: int = 512,
    ):
        self.clock = clock or CacheClock()
        self.learner = learner or RouteLearner()
        self.warm_lead_seconds = max(0.0, float(warm_lead_seconds))
        self._max_sessions = max(1, int(max_sessions))
        self._runs: dict[str, _WarmRun] = {}
        self._witnesses: OrderedDict[str, CacheWitness] = OrderedDict()

    async def activate(self, session_id: str, route: Any, generation: int) -> CacheWitness:
        """Invalidate an old window synchronously and drain its work before using the new route."""
        route_key = route_cache_key(route)
        old = self._witnesses.get(session_id)
        if old is not None and (old.route, old.generation) == (route_key, generation):
            self._witnesses.move_to_end(session_id)
            return old
        witness = CacheWitness(session_id, route_key, generation)
        self.clock.invalidate(session_id)
        self._witnesses[session_id] = witness
        self._witnesses.move_to_end(session_id)
        evicted = []
        while len(self._witnesses) > self._max_sessions:
            expired, _ = self._witnesses.popitem(last=False)
            self.clock.invalidate(expired)
            evicted.append(expired)
        await self._stop_run(session_id)
        for expired in evicted:
            await self._stop_run(expired)
        return witness

    def observe_completion(self, witness: CacheWitness, usage: Any) -> None:
        if self._witnesses.get(witness.session_id) is not witness or usage is None:
            return
        cached = _has_cache_usage(usage)
        self.learner.observe(witness.route, success=cached)
        if cached:
            self.clock.record(witness.session_id, witness.route, witness.generation)

    def should_warm(self, session_id: str, route: RouteKey, generation: int) -> bool:
        if not self.learner.eligible(route):
            return False
        window = self.clock.window(session_id, route, generation)
        return window is not None and 0 < self.clock.seconds_left(window) <= self.warm_lead_seconds

    async def warm_with_router(
        self,
        witness: CacheWitness,
        route: Any,
        router: Any,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Send at most one token and renew only on provider-reported cache activity."""
        session_id = witness.session_id
        if (
            self._witnesses.get(session_id) is not witness
            or witness.route != route_cache_key(route)
            or session_id in self._runs
            or not self.should_warm(session_id, witness.route, witness.generation)
        ):
            return False
        try:
            stream = router.stream(
                route,
                messages,
                tools=tools or [],
                max_tokens=1,
                timeout=httpx.Timeout(5.0),
                stream_options={"include_usage": True},
                _atlas_allow_transport_retries=False,
            )
        except (httpx.HTTPError, OSError, ValueError, RuntimeError):
            log.debug("Prompt cache stream could not be opened", exc_info=True)
            return False
        run = _WarmRun(
            stream, asyncio.create_task(asyncio.to_thread(_drain_warming_stream, stream))
        )
        self._runs[session_id] = run
        try:
            used = await asyncio.shield(run.worker)
        except asyncio.CancelledError:
            await self._stop_run(session_id)
            raise
        except (httpx.HTTPError, OSError, ValueError, RuntimeError):
            log.debug("Prompt cache warming failed", exc_info=True)
            return False
        finally:
            if self._runs.get(session_id) is run:
                del self._runs[session_id]
        if not used or run.cancelled or self._witnesses.get(session_id) is not witness:
            return False
        self.clock.record(session_id, witness.route, witness.generation)
        return True

    async def _stop_run(self, session_id: str) -> None:
        run = self._runs.get(session_id)
        if run is None:
            return
        if not run.cancelled:
            run.cancelled = True
            try:
                run.stream.abort()
            except (httpx.HTTPError, OSError, ValueError, RuntimeError):
                log.debug("Prompt cache stream abort reported an error", exc_info=True)
        try:
            await asyncio.shield(run.worker)
        except (httpx.HTTPError, OSError, ValueError, RuntimeError):
            pass

    async def cancel(self, session_id: str) -> None:
        self._witnesses.pop(session_id, None)
        self.clock.invalidate(session_id)
        await self._stop_run(session_id)

    async def generation_changed(self, session_id: str) -> None:
        await self.cancel(session_id)

    async def close(self) -> None:
        sessions = set(self._witnesses) | set(self._runs)
        await asyncio.gather(*(self.cancel(session_id) for session_id in sessions))


_lifecycles: WeakKeyDictionary = WeakKeyDictionary()
_lifecycles_lock = threading.Lock()


def lifecycle_for(profile_root: str | Path) -> PromptCacheLifecycle:
    """One cache lifecycle per Atlas profile in the current event loop."""
    loop = asyncio.get_running_loop()
    profile = Path(profile_root).resolve()
    with _lifecycles_lock:
        profiles = _lifecycles.setdefault(loop, {})
        if profile not in profiles:
            profiles[profile] = PromptCacheLifecycle()
        return profiles[profile]
