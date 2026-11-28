"""Atlas's cross-surface command ledger.

Every built-in command a user can invoke on an Atlas surface is declared here once, and
the human-facing views (CLI help, shell completion, Telegram/Slack command menus) are
derived from the table instead of being maintained by hand in each surface.

Surfaces:

* ``cli`` - top-level ``atlas`` subcommands (``atlas.cli`` click group).
* ``acp`` - server methods of the app-server / Agent Client Protocol endpoint
  (``atlas.tools.app_server``).
* ``channel`` - control commands a messaging channel interprets itself before the text
  reaches the agent (``atlas.channels.burst_control``).

``scripts/check_command_parity.py --check`` parses those real sources and fails on any
drift between them and this table: a surface claiming a command the source does not
implement, or a source implementing a built-in command the table does not declare.
Plugin and user-authored commands are dynamic and intentionally not part of this table.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import threading

SURFACE_CLI = "cli"
SURFACE_ACP = "acp"
SURFACE_CHANNEL = "channel"
SURFACES: frozenset[str] = frozenset({SURFACE_CLI, SURFACE_ACP, SURFACE_CHANNEL})


@dataclass(frozen=True)
class CommandSpec:
    """One built-in command: its canonical name, aliases, and the surfaces offering it."""

    name: str
    aliases: tuple[str, ...] = ()
    summary: str = ""
    usage: str = ""
    category: str = "cli"
    surfaces: frozenset[str] = frozenset({SURFACE_CLI})

    def names(self) -> tuple[str, ...]:
        return (self.name, *self.aliases)


def _cli(name: str, summary: str, *, aliases: tuple[str, ...] = ()) -> CommandSpec:
    return CommandSpec(
        name,
        aliases=aliases,
        summary=summary,
        usage=f"atlas {name}",
        category="CLI",
        surfaces=frozenset({SURFACE_CLI}),
    )


def _acp(name: str, summary: str, usage: str = "") -> CommandSpec:
    return CommandSpec(
        name,
        summary=summary,
        usage=usage or name,
        category="ACP / app-server",
        surfaces=frozenset({SURFACE_ACP}),
    )


def _channel(name: str, summary: str) -> CommandSpec:
    return CommandSpec(
        name,
        summary=summary,
        usage=f"/{name}",
        category="Channel",
        surfaces=frozenset({SURFACE_CHANNEL}),
    )


# Derived from atlas.cli's top-level click group (alphabetical inside the category). The
# `gui` alias is the alternate registration of the desktop command in that file.
COMMAND_REGISTRY: tuple[CommandSpec, ...] = (
    _cli("acp", "Run Atlas as an Agent Client Protocol (ACP) stdio agent."),
    _cli("alias", "Create, inspect, and remove per-user shell shortcuts for Atlas chat."),
    _cli("app-server", "Start the newline-delimited JSON-RPC SDK server on stdin/stdout."),
    _cli("bug", "Create a private local bug bundle that the user can inspect and share."),
    _cli("bundle", "Create and switch named skill and memory scenario bundles."),
    _cli("channel", "Send messages through configured channel accounts."),
    _cli("chat", "Start an interactive chat session in the terminal."),
    _cli("completion", "Print a shell completion script for bash, zsh, or fish."),
    _cli("config-migrate", "Show or run the versioned local config migration."),
    _cli("daemon", "Manage Atlas's independent, persistent automation server."),
    _cli("dashboard", "Start, inspect, or stop the loopback-only browser console."),
    _cli("daybreak", "Persistently toggle long-task behavior for CLI chat and run commands."),
    _cli("desktop", "Start or focus the Atlas desktop application.", aliases=("gui",)),
    _cli("doctor", "Diagnose environment, ports, dependencies, sandbox and runtime state."),
    _cli("exec", "Run one non-interactive agent turn; the prompt may also come from stdin."),
    _cli("github", "Preview and install GitHub repository integrations."),
    _cli("hub", "Run the detached background Hub (scheduler + durable + local agent)."),
    _cli("ide", "Inspect editor context available to Atlas."),
    _cli("logs", "Compress and rotate logs under the data directory, then retire archives."),
    _cli("lsp", "Manage local language servers and inspect project diagnostics."),
    _cli("marketplace", "Search, inspect, install, and remove community skills."),
    _cli("mcp", "Expose Atlas capabilities to MCP clients."),
    _cli("memory-bench", "Evaluate isolated memory recall against a versioned local question set."),
    _cli("moa", "Concurrently sample multiple models, then synthesize their answers."),
    _cli("notify", "Configure content-free completion notifications for `atlas exec`."),
    _cli("office", "Convert Office documents locally without a session or a model call."),
    _cli("plugins", "Inspect and hot-reload local plugins without restarting the backend."),
    _cli("remote", "Open or close a short-lived mobile session to this Atlas machine."),
    _cli("review", "Run parallel, read-only repository review layers over the Git workspace."),
    _cli("run", "Headless one-shot run: start the Atlas runtime and serve one task."),
    _cli("security", "Audit local dependency locks and security-sensitive configuration."),
    _cli("serve", "Start the Atlas backend server."),
    _cli("terminal", "Inspect terminal capabilities and print platform setup suggestions."),
    _cli("terminal-setup", "Configure reversible shell prompt integration and Shift+Enter."),
    _cli("uninstall", "Start the installed desktop app's uninstaller without deleting user data."),
    _cli("verify", "Check that the Atlas Python installation and version metadata agree."),
    _cli("version", "Show Atlas version."),
    _cli("web", "Serve the Atlas web client and API from one origin."),
    _acp("initialize", "Negotiate protocol version and client capabilities.", "initialize"),
    _acp("tools/list", "List the tools available to the connected client."),
    _acp("session/start", "Create an Atlas app-server session.",
         "session/start {workspace, model?}"),
    _acp(
        "session/new",
        "Create a session over the ACP wire contract.",
        "session/new {cwd, mcpServers?}",
    ),
    _acp("session/list", "List sessions known to this app-server."),
    _acp("session/resume", "Resume an existing session by id."),
    _acp("session/enqueue", "Queue a user message on a running session."),
    _acp("session/retry_recovery", "Retry the last recoverable model attempt."),
    _acp("session/events", "Page through a session's event stream."),
    _acp("session/pending_requests", "List approvals or inputs waiting on the client."),
    _acp("session/task_status", "Report the status of a background task."),
    _acp("session/task_cancel", "Cancel a background task."),
    _acp("session/set_config_option", "Change a session configuration option."),
    _acp("session/query", "Ask a side question about the session."),
    _acp("session/prompt", "Run one agent turn for a session."),
    _acp("session/fork", "Fork a session at a stable message boundary."),
    _acp("session/set_mode", "Set a session's act/plan mode."),
    _acp("session/cancel", "Cancel the in-flight turn for a session."),
    _acp("session/close", "Close a session and release its resources."),
    _acp("session/wait", "Wait for the session's current turn to settle."),
    _acp("session/working-directory/get", "Report a session's working directory."),
    _acp("session/working-directory/set", "Change a session's working directory."),
    _acp("shutdown", "Stop the app-server process."),
    _channel("stop", "Stop the sender's own run in this chat."),
)


# File-backed slash commands are added at runtime and are intentionally kept out of
# the immutable built-in table. Consumers can use this revision to invalidate views.
_dynamic_revision_lock = threading.Lock()
_dynamic_revision = 0


def refresh_dynamic_commands() -> int:
    """Advance the revision after a user or project command changes on disk."""
    global _dynamic_revision
    with _dynamic_revision_lock:
        _dynamic_revision += 1
        return _dynamic_revision


def dynamic_commands_revision() -> int:
    with _dynamic_revision_lock:
        return _dynamic_revision


class RegistryError(ValueError):
    """The registry itself is malformed (duplicate name or unknown surface)."""


def validate_registry(registry: Sequence[CommandSpec] = COMMAND_REGISTRY) -> list[str]:
    """Return every structural problem; an empty list means the table is coherent."""
    problems: list[str] = []
    owners: dict[str, str] = {}
    for spec in registry:
        if not isinstance(spec.name, str) or not spec.name.strip():
            problems.append("command with an empty name")
            continue
        if not spec.surfaces:
            problems.append(f"{spec.name}: declares no surface")
        unknown = set(spec.surfaces) - SURFACES
        if unknown:
            problems.append(f"{spec.name}: unknown surface(s) {sorted(unknown)}")
        if spec.category == "CLI" and not spec.usage.startswith("atlas "):
            problems.append(f"{spec.name}: CLI usage must start with 'atlas '")
        for name in spec.names():
            key = name.strip().lower()
            if key in owners and owners[key] != spec.name:
                problems.append(
                    f"duplicate command name {name!r}: {owners[key]!r} and {spec.name!r}"
                )
            else:
                owners[key] = spec.name
    return problems


def assert_valid_registry(registry: Sequence[CommandSpec] = COMMAND_REGISTRY) -> None:
    problems = validate_registry(registry)
    if problems:
        raise RegistryError("; ".join(problems))


assert_valid_registry()


def by_name(name: str, registry: Sequence[CommandSpec] = COMMAND_REGISTRY) -> CommandSpec | None:
    """Resolve a canonical name or alias; a leading slash and ``@bot`` suffix are ignored."""
    key = str(name or "").strip().lower().lstrip("/").split("@", 1)[0]
    if not key:
        return None
    for spec in registry:
        if key in (candidate.lower() for candidate in spec.names()):
            return spec
    return None


def surface_names(
    surface: str, registry: Sequence[CommandSpec] = COMMAND_REGISTRY
) -> list[str]:
    """Every canonical name and alias declared for one surface (source of truth for checks)."""
    names: list[str] = []
    for spec in registry:
        if surface not in spec.surfaces:
            continue
        for name in spec.names():
            if name not in names:
                names.append(name)
    return names


def help_rows(registry: Sequence[CommandSpec] = COMMAND_REGISTRY) -> list[str]:
    """Grouped help lines (category heading, then one row per command and its aliases)."""
    rows: list[str] = []
    current = ""
    for spec in registry:
        if spec.category != current:
            if rows:
                rows.append("")
            rows.append(f"[{spec.category}]")
            current = spec.category
        alias = f" ({', '.join(spec.aliases)})" if spec.aliases else ""
        usage = spec.usage.strip() or spec.name
        rows.append(f"  {usage}{alias} — {spec.summary}")
    return rows


def completion_rows(registry: Sequence[CommandSpec] = COMMAND_REGISTRY) -> list[str]:
    """Completion tokens for the CLI surface (canonical names plus aliases)."""
    return [name for name in surface_names(SURFACE_CLI, registry)]


def _messaging_commands(surface: str, registry: Sequence[CommandSpec]) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for spec in registry:
        if surface in spec.surfaces and not any("/" in name for name in spec.names()):
            rows.append((spec.name, spec.summary))
    return rows


def telegram_commands(
    registry: Sequence[CommandSpec] = COMMAND_REGISTRY,
) -> list[tuple[str, str]]:
    """``(command, description)`` pairs for Telegram's ``setMyCommands``."""
    return _messaging_commands(SURFACE_CHANNEL, registry)


def slack_commands(
    registry: Sequence[CommandSpec] = COMMAND_REGISTRY,
) -> list[tuple[str, str]]:
    """``(command, description)`` pairs for the Slack slash-command manifest."""
    return _messaging_commands(SURFACE_CHANNEL, registry)


def iter_by_surface(
    surface: str, registry: Sequence[CommandSpec] = COMMAND_REGISTRY
) -> Iterable[CommandSpec]:
    return (spec for spec in registry if surface in spec.surfaces)


__all__ = [
    "COMMAND_REGISTRY",
    "CommandSpec",
    "RegistryError",
    "SURFACES",
    "SURFACE_ACP",
    "SURFACE_CHANNEL",
    "SURFACE_CLI",
    "assert_valid_registry",
    "by_name",
    "completion_rows",
    "dynamic_commands_revision",
    "help_rows",
    "iter_by_surface",
    "refresh_dynamic_commands",
    "slack_commands",
    "surface_names",
    "telegram_commands",
    "validate_registry",
]
