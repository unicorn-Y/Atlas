"""Shared mutable session state for the native Atlas TUI."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from atlas.tui.session_picker import TranscriptEntry

__all__ = ["TuiSessionState"]


@dataclass(slots=True)
class TuiSessionState:
    """The conversation the TUI is currently attached to."""

    conversation_id: str
    workspace: Path
    model: str | None = None
    daybreak: bool = False
    transcript: list[TranscriptEntry] = field(default_factory=list)
    title: str | None = None
