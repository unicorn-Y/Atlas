"""Current-time and optional terminal/tmux context for one assembly.

The clock is injected (``Clock``), so tests freeze time; the display zone is
explicit or resolved once through the existing ``atlas.time_context`` helpers,
never through the process machine's implicit local zone at format time. Output
is ISO-8601 with the UTC offset and the IANA zone in brackets, for example
``2026-11-24T09:30:00+08:00[Asia/Shanghai]``: an offset alone is ambiguous
across DST transitions, and the zone alone hides the instant's offset.

Terminal context is opt-in twice over: a host must pass an ``env`` mapping to
enable detection (or pass a pre-resolved ``TerminalContext``), and nothing is
rendered unless a tmux pane is present. A process that merely inherited
``TMUX``/``TMUX_PANE`` from an ancestor cannot be told apart from a real pane
without executing tmux, so a host that cares passes the verified context.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "Clock",
    "FrozenClock",
    "SystemClock",
    "TerminalContext",
    "TimeContext",
    "build_time_context",
    "detect_terminal_context",
    "format_instant",
    "format_utc",
    "render_time_context",
    "resolve_zone",
]

_WEEKDAYS = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)

TIME_CONTEXT_HEADING = "# Current time"


class Clock(Protocol):
    """A source of the current instant."""

    def now(self) -> datetime:
        """Return an aware datetime."""


@dataclass(frozen=True, slots=True)
class SystemClock:
    """Wall clock in UTC; converted to the display zone at render time."""

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class FrozenClock:
    """A clock pinned to one aware instant, for deterministic tests."""

    instant: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.instant, datetime):
            raise TypeError("FrozenClock.instant must be a datetime")
        if self.instant.tzinfo is None or self.instant.utcoffset() is None:
            raise ValueError("FrozenClock.instant must be timezone-aware")

    def now(self) -> datetime:
        return self.instant


@dataclass(frozen=True, slots=True)
class TerminalContext:
    """Terminal/tmux location facts; only non-empty fields are rendered."""

    tmux_session: str | None = None
    tmux_window: str | None = None
    tmux_pane: str | None = None
    tmux_layout: str | None = None
    terminal_program: str | None = None

    def is_empty(self) -> bool:
        """True when there is nothing worth injecting."""
        return not any((
            self.tmux_session,
            self.tmux_window,
            self.tmux_pane,
            self.tmux_layout,
            self.terminal_program,
        ))

    def render(self) -> str:
        """Render one deterministic line per present fact group."""
        lines: list[str] = []
        tmux_parts = [
            part for part in (
                f"pane {self.tmux_pane}" if self.tmux_pane else "",
                f"session {self.tmux_session}" if self.tmux_session else "",
                f"window {self.tmux_window}" if self.tmux_window else "",
                f"layout {self.tmux_layout}" if self.tmux_layout else "",
            ) if part
        ]
        if tmux_parts:
            lines.append("Tmux: " + ", ".join(tmux_parts))
        if self.terminal_program:
            lines.append(f"Terminal: {self.terminal_program}")
        return "\n".join(lines)


def detect_terminal_context(env: Mapping[str, str] | None = None) -> TerminalContext | None:
    """Map an environment snapshot to terminal context, or ``None``.

    Only a tmux pane is treated as terminal context worth injecting: a plain
    ``TERM_PROGRAM`` describes the terminal emulator, not where the agent runs.
    """
    effective = os.environ if env is None else env
    pane = str(effective.get("TMUX_PANE") or "").strip()
    socket = str(effective.get("TMUX") or "").strip()
    if not pane or not socket:
        return None
    program = str(effective.get("TERM_PROGRAM") or "").strip() or None
    return TerminalContext(tmux_pane=pane, terminal_program=program)


def _default_zone_name(config: Any = None) -> str:
    """Resolve the configured/system zone through the existing Atlas helper."""
    try:
        from atlas.time_context import timezone_name

        return timezone_name(config)
    except (ValueError, OSError, ImportError, KeyError, TypeError, RuntimeError):
        return "UTC"


def resolve_zone(timezone: str | None = None, *, config: Any = None) -> ZoneInfo:
    """Resolve an explicit or default IANA zone.

    An explicit invalid name raises ``ValueError``; the default path falls back
    to UTC so an assembly never fails because the host zone is unreadable.
    """
    if timezone is not None:
        name = timezone
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"invalid IANA timezone: {name!r}") from exc
    name = _default_zone_name(config)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def format_instant(instant: datetime, zone: ZoneInfo) -> str:
    """ISO-shaped local time with offset and IANA zone, e.g. ``...+08:00[Asia/Shanghai]``."""
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("instant must be timezone-aware")
    local = instant.astimezone(zone)
    return f"{local.isoformat(timespec='seconds')}[{zone.key}]"


def format_utc(instant: datetime) -> str:
    """ISO-shaped UTC time used as the unambiguous cross-zone anchor."""
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("instant must be timezone-aware")
    return instant.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class TimeContext:
    """One rendered time reading plus the facts it came from."""

    now_iso: str
    utc_iso: str
    zone: str
    weekday: str
    instant: datetime
    terminal: TerminalContext | None = None

    def render(self) -> str:
        lines = [
            TIME_CONTEXT_HEADING,
            f"Now: {self.now_iso}",
            f"UTC: {self.utc_iso}",
            f"Weekday: {self.weekday}",
        ]
        if self.terminal is not None and not self.terminal.is_empty():
            lines.append(self.terminal.render())
        return "\n".join(lines)


def build_time_context(
    now: datetime,
    *,
    timezone: str | None = None,
    terminal: TerminalContext | None = None,
    config: Any = None,
) -> TimeContext:
    """Format ``now`` for the display zone and attach optional location facts."""
    zone = resolve_zone(timezone, config=config)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return TimeContext(
        now_iso=format_instant(now, zone),
        utc_iso=format_utc(now),
        zone=zone.key,
        weekday=_WEEKDAYS[now.astimezone(zone).weekday()],
        instant=now,
        terminal=terminal,
    )


def render_time_context(
    now: datetime,
    *,
    timezone: str | None = None,
    terminal: TerminalContext | None = None,
    config: Any = None,
) -> str:
    """Convenience wrapper returning only the rendered text."""
    return build_time_context(
        now, timezone=timezone, terminal=terminal, config=config,
    ).render()
