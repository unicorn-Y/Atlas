"""Frame provenance and semantic observation diffs for native CUA.

The registry deliberately stores the geometry that was visible when a frame
was issued. A caller can therefore fail closed before reusing coordinates from
a screenshot after its target window has moved or resized.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from .errors import CUA_STALE_SNAPSHOT, CuaDriverError


@dataclass(frozen=True)
class Frame:
    frame_id: int
    window_id: int | None
    geometry: tuple[int, int, int, int] | None
    semantic: Any = None
    state: Any = None


class FrameRegistry:
    """Monotonic per-process frame ids with geometry and dual diff baselines."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._next = 1
        self._frames: dict[int, Frame] = {}
        self._latest: dict[int | None, int] = {}
        self._semantic: dict[int | None, Any] = {}
        self._state: dict[int | None, Any] = {}

    def issue(self, *, window_id: int | None, geometry: tuple[int, int, int, int] | None,
              semantic: Any = None, state: Any = None) -> tuple[Frame, dict[str, Any]]:
        with self._lock:
            frame_id = self._next
            self._next += 1
            previous_semantic = self._semantic.get(window_id)
            previous_state = self._state.get(window_id)
            diff = {
                "semantic": _diff(previous_semantic, semantic),
                "state": _diff(previous_state, state),
                "has_baseline": window_id in self._semantic or window_id in self._state,
            }
            if semantic is not None:
                self._semantic[window_id] = semantic
            if state is not None:
                self._state[window_id] = state
            frame = Frame(frame_id, window_id, geometry, semantic, state)
            self._frames[frame_id] = frame
            self._latest[window_id] = frame_id
            # Bound memory while retaining ample history for in-flight calls.
            if len(self._frames) > 256:
                self._frames.pop(min(self._frames))
            return frame, diff

    def validate(self, frame_id: int, *, window_id: int | None,
                 geometry: tuple[int, int, int, int] | None) -> Frame:
        with self._lock:
            frame = self._frames.get(int(frame_id))
            if (frame is None or frame.window_id != window_id or frame.geometry != geometry
                    or self._latest.get(window_id) != int(frame_id)):
                raise CuaDriverError(
                    CUA_STALE_SNAPSHOT,
                    "The observed frame is stale; observe the target again before acting.",
                    details={"frame_id": int(frame_id), "possibly_sent": False},
                )
            return frame


def _diff(before: Any, after: Any) -> dict[str, list[Any]]:
    if before is None:
        return {"added": _flatten(after), "removed": [], "changed": []}
    old = _flatten(before)
    new = _flatten(after)
    return {
        "added": [new[k] for k in sorted(new.keys() - old.keys())],
        "removed": [old[k] for k in sorted(old.keys() - new.keys())],
        "changed": [{"key": k, "before": old[k], "after": new[k]}
                    for k in sorted(old.keys() & new.keys()) if old[k] != new[k]],
    }


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            out.update(_flatten(item, path))
        return out
    if isinstance(value, list):
        return {f"{prefix}[{i}]": item for i, item in enumerate(value)}
    return {prefix: value} if prefix else {"value": value}


__all__ = ["Frame", "FrameRegistry"]
