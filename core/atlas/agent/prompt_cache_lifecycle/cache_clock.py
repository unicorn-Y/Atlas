"""Small monotonic cache-window tracker keyed by the full route and generation."""

from dataclasses import dataclass
import time
from typing import Callable
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class CacheWindow:
    route: tuple[str, str, str]
    generation: int
    refreshed_at: float
    expires_at: float

    def warm(self, now: float) -> bool:
        return now < self.expires_at


class CacheClock:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, ttl: float = 300.0):
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        self._clock, self.ttl = clock, float(ttl)
        self._windows: dict[str, CacheWindow] = {}

    @staticmethod
    def route_key(provider: str, base_url: str, model: str) -> tuple[str, str, str]:
        raw = base_url.strip()
        try:
            parsed = urlsplit(raw)
            normalized = urlunsplit(
                (
                    parsed.scheme.lower(),
                    parsed.netloc.lower(),
                    parsed.path,
                    parsed.query,
                    parsed.fragment,
                )
            )
        except ValueError:
            normalized = raw
        return (provider.strip().lower(), normalized, model.strip())

    def record(self, session_id: str, route: tuple[str, str, str], generation: int) -> CacheWindow:
        now = self._clock()
        old = self._windows.get(session_id)
        if old and (old.route != route or old.generation != generation):
            self.invalidate(session_id)
        result = CacheWindow(route, generation, now, now + self.ttl)
        self._windows[session_id] = result
        return result

    def window(
        self, session_id: str, route: tuple[str, str, str], generation: int
    ) -> CacheWindow | None:
        item = self._windows.get(session_id)
        if item is None or item.route != route or item.generation != generation:
            self.invalidate(session_id)
            return None
        if not item.warm(self._clock()):
            self.invalidate(session_id)
            return None
        return item

    def seconds_left(self, window: CacheWindow) -> float:
        return window.expires_at - self._clock()

    def invalidate(self, session_id: str) -> None:
        self._windows.pop(session_id, None)

    def idle_edge(self, session_id: str, route: tuple[str, str, str], generation: int) -> bool:
        item = self.window(session_id, route, generation)
        return item is None


def context_generation(messages: list[dict]) -> int:
    """Stable turn-independent generation: the newest durable summary carrier row id, or zero."""
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        metadata = message.get("display_metadata")
        snapshot = metadata.get("_atlas_session_snapshot") if isinstance(metadata, dict) else None
        if message.get("_compressed_summary") or snapshot or message.get("compressed_summary"):
            row_id = message.get("_row_id")
            return row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else 0
    return 0
