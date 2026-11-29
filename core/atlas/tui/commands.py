"""Slash-command catalog shared by completion and dispatch.

The catalog is data only: it lists the commands the native TUI advertises and
the aliases that resolve to them.  Handlers live in :mod:`atlas.tui.slash`.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["SLASH_COMMANDS", "SlashCommandSpec", "find_command", "command_names"]


@dataclass(frozen=True, slots=True)
class SlashCommandSpec:
    """One slash command: canonical name, summary, usage and aliases."""

    name: str
    summary: str
    usage: str = ""
    aliases: tuple[str, ...] = ()


SLASH_COMMANDS: tuple[SlashCommandSpec, ...] = (
    SlashCommandSpec("/help", "显示可用命令", "/help"),
    SlashCommandSpec("/exit", "退出会话", "/exit", aliases=("/quit",)),
    SlashCommandSpec("/sessions", "列出可恢复的会话", "/sessions"),
    SlashCommandSpec("/resume", "恢复到指定会话并载入预览", "/resume <序号|会话 ID>"),
    SlashCommandSpec("/model", "切换模型", "/model <模型 ID>"),
    SlashCommandSpec("/models", "列出可用模型", "/models"),
    SlashCommandSpec("/pwd", "显示当前工作目录", "/pwd"),
    SlashCommandSpec("/cd", "切换工作目录", "/cd <目录> | /cd --none"),
    SlashCommandSpec("/daybreak", "长任务模式开关", "/daybreak [on|off|status]"),
    SlashCommandSpec("/dwf", "查看、停止或恢复本会话的动态工作流运行", "/dwf [list|cancel [runId]|resume <runId>]"),
    SlashCommandSpec("/app", "在 Atlas 桌面端打开当前会话", "/app [草稿]"),
)

_LOOKUP: dict[str, SlashCommandSpec] = {}
for _spec in SLASH_COMMANDS:
    _LOOKUP[_spec.name] = _spec
    for _alias in _spec.aliases:
        _LOOKUP[_alias] = _spec
del _spec, _alias


def find_command(name: str) -> SlashCommandSpec | None:
    """Resolve a command name or alias (case-insensitive) to its spec."""
    if not name:
        return None
    return _LOOKUP.get(name.strip().lower())


def command_names() -> tuple[str, ...]:
    """Every canonical command name, in display order."""
    return tuple(spec.name for spec in SLASH_COMMANDS)
