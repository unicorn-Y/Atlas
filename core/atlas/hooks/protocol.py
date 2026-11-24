"""Dialect-neutral hook protocol over Atlas' existing hook runtime.

This module is a **facade**, not a second implementation.  Parsing, matcher
semantics, the subprocess contract and the per-hook fingerprint trust decision
all stay in :mod:`atlas.runtime.hooks` (and :mod:`atlas.engine.kernel.hook_runtime`
for process primitives).  What lives here is the neutral vocabulary the DSH
``hook-protocol`` package defines, mapped onto the records Atlas already
produces, so new consumers (workspace trust, disposer, API surfaces) have one
typed API instead of re-deriving record shapes.

Deliberately absent: no second YAML/JSON parser, no second regex matcher, no
second subprocess runner.  ``parse_settings`` and ``parse_dialect_config`` call
``atlas.runtime.hooks.parse_claude_hooks`` directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from atlas.runtime.hooks import (
    CLAUDE_HOOK_EVENTS,
    _split_command,
    parse_claude_hooks,
)

__all__ = [
    "CLAUDE_EVENTS",
    "CODEX_EVENTS",
    "CommandHook",
    "DiscoveredHook",
    "HookDialect",
    "HookOutcome",
    "MatcherGroup",
    "outcome_from_result",
    "parse_dialect_config",
    "parse_settings",
    "split_command",
]

HookDialect = Literal["claude-code", "codex"]

#: Events Claude Code's settings file may declare.  Re-exported from the
#: single-source runtime so the two lists cannot drift.
CLAUDE_EVENTS: tuple[str, ...] = tuple(sorted(CLAUDE_HOOK_EVENTS))

#: The five Codex hook points the runtime translates; Codex has no other ones.
CODEX_EVENTS: tuple[str, ...] = (
    "PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop",
)

#: Events whose matcher field carries no subject (matchers are discarded).
NO_MATCHER_EVENTS = frozenset({"UserPromptSubmit", "Stop", "SessionStart", "SessionEnd"})


@dataclass(frozen=True)
class CommandHook:
    """One ``{type: command, command, timeout?}`` entry of a matcher group."""

    command: str
    timeout_seconds: float | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> CommandHook:
        timeout = record.get("timeout", record.get("timeoutSec"))
        return cls(
            command=str(record.get("command") or ""),
            timeout_seconds=float(timeout) if isinstance(timeout, (int, float)) else None,
            extra={key: value for key, value in record.items()
                   if key not in {"command", "timeout", "timeoutSec", "type"}},
        )

    def to_record(self) -> dict[str, Any]:
        return {"type": "command", "command": self.command, **dict(self.extra)}


@dataclass(frozen=True)
class MatcherGroup:
    """One ``matcher`` + command-hook list, as the runtime normalizes it."""

    hooks: tuple[CommandHook, ...]
    matcher: str | None = None

    def matches_all(self) -> bool:
        return self.matcher in (None, "", "*")

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> MatcherGroup:
        hooks = record.get("hooks")
        return cls(
            hooks=tuple(
                CommandHook.from_record(item)
                for item in (hooks if isinstance(hooks, list) else [])
                if isinstance(item, Mapping)
            ),
            matcher=record.get("matcher") if isinstance(record.get("matcher"), str) else None,
        )


@dataclass(frozen=True)
class DiscoveredHook:
    """One normalized hook group plus the exact record it came from."""

    hook_id: str
    event: str
    source: str
    dialect: HookDialect
    group: MatcherGroup
    record: Mapping[str, Any]
    enabled: bool = True

    @property
    def commands(self) -> tuple[CommandHook, ...]:
        return self.group.hooks

    def trust_record(self) -> dict[str, Any]:
        """The record shape ``HookStore.trust_status`` fingerprints."""
        return {**dict(self.record), "source": self.record.get("source") or self.source}


def dialect_of_source(source: str) -> HookDialect:
    """Codex declarations carry ``codex:`` source prefixes; everything else is CC."""
    return "codex" if str(source).startswith("codex:") else "claude-code"


def split_command(command: str) -> list[str]:
    """Reuse the runtime's Windows-safe command splitter (no fork here)."""
    return _split_command(command)


