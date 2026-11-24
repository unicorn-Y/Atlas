"""DPI-aware coordinate mapping for Windows CUA.

Windows exposes three coordinate spaces that Computer Use has to reconcile:

* **physical pixels** -- what a Per-Monitor-v2 aware process sees from
  ``GetCursorPos``/``GetWindowRect`` and what ``mss`` captures;
* **logical (DIP) units** -- ``physical / dpi_scale`` as seen by a DPI-unaware
  process, with per-monitor origins that may be negative;
* **screenshot pixels** -- the (possibly downscaled) image delivered to the
  model, which may be smaller than the physical capture rectangle.

This module keeps the three spaces explicit.  Conversions are pure functions
(no Win32 dependency) so the scaling matrix can be unit-tested at 125 %, 150 %
and negative multi-monitor origins; the native driver feeds it real monitor
geometry from ``EnumDisplayMonitors`` + ``GetDpiForMonitor``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .errors import CUA_INVALID_ARGUMENT, CuaError


def _round_half_away(value: float) -> int:
    """Round like Win32 ``MulDiv`` (half away from zero), not Python's banker's rounding."""
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


@dataclass(frozen=True)
class PhysicalRect:
    """A rectangle in virtual-desktop physical pixels (negative origins allowed)."""

    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise CuaError(CUA_INVALID_ARGUMENT, "A rectangle needs positive width and height")

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x < self.right and self.y <= y < self.bottom

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


def logical_to_physical(
    x: float,
    y: float,
    *,
    scale: float = 1.0,
    origin_physical: tuple[int, int] = (0, 0),
    origin_logical: tuple[float, float] = (0.0, 0.0),
) -> tuple[int, int]:
    """Convert a logical (DIP) point to physical pixels for one monitor."""
    if scale <= 0:
        raise CuaError(CUA_INVALID_ARGUMENT, "DPI scale must be positive")
    px = origin_physical[0] + (x - origin_logical[0]) * scale
    py = origin_physical[1] + (y - origin_logical[1]) * scale
    return _round_half_away(px), _round_half_away(py)


def physical_to_logical(
    x: float,
    y: float,
    *,
    scale: float = 1.0,
    origin_physical: tuple[int, int] = (0, 0),
    origin_logical: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float]:
    """Convert a physical pixel point to logical (DIP) units for one monitor."""
    if scale <= 0:
        raise CuaError(CUA_INVALID_ARGUMENT, "DPI scale must be positive")
    lx = origin_logical[0] + (x - origin_physical[0]) / scale
    ly = origin_logical[1] + (y - origin_physical[1]) / scale
    return lx, ly


@dataclass(frozen=True)
class Monitor:
    """One physical display with its effective DPI scale."""

    monitor_id: int
    physical: PhysicalRect
    scale: float = 1.0
    device: str = ""

    def __post_init__(self) -> None:
        if self.scale <= 0:
            raise CuaError(CUA_INVALID_ARGUMENT, "Monitor scale must be positive")

    @property
    def logical_origin(self) -> tuple[float, float]:
        # A monitor's logical origin is its physical origin divided by its own
        # scale; this reproduces Windows' per-monitor DIP origin, including
        # negative coordinates for displays left of / above the primary.
        return (
            self.physical.x / self.scale,
            self.physical.y / self.scale,
        )

    @property
    def logical_bounds(self) -> dict[str, float]:
        return {
            "x": self.logical_origin[0],
            "y": self.logical_origin[1],
            "width": self.physical.width / self.scale,
            "height": self.physical.height / self.scale,
        }

    def logical_to_physical(self, x: float, y: float) -> tuple[int, int]:
        return logical_to_physical(
            x,
            y,
            scale=self.scale,
            origin_physical=(self.physical.x, self.physical.y),
            origin_logical=self.logical_origin,
        )

    def physical_to_logical(self, x: float, y: float) -> tuple[float, float]:
        return physical_to_logical(
            x,
            y,
            scale=self.scale,
            origin_physical=(self.physical.x, self.physical.y),
            origin_logical=self.logical_origin,
        )

    def contains_physical(self, x: float, y: float) -> bool:
        return self.physical.contains(x, y)

    def contains_logical(self, x: float, y: float) -> bool:
        width = self.physical.width / self.scale
        height = self.physical.height / self.scale
        return (
            self.logical_origin[0] <= x < self.logical_origin[0] + width
            and self.logical_origin[1] <= y < self.logical_origin[1] + height
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "monitor_id": self.monitor_id,
            "device": self.device,
            "physical": self.physical.as_dict(),
            "logical": self.logical_bounds,
            "scale": self.scale,
            "dpi": _round_half_away(self.scale * 96),
        }


@dataclass(frozen=True)
class MonitorTopology:
    """The multi-monitor layout, with lookups in both coordinate spaces."""

    monitors: tuple[Monitor, ...]

    @classmethod
    def from_monitors(cls, monitors: list[Monitor]) -> MonitorTopology:
        return cls(tuple(sorted(monitors, key=lambda monitor: monitor.monitor_id)))

    def monitor_at_physical(self, x: float, y: float) -> Monitor | None:
        return next((monitor for monitor in self.monitors if monitor.contains_physical(x, y)), None)

    def monitor_at_logical(self, x: float, y: float) -> Monitor | None:
        return next((monitor for monitor in self.monitors if monitor.contains_logical(x, y)), None)

    def logical_to_physical(self, x: float, y: float) -> tuple[int, int]:
        monitor = self.monitor_at_logical(x, y)
        if monitor is None:
            raise CuaError(
                CUA_INVALID_ARGUMENT, f"Logical point ({x}, {y}) is outside every monitor"
            )
        return monitor.logical_to_physical(x, y)

    def physical_to_logical(self, x: float, y: float) -> tuple[float, float]:
        monitor = self.monitor_at_physical(x, y)
        if monitor is None:
            raise CuaError(
                CUA_INVALID_ARGUMENT, f"Physical point ({x}, {y}) is outside every monitor"
            )
        return monitor.physical_to_logical(x, y)

    @property
    def virtual_physical_bounds(self) -> dict[str, int]:
        if not self.monitors:
            return {"x": 0, "y": 0, "width": 0, "height": 0}
        left = min(monitor.physical.x for monitor in self.monitors)
        top = min(monitor.physical.y for monitor in self.monitors)
        right = max(monitor.physical.right for monitor in self.monitors)
        bottom = max(monitor.physical.bottom for monitor in self.monitors)
        return {"x": left, "y": top, "width": right - left, "height": bottom - top}

    def as_dict(self) -> dict[str, Any]:
        return {
            "virtual_physical_bounds": self.virtual_physical_bounds,
            "monitors": [monitor.as_dict() for monitor in self.monitors],
        }


@dataclass(frozen=True)
class ScreenshotMapping:
    """Bind one delivered screenshot image to its physical capture rectangle.

    The model addresses screenshot pixels.  ``image_to_physical`` scales those
    to physical desktop pixels (the space ``SendInput``/``GetCursorPos`` use),
    and ``image_to_logical`` continues into the DPI-space of the captured
    monitor so callers can report either coordinate space consistently.
    """

    physical: PhysicalRect
    image_width: int
    image_height: int
    scale: float = 1.0

    def __post_init__(self) -> None:
        if self.image_width <= 0 or self.image_height <= 0:
            raise CuaError(CUA_INVALID_ARGUMENT, "A screenshot needs positive pixel dimensions")
        if self.scale <= 0:
            raise CuaError(CUA_INVALID_ARGUMENT, "DPI scale must be positive")

    @property
    def _x_ratio(self) -> float:
        return self.physical.width / self.image_width

    @property
    def _y_ratio(self) -> float:
        return self.physical.height / self.image_height

    def image_to_physical(self, px: float, py: float) -> tuple[int, int]:
        if not (0 <= px < self.image_width and 0 <= py < self.image_height):
            raise CuaError(
                CUA_INVALID_ARGUMENT,
                f"Screenshot pixel ({px}, {py}) is outside {self.image_width}x{self.image_height}",
            )
        return (
            _round_half_away(self.physical.x + px * self._x_ratio),
            _round_half_away(self.physical.y + py * self._y_ratio),
        )

    def physical_to_image(self, x: float, y: float) -> tuple[int, int]:
        if not self.physical.contains(x, y):
            raise CuaError(
                CUA_INVALID_ARGUMENT,
                f"Physical point ({x}, {y}) is outside the captured rectangle",
            )
        return (
            int((x - self.physical.x) / self._x_ratio),
            int((y - self.physical.y) / self._y_ratio),
        )

    def image_to_logical(self, px: float, py: float) -> tuple[float, float]:
        x, y = self.image_to_physical(px, py)
        monitor = Monitor(
            monitor_id=0,
            physical=self.physical,
            scale=self.scale,
        )
        return monitor.physical_to_logical(x, y)

    def logical_to_image(self, x: float, y: float) -> tuple[int, int]:
        monitor = Monitor(monitor_id=0, physical=self.physical, scale=self.scale)
        physical_x, physical_y = monitor.logical_to_physical(x, y)
        return self.physical_to_image(physical_x, physical_y)

    def as_dict(self) -> dict[str, Any]:
        return {
            "physical": self.physical.as_dict(),
            "image": {"width": self.image_width, "height": self.image_height},
            "scale": self.scale,
            "image_to_physical": {"x_ratio": self._x_ratio, "y_ratio": self._y_ratio},
        }


__all__ = [
    "Monitor",
    "MonitorTopology",
    "PhysicalRect",
    "ScreenshotMapping",
    "logical_to_physical",
    "physical_to_logical",
]
