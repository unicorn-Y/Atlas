"""Native interactive terminal UI for Atlas.

Public surface:

* :func:`run_atlas_tui` — the TUI entry point used by ``atlas chat``.
* :func:`run_atlas_plain` — the line-oriented ``--cli`` fallback.
* :class:`LineEditor` / :class:`KeyDecoder` — pure editing and key decoding.
* :class:`EventStreamRenderer` — orchestrator event rendering.
* :class:`TerminalModeGuard` — console mode save/restore.
* :class:`SessionPicker` — read-only session listing and resume.

Importing this package has no terminal, network or filesystem side effects.
"""

from __future__ import annotations

from atlas.tui.app import (
    AsyncReaderKeySource,
    AtlasTuiApp,
    KeySource,
    StreamKeySource,
    run_atlas_tui,
)
from atlas.tui.completion import CompletionEngine, CompletionItem, CompletionResult
from atlas.tui.editor import LineEditor, apply_key
from atlas.tui.event_stream import (
    ApprovalBroker,
    ApprovalRequest,
    EventStreamRenderer,
    ToolDisplay,
    TurnState,
    UsageTotals,
)
from atlas.tui.history import HistoryStore
from atlas.tui.keys import KeyAction, KeyDecoder, KeyEvent, decode_keys
from atlas.tui.plain import run_atlas_plain
from atlas.tui.session_picker import (
    ResumeView,
    SessionPicker,
    SessionSummary,
    TranscriptEntry,
)
from atlas.tui.terminal import TerminalModeGuard, terminal_mode_guard

__all__ = [
    "ApprovalBroker",
    "ApprovalRequest",
    "AsyncReaderKeySource",
    "AtlasTuiApp",
    "CompletionEngine",
    "CompletionItem",
    "CompletionResult",
    "EventStreamRenderer",
    "HistoryStore",
    "KeyAction",
    "KeyDecoder",
    "KeyEvent",
    "KeySource",
    "LineEditor",
    "ResumeView",
    "SessionPicker",
    "SessionSummary",
    "StreamKeySource",
    "TerminalModeGuard",
    "ToolDisplay",
    "TranscriptEntry",
    "TurnState",
    "UsageTotals",
    "apply_key",
    "decode_keys",
    "run_atlas_plain",
    "run_atlas_tui",
    "terminal_mode_guard",
]