def discovered_from_record(record: Mapping[str, Any]) -> DiscoveredHook:
    """Adapt one ``parse_claude_hooks`` record into the neutral model."""
    source = str(record.get("source") or "")
    return DiscoveredHook(
        hook_id=str(record.get("id") or ""),
        event=str(record.get("event") or ""),
        source=source,
        dialect=dialect_of_source(source),
        group=MatcherGroup.from_record(record),
        record=dict(record),
        enabled=bool(record.get("enabled", True)),
    )


def parse_settings(
    config: Any, *, source: str = "",
) -> list[DiscoveredHook]:
    """Parse a settings/bare event map through the single runtime parser."""
    if not isinstance(config, Mapping):
        return []
    return [
        discovered_from_record(record)
        for record in parse_claude_hooks(config, source=source)
    ]


def parse_dialect_config(
    config: Any, *, source: str = "", dialect: HookDialect = "claude-code",
) -> list[DiscoveredHook]:
    """Parse one config for a dialect; Codex records get the ``codex-`` id rule."""
    hooks = parse_settings(config, source=source)
    if dialect != "codex":
        return hooks
    result: list[DiscoveredHook] = []
    for hook in hooks:
        if hook.hook_id.startswith("codex-"):
            hook_id = hook.hook_id
        else:
            hook_id = f"codex-{hook.hook_id.removeprefix('claude-')}"
        result.append(DiscoveredHook(
            hook_id=hook_id, event=hook.event, source=hook.source,
            dialect="codex", group=hook.group, record=hook.record, enabled=hook.enabled,
        ))
    return result


@dataclass(frozen=True)
class HookOutcome:
    """Dialect-neutral outcome, projected from the runtime's execution result.

    Every field is optional because a hook may exercise any subset; consumers
    apply only the fields their hook point defines.
    """

    blocked: bool = False
    reason: str = ""
    permission_decision: str | None = None
    allowed: bool = False
    ask_user: bool = False
    additional_context: str = ""
    feedback: str = ""
    updated_input: dict[str, Any] | None = None
    continue_run: bool | None = None
    stop_reason: str = ""
    system_message: str = ""
    review_required: bool = False
    logs: tuple[dict[str, Any], ...] = ()

    @property
    def decision(self) -> str:
        """Fold the two channels the reference protocols keep distinct."""
        if self.permission_decision in {"allow", "deny", "ask"}:
            return self.permission_decision
        if self.blocked:
            return "block"
        if self.continue_run is False:
            return "stop"
        return "pass"


def outcome_from_result(result: Mapping[str, Any]) -> HookOutcome:
    """Project ``execute_claude_hooks`` / ``HookStore.execute`` output."""
    logs = result.get("logs")
    updated = result.get("updated_input")
    return HookOutcome(
        blocked=bool(result.get("blocked", False)),
        reason=str(result.get("reason") or ""),
        permission_decision=(
            result.get("permission_decision")
            if isinstance(result.get("permission_decision"), str) else None
        ),
        allowed=bool(result.get("allowed", False)),
        ask_user=bool(result.get("ask_user", False)),
        additional_context=str(result.get("additional_context") or ""),
        feedback=str(result.get("feedback") or ""),
        updated_input=dict(updated) if isinstance(updated, Mapping) else None,
        continue_run=(
            result.get("continue") if isinstance(result.get("continue"), bool) else None
        ),
        stop_reason=str(result.get("stop_reason") or ""),
        system_message=str(result.get("system_message") or ""),
        review_required=bool(result.get("review_required", False)),
        logs=tuple(
            dict(item) for item in (logs if isinstance(logs, list) else [])
            if isinstance(item, Mapping)
        ),
    )
