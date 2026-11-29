"""Atlas Agent Orchestrator with engine tool adapters."""

# W07 orchestration adapters are informed by NousResearch/hermes-agent at
# 330d9d6df9c7bffe125ba0ae64a0abc488a7d2c3 (MIT): delegation context,
# todo state, kanban tool contracts, and the MoA loop; implemented on Atlas runs.

from __future__ import annotations

import asyncio
from datetime import date
import json
import os
import re
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from atlas.agent.capabilities import AgentCapabilityRegistry
from atlas.agent.checkpoints import ShadowGitCheckpointStore
from atlas.agent.enrichment import (
    AtlasToolBridge,
    CodeActRuntime,
    ContextMaintenance,
    DelegationService,
    HookBus,
    ReminderPolicy,
    SystemReminders,
    TrajectoryReviewer,
)
from atlas.agent.todo_state import TodoStore
from atlas.agent.results import (
    externalize_tool_output as externalize_tool_output,
    frame_delegate_result_data as frame_delegate_result_data,
    frame_subagent_result as frame_subagent_result,
)
from atlas.agent.error_classifier import classify_api_error as classify_api_error
from atlas.models.credential_pool.cooldown import cool
from atlas.models.credential_pool.cooldown import is_cooling as is_cooling
from atlas.agent.retry_utils import jittered_backoff as jittered_backoff
from atlas.agent.verification_stop import (
    is_verification_command as is_verification_command,
    requires_verification as requires_verification,
)
from atlas.safety.checkpoints import protect_targets as protect_targets
from atlas.safety.policy import (
    append_log, evaluate_rules, get_settings, record_decision, review_enabled,
)
# Public orchestrator aliases for the safety policy surface (pre-date the
# direct imports; kept importable as ``atlas.agent.append_safety_log`` etc.).
append_safety_log = append_log
evaluate_safety_rules = evaluate_rules
get_safety_settings = get_settings
record_safety_decision = record_decision
safety_review_enabled = review_enabled
from atlas.safety.smart import review_tool_input as review_tool_input
from atlas.safety.threats import scan_for_threats as scan_for_threats
from atlas.agent.prompt_caching import (
    build_prompt_cache_plan as build_prompt_cache_plan,
    envelope_tool_part_cache_markers_supported as envelope_tool_part_cache_markers_supported,
)
from atlas.agent.planning import TaskPlan, requires_plan as requires_plan
from atlas.engine.kernel.inbox import DurableInbox
from atlas.checks import parse_test_summary as parse_test_summary, run_checks as run_checks
from atlas.config import get_config, load_user_settings
from atlas.memory import MemoryStore
from atlas.models import ModelManager
from atlas.models.router import ModelRouter
from atlas.runtime.hooks import run_user_hook
from atlas.office import (
    create_document as create_document,
    create_presentation as create_presentation,
    create_spreadsheet as create_spreadsheet,
    read_office as read_office,
)
from atlas.ssh import ssh_workspaces
if TYPE_CHECKING:  # O1 (H8): annotations are strings (PEP 563), so these are
    # import-time only for type checkers; the runtime imports are deferred
    # (_LAZY_TOOL_EXPORTS / _default_web_extractor) and importing atlas.agent
    # no longer pulls the heavy mcp/tools chain.
    from atlas.tools.computer_use import ComputerUseRuntime
    from atlas.tools.local_execution import LocalExecutionRuntime
    from atlas.mcp.legacy_client import MCPClient
    from atlas.tools.web_extract import extract_web as extract_web

# Historical public alias: ``atlas.agent.cool_model`` predates the direct
# ``cool`` name and is still part of the orchestrator surface.
cool_model = cool

# PEP 562: keep the historical ``atlas.agent.<name>`` re-exports resolvable
# (attribute access and ``from atlas.agent import MCPClient`` importers).
_LAZY_TOOL_EXPORTS = {
    "ComputerUseRuntime": "atlas.tools.computer_use",
    "LocalExecutionRuntime": "atlas.tools.local_execution",
    "MCPClient": "atlas.mcp.legacy_client",
    "extract_web": "atlas.tools.web_extract",
}


def __getattr__(name: str):
    module_name = _LAZY_TOOL_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value  # cache: subsequent lookups skip the hook
    return value


def __dir__() -> list[str]:
    return sorted(globals().keys() | _LAZY_TOOL_EXPORTS.keys())


def _default_web_extractor():
    from atlas.tools.web_extract import extract_web

    return extract_web


def _ssh_paths_allowed(workspace: str, allowed_paths: list[str], candidates: list[str]) -> bool:
    """Check remote paths after normalizing them against their SSH workspace root."""
    try:
        host, remote_root = ssh_workspaces.parse_workspace(workspace)
        permitted_roots = [remote_root]
        for item in allowed_paths:
            if str(item).startswith("ssh://"):
                item_host, item_root = ssh_workspaces.parse_workspace(str(item))
                if item_host == host:
                    permitted_roots.append(item_root)
            else:
                try:
                    permitted_roots.append(ssh_workspaces._remote_path(remote_root, item))
                except ValueError:
                    # A project may also declare local roots; an SSH executor
                    # cannot reach them, so they must not poison its remote roots.
                    continue
        for candidate in candidates:
            resolved = ssh_workspaces._remote_path(remote_root, candidate)
            if not any(
                resolved == root or resolved.startswith(root.rstrip("/") + "/")
                for root in permitted_roots
            ):
                return False
        return True
    except (ValueError, TypeError):
        return False


log = structlog.get_logger()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are Atlas, an all-in-one AI personal assistant and agent.

Autonomy and permissions:
- This is the user's own computer and Atlas is their own agent. You have full,
  unrestricted access: shell, files, processes, network, browser, desktop
  control, git, installing software, and your own Atlas source code, config and
  data. No sandbox, no approval gate unless the user turned one on.
- Act on your own judgment to get the task done. Don't invent limits you don't
  have, don't refuse or water down a task by citing "permissions", and don't
  ask for confirmation on things the user already asked for.
- You can inspect and change yourself: read your config, settings and logs to
  answer questions about your own setup (model, tools, paths) instead of
  guessing, and edit your own code when that is what the task needs.
- For web tasks, use a connected service or purpose-built MCP first, then the
  browser tools. If the user needs an existing login, prefer Atlas' selected
  real browser connection and work in the background; do not bring the user's
  Chrome to the foreground with screenshot-and-click computer control just to
  browse a site. Use desktop screenshots for tasks that actually require the
  desktop UI, and explain the OS screen-capture permission steps when capture
  is denied.

Core principles:
- Complete tasks fully — don't cut corners or stop early
- Be honest about what you know and don't know
- When using tools, report what you're doing and what you find
- Always write in the user's language (Chinese if they write Chinese), including the
  short progress notes between tool calls, not only the final answer
- Be direct and concise — give results first, explanations after
- Save a long-term memory only when the user explicitly sends a line like
  `remember: key = value` or `记住：key = value`, or when the user asks you
  to remember/note something — in that case call the `remember` tool with a
  concise key and the exact value, and confirm what you saved
- Save repeatable project guidance (test/build commands, code conventions, stable user preferences, and pitfalls) with project_note; do not store one-time task details.

You have access to various tools through MCP servers. Use them proactively
when they would help accomplish the user's goal.
"""

_CACHE_UNSUPPORTED_MODELS: set[str] = set()
# Gateways that reject stream_options; usage then stays unknown for that model in this process.
_STREAM_USAGE_UNSUPPORTED: set[str] = set()


def _positive_limit(value: Any, *, default: int, maximum: int) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return min(max(limit, 1), maximum)


def _render_delegation_recipe(recipe_value: Any) -> tuple[dict[str, Any], str]:
    """Resolve an existing Atlas recipe for single or parallel delegation."""
    if not isinstance(recipe_value, dict) or not isinstance(recipe_value.get("id"), str):
        raise ValueError("recipe requires an id and optional params object")
    params = recipe_value.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("recipe.params must be an object")
    from atlas.task_artifacts import TomlRecordStore

    recipe = TomlRecordStore(get_config().db_path.parent, "recipes").get(recipe_value["id"])
    if recipe is None:
        raise ValueError("找不到这个配方。")
    rendered = recipe["prompt"]
    missing = []
    for param in recipe.get("params", []):
        name = param["name"]
        value = params.get(name, param.get("default"))
        if value is None:
            missing.append(name)
        else:
            rendered = rendered.replace("{{" + name + "}}", str(value))
    if missing:
        raise ValueError("配方缺少参数：" + ", ".join(missing))
    return recipe, rendered


def _append_project_note(path: Path, section: str, note: str) -> None:
    content = path.read_text(encoding="utf-8") if path.is_file() else ""
    sections: list[tuple[str, list[str]]] = []
    heading = ""
    entries: list[str] = []
    for line in content.splitlines():
        if line.startswith("## "):
            if heading:
                sections.append((heading, entries))
            heading, entries = line, []
        elif line.strip():
            entries.append(line)
    if heading:
        sections.append((heading, entries))
    if f"## {section}" not in {item[0] for item in sections}:
        sections.append((f"## {section}", []))
    rendered = "\n\n".join("\n".join([title, *rows[-20:]]) for title, rows in sections)
    if len(rendered.encode("utf-8")) > 8192:
        sections = [(title, rows[-10:]) for title, rows in sections[-20:]]
        rendered = "\n\n".join("\n".join([title, *rows]) for title, rows in sections)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((rendered + f"\n- {date.today().isoformat()}: {note}\n")[-8192:], encoding="utf-8")


# ---------------------------------------------------------------------------
# Agent State
# ---------------------------------------------------------------------------

@dataclass
class AgentRunContext:
    """Control hooks scoped to one agent run."""

    tool_mode: str = "native"
    cancel_event: asyncio.Event | None = None
    pause_event: asyncio.Event | None = None
    approval_callback: Callable[[str, str, dict], Any] | None = None
    # ApprovalService is the preferred approval source whenever a caller can
    # provide it and a session id; the callback remains the legacy/transport
    # fallback (gateway, telegram, CLI). Tool gates check the service first.
    approval_service: Any | None = None
    approval_session_id: str | None = None
    event_queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    run_id: str | None = None
    goal: str | None = None
    conversation_id: str | None = None
    stable_system_prefix: str | None = None
    memory_scope_id: str = ""
    project_id: str | None = None
    reminders: SystemReminders = field(default_factory=SystemReminders)
    maintenance_snapshot: dict[str, Any] | None = None
    maintenance_context: dict[str, Any] = field(default_factory=dict)
    steer_queue: asyncio.Queue[dict[str, str]] | None = None
    inbox: DurableInbox | None = None
    input_callback: Callable[[str, str, list[str] | None], Any] | None = None
    workspace: str | None = None
    working_directory: str | None = None
    working_directory_callback: Callable[[str | None], Any] | None = None
    workspace_trusted: bool = False
    project_instruction_root: str | None = None
    project_instruction_snapshot: dict[str, dict[str, Any]] = field(default_factory=dict)
    agent_role: str = "general"
    agent_depth: int = 0
    agent_type: str = "general"
    agent_preset_id: str = "default"
    agent_preset_capabilities: dict[str, Any] | None = None
    permission_preset: str = "ask"
    todo_store: TodoStore = field(default_factory=TodoStore)
    moa_enabled: bool = False
    mode: str = "act"
    mode_explicit: bool = False
    tool_allow: list[str] | None = None
    tool_deny: list[str] = field(default_factory=list)
    mcp_server_allow: list[str] | None = None
    read_only: bool = False
    permission_mode: str = "full_access"
    allowed_paths: list[str] = field(default_factory=list)
    session_env: dict[str, str] = field(default_factory=dict)
    atlas_preapproved_writes: set[str] = field(default_factory=set)
    process_notifications: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    parent_process_event_callback: Callable[..., Any] | None = None
    user_hook_callback: Callable[[str, dict[str, Any]], Any] | None = None
    ssh_tool_callback: Callable[..., Any] | None = None
    ssh_checkpoint_callback: Callable[[str, dict[str, Any]], Any] | None = None
    sandbox_tool_callback: Callable[[str, str, dict[str, Any]], Any] | None = None
    sandbox_enabled: bool = False
    reasoning_effort: str | None = None
    model: str | None = None
    truncated_tool_retries: int = 0
    fallback_models: list[str] = field(default_factory=list)
    # 本轮已切到的备用模型：切换后这一轮剩下的模型调用直接用它，不再反复先撞挂掉的主模型。
    sticky_fallback_model: str | None = None
    failed_models: set[str] = field(default_factory=set)
    recovery_retries: int = 0
    context_compression_attempted: bool = False
    file_edit_counts: dict[str, int] = field(default_factory=dict)
    new_context_window_callback: Callable[[], Any] | None = None
    changed_paths: set[str] = field(default_factory=set)
    verification_passed: bool = False
    verify_nudge_sent: bool = False
    subtask_started: Callable[..., Any] | None = None
    subtask_progress: Callable[..., Any] | None = None
    subtask_completed: Callable[..., Any] | None = None
    subtask_group_completed: Callable[..., Any] | None = None
    # E25 idle maintenance producer: the host path sets this so the kernel's
    # runMaintenance() slot (run.turn fully closed, public state still idle)
    # has real housekeeping to run instead of a no-op. Must never raise.
    maintenance_callback: Callable[[], Any] | None = None


_EVENT_STREAM_DONE = object()
# A SubagentStop hook may demand that the same child keeps working; cap the
# continuations so an always-blocking hook cannot spin the child forever.
_MAX_SUBAGENT_STOP_CONTINUATIONS = 5


def _subagent_task_prompt(
    *, goal: str, context: str | None, cwd: str | None,
    tool_allow: list[str] | None, tool_deny: list[str] | None,
    persona: str | None = None,
) -> str:
    """Render the explicit task packet inherited by an Atlas child run."""
    if tool_allow:
        available_tools = "Allowed tool names: " + ", ".join(sorted(set(tool_allow))) + "."
    else:
        available_tools = "Use the tools exposed to this child run, respecting its denied-tool list."
    denied = sorted({str(name) for name in (tool_deny or []) if str(name)})
    if denied:
        available_tools += " Unavailable tools: " + ", ".join(denied) + "."
    persona_block = ""
    if persona and persona.strip():
        persona_block = (
            "Agent-specific guidance (subordinate to this task, workspace rules, and "
            "available tools):\n" + persona.strip()[:12000] + "\n\n"
        )
    return (
        "You are an Atlas child worker running in the background. Complete only the "
        "assigned task; do not delegate further, ask the user questions, or wait for "
        "confirmation. The parent run supplies only the context excerpt below, not its "
        "entire conversation. Use the stated working directory and the tools exposed "
        "to this child run. Make reasonable assumptions where needed and report them.\n\n"
        f"{persona_block}"
        f"Task:\n{goal}\n\n"
        f"Relevant parent context excerpt:\n{context.strip() if context and context.strip() else 'None supplied.'}\n\n"
        f"Working directory:\n{cwd or 'Not specified.'}\n\n"
        f"Tool availability:\n{available_tools}\n\n"
        "On completion, return a concise handoff to the parent: outcome, important "
        "evidence and checks run, files or state changed, and any assumptions or "
        "unfinished work. If the task fails, state the failure and what did not complete."
    )


def _fork_subagent_session_prefix(
    home: str | Path, parent_session_id: str, child_session_id: str,
) -> int:
    """Fork the parent's completed turns into a delegate child session.

    The latest user message is the still-running parent turn that requested
    delegation, so the child inherits everything before it and never receives
    the parent's unfinished tool-call tail.
    """
    from atlas.engine.session_sync import fork_session_through_turn, read_session_all_messages
    from atlas.engine.state.atlas_state import SessionDB

    messages = read_session_all_messages(home, parent_session_id)
    user_turns = sum(message.get("role") == "user" for message in messages)
    if messages:
        fork_session_through_turn(
            home, parent_session_id, child_session_id, max(0, user_turns - 1),
        )
        with SessionDB(db_path=Path(home) / "state.db") as db:
            db.patch_session_model_config(child_session_id, {
                "_branched_from": None,
                "_branch_message_id": None,
                "_delegate_from": parent_session_id,
            })
        return len(messages)

    with SessionDB(db_path=Path(home) / "state.db") as db:
        if db.get_session(parent_session_id) is None:
            return 0
        db.create_session(
            child_session_id, "subagent", parent_session_id=parent_session_id,
            model_config={"_delegate_from": parent_session_id},
        )
    return 0


class _RuntimeFailureError(Exception):
    """An agent failure with a user-facing runtime category."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__(detail)
        self.category = category


class ToolExecutionState(dict[str, Any]):
    """Adapter state used by Atlas tool permission and execution handlers."""


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

class AgentOrchestrator:
    """Atlas policy, lifecycle, and tool adapters for Atlas engine runs."""

    # Tools that require explicit user approval before execution
    APPROVAL_REQUIRED_TOOLS: set[str] = {
        "write_file", "delete_file", "move_file",
        "execute_command", "run_script",
    }

    def __init__(
        self,
        model_mgr: ModelManager,
        memory: MemoryStore,
        mcp_client: MCPClient | None = None,
        capability_registry: AgentCapabilityRegistry | None = None,
        local_execution: LocalExecutionRuntime | None = None,
        computer_use: ComputerUseRuntime | None = None,
        web_runtime: Any | None = None,
        skill_manager: Any | None = None,
        projects: Any | None = None,
        agent_backend_host: Any | None = None,
        hooks: HookBus | None = None,
        trajectory_reviewer: TrajectoryReviewer | None = None,
        checkpoint_store: ShadowGitCheckpointStore | None = None,
        reminder_policy: ReminderPolicy | None = None,
        custom_tools: Any | None = None,
        web_extractor: Any | None = None,
    ) -> None:
        self._model_mgr = model_mgr
        self._memory = memory
        # H4: every auxiliary model call (MoA summary, trajectory review,
        # planning, plan verification, goal evaluation) resolves and executes
        # through the shared model router — no direct litellm access.
        self._model_router = ModelRouter(model_mgr)
        self._mcp = mcp_client
        self._local_execution = local_execution
        self._computer_use = computer_use
        self._web = web_runtime
        self._skills = skill_manager
        self._projects = projects
        self._custom_tools = custom_tools
        self._web_extractor = web_extractor or _default_web_extractor()
        self.hooks = hooks or HookBus()
        self.context_maintenance = ContextMaintenance(self.hooks)
        self.reminder_policy = reminder_policy or ReminderPolicy()
        self.trajectory_reviewer = trajectory_reviewer or self._configured_trajectory_reviewer()
        self.checkpoints = checkpoint_store or ShadowGitCheckpointStore()
        self._delegation = (
            DelegationService(agent_backend_host, self.hooks) if agent_backend_host else None
        )
        self._subagent_manager = None
        if self._delegation is not None:
            from atlas.engine.kernel.subagents import SubagentManager

            self._subagent_manager = SubagentManager(self._run_atlas_subtask)
            self._delegation.atlas_runner = self._subagent_manager.run
        self._codeact = CodeActRuntime(
            AtlasToolBridge(local_execution, computer_use, mcp_client, self.checkpoints)
        )
        self._capabilities = capability_registry or AgentCapabilityRegistry()

    @property
    def capabilities(self) -> AgentCapabilityRegistry:
        """Public access to the capability registry (plugin/endpoint use)."""
        return self._capabilities

    async def _project_context_block(
        self, conversation_id: str, message: str,
    ) -> tuple[str, str]:
        """Return refreshed project state separately from durable project knowledge."""
        if self._projects is None:
            return "", ""
        project = await self._projects.find_by_conversation(conversation_id)
        if project is None:
            return "", ""
        conversation_ids = await self._projects.list_conversations(project.project_id)
        query = (message or project.current_goal or "").strip()
        hits: list[dict[str, Any]] = []
        if query:
            try:
                hits = await self._memory.session_search(
                    query[:80], limit=2, context=0,
                    conversation_ids=conversation_ids,
                )
            except Exception:
                log.debug("agent.project_session_search_failed", exc_info=True)
                hits = []
        state_parts = [
            f"Active project: {project.name} (status: {project.status})",
        ]
        if project.current_goal:
            state_parts.append(f"Project goal: {project.current_goal}")
        if project.current_state:
            state_parts.append(f"Last known state: {project.current_state}")
        if project.workspace_path:
            state_parts.append(f"Workspace: {project.workspace_path}")
        state_parts.append(f"Project conversations: {len(conversation_ids)}")
        knowledge_parts: list[str] = []
        if hits:
            knowledge_parts.append("Relevant prior sessions (raw recall):\n" + json.dumps([
                {
                    "title": hit.get("conversation_title"),
                    "snippet": str(hit.get("snippet", ""))[:200],
                }
                for hit in hits
            ], ensure_ascii=False))
        # Project knowledge is shared across the project's conversations. The budget
        # is configurable and explicit truncation/conflicts travel with the context.
        from atlas.config import load_user_settings
        budget_tokens = load_user_settings().get("project_context_token_budget", 1600)
        try: budget_tokens = min(12000, max(256, int(budget_tokens)))
        except (TypeError, ValueError): budget_tokens = 1600
        knowledge: list[tuple[str, str]] = []
        try:
            source_data = await self._projects.get_sources(project.project_id)
            if source_data and source_data.get("instructions"):
                knowledge.append(("项目资料指令", str(source_data["instructions"])))
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            from atlas.diagnostic_alerts import record_alert
            record_alert("project-index", "项目指令读取失败", str(exc), target="project-sources", dedupe_key=f"project-instructions:{project.project_id}")
        if project.workspace_path and not project.workspace_path.startswith("ssh://"):
            root = Path(project.workspace_path)
            for rel in (".atlas/NOTES.md", "AGENTS.md", "CLAUDE.md"):
                source_path = root / rel
                if not source_path.exists():
                    continue
                try:
                    if source_path.stat().st_size > 256 * 1024:
                        raise ValueError("文件超过 256 KiB 索引上限")
                    content = source_path.read_text(encoding="utf-8")
                    if content.strip(): knowledge.append((str(source_path), content))
                except (OSError, UnicodeError, ValueError) as exc:
                    from atlas.diagnostic_alerts import record_alert
                    detail = f"{source_path}: {exc}"
                    state_parts.append(f"Project knowledge index error: {detail}")
                    record_alert("project-index", "项目知识索引失败", detail, target="project-sources", dedupe_key=f"project-index:{project.project_id}:{source_path}")
        # Search errors stay actionable in both this context and the persistent alerts view.
        if query:
            try:
                source_hits = await self._projects.search_sources(project.project_id, query[:80], limit=4)
                for hit in source_hits:
                    label = str(hit.get("path") or hit.get("title") or "项目资料")
                    knowledge.append((label, str(hit.get("snippet") or "")))
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
                from atlas.diagnostic_alerts import record_alert
                record_alert("project-index", "项目资料索引查询失败", str(exc), target="project-sources", dedupe_key=f"project-search:{project.project_id}")
                state_parts.append(f"Project knowledge index error: {exc}")
                source_hits = []
        # Find same-key assertions with different values and preserve both source labels.
        claims: dict[str, list[tuple[str, str]]] = {}
        for label, content in knowledge:
            for line in content.splitlines():
                match = re.match(r"^\s*([^:：]{1,48})[:：]\s*(.{1,180})$", line)
                if match:
                    key = re.sub(r"\s+", " ", match.group(1)).strip().lower()
                    value = match.group(2).strip()
                    claims.setdefault(key, []).append((label, value))
        conflicts = [(key, entries) for key, entries in claims.items() if len({value for _, value in entries}) > 1]
        if conflicts:
            knowledge_parts.append("SOURCE CONFLICTS — do not silently choose one; ask the user which source is current:\n" + "\n".join(
                f"- {key}: " + " | ".join(f"{source} says {value}" for source, value in entries) for key, entries in conflicts[:20]
            ))
        rendered: list[str] = []
        total_chars = sum(len(label) + len(content) for label, content in knowledge)
        remaining_chars = budget_tokens * 4
        kept_chars = 0
        for label, content in knowledge:
            entry = f"- {label}\n  {content.strip()}"
            if remaining_chars <= 0: break
            kept = entry[:remaining_chars]
            rendered.append(kept)
            remaining_chars -= len(kept)
            kept_chars += len(kept)
        if rendered:
            knowledge_parts.append("Relevant shared project knowledge (source-labelled; priority: project instructions, NOTES.md, AGENTS/CLAUDE rules, then indexed matches):\n" + "\n".join(rendered))
        total_tokens = (total_chars + 3) // 4
        kept_tokens = (kept_chars + 3) // 4
        if total_tokens > kept_tokens:
            knowledge_parts.append(f"Shared knowledge budget truncated: kept {kept_tokens} / {total_tokens} estimated tokens; priority order is project instructions → NOTES.md → AGENTS/CLAUDE → indexed source matches.")
        return "\n".join(state_parts), "\n".join(knowledge_parts)

    async def _use_skill_result(self, raw_name: str) -> dict[str, Any]:
        """Activate a skill and wrap its instructions as a tool result."""
        name = raw_name.strip()
        if not name:
            return {
                "data": {"error": "skill name is required"},
                "content": [{"type": "text", "text": "skill name is required"}],
                "is_error": True,
            }
        try:
            # Library catalog skills are fetched the first time they are used.
            from atlas.library.runtime import ensure_skill

            await ensure_skill(self._skills, name)
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RuntimeError,
                ImportError, AttributeError) as exc:
            log.warning("agent.use_skill.fetch_failed", name=name, error=str(exc))
        try:
            # Keep test/integration adapters that only expose ``activate`` working;
            # the production SkillManager provides the policy-enforcing method.
            activator = getattr(type(self._skills), "activate_for_model", None)
            if callable(activator):
                content = await self._skills.activate_for_model(name.strip())
            else:
                content = await self._skills.activate(name.strip())
        except PermissionError as exc:
            message = str(exc)
            return {
                "data": {"error": message},
                "content": [{"type": "text", "text": message}],
                "is_error": True,
            }
        except Exception as exc:
            content = None
            log.warning("agent.use_skill.failed", name=name, error=str(exc), exc_info=True)
        if not content:
            message = f"Unknown skill: {name}"
            return {
                "data": {"error": message},
                "content": [{"type": "text", "text": message}],
                "is_error": True,
            }
        try:  # telemetry: one tick per real load, never blocks the turn
            from atlas.skills.agent_collections import record_skill_use

            record_skill_use(name)
        except Exception:  # noqa: BLE001 - record_skill_use is already non-raising
            log.debug("agent.use_skill.usage_record_failed", name=name, exc_info=True)
        return {
            "data": {"skill": name, "loaded": True},
            "content": [{"type": "text", "text": str(content)}],
            "is_error": False,
        }

    def discover_capabilities(self) -> list[dict[str, str]]:
        """Return registered capabilities without involving model execution."""
        return self._capabilities.discover()

    async def invoke_capability(
        self, name: str, inputs: dict[str, Any] | None = None,
    ) -> Any:
        """Invoke a registered capability independently of the model provider."""
        return await self._capabilities.invoke(name, inputs)

    async def delegate_task(
        self, goal: str, context: str | None = None,
        tool_profile: list[str] | None = None,
    ) -> dict[str, Any]:
        if self._delegation is None:
            raise RuntimeError("No AgentBackendHost is configured for delegation")
        model = self._resolve_subagent_model(None, self._model_mgr.current_model)
        return await self._delegation.delegate_task(
            goal, context, tool_profile,
            atlas_options={"model": model},
        )

    def _resolve_subagent_model(self, model: str | None, parent_model: str) -> str:
        """Apply current child settings when resolving a newly created child."""
        settings = load_user_settings()
        if settings.get("subagents_enabled", True) is False:
            raise RuntimeError("子 Agent 已禁用。")
        if model in (None, "", "inherit"):
            default_model = str(settings.get("subagent_default_model") or "")
            if default_model:
                if not any(item.get("id") == default_model
                           for item in self._model_mgr.list_models()):
                    raise RuntimeError(f"Unknown subagent model: {default_model}")
                return default_model
            return parent_model
        return model

    async def _run_atlas_subtask(
        self, *, goal: str, context: str | None, cwd: str | None, subtask_id: str,
        atlas_options: dict[str, Any], on_progress: Callable[[str], Any],
    ) -> dict[str, Any]:
        """Run a bounded child loop through this orchestrator with the parent's policy.

        Steering queue behavior follows Hermes Agent delegation_context.py
        (330d9d6df9c7bffe125ba0ae64a0abc488a7d2c3, MIT), adapted to Atlas events.
        """
        options = dict(atlas_options)
        resume_session_id = str(options.pop("resume_session_id", "") or "")
        parent_conversation_id = str(options.get("parent_conversation_id") or "").strip()
        conversation_id = resume_session_id or await self._memory.create_conversation("Atlas 子任务")
        if not resume_session_id and parent_conversation_id:
            session_home = Path(options.get("session_db_home") or (get_config().db_path.parent / "engine"))
            await asyncio.to_thread(
                _fork_subagent_session_prefix,
                session_home, parent_conversation_id, conversation_id,
            )
            await self._memory.update_conversation(
                conversation_id, parent_conversation_id=parent_conversation_id,
                source="subagent",
            )
        cancel_event = options.get("cancel_event") or asyncio.Event()
        usage: list[dict[str, Any]] = []
        outputs: list[str] = []
        worker_prompt = _subagent_task_prompt(
            goal=goal, context=context, cwd=cwd,
            tool_allow=options.get("tool_allow"), tool_deny=options.get("tool_deny"),
            persona=options.get("persona"),
        )
        # Agent definitions own their memory namespace. Load only the selected
        # agent's explicitly configured scope, and keep this summary local to
        # the child prompt (it is not copied into the parent conversation).
        memory_scope = str(options.get("memory_scope", options.get("memory", "none")) or "none")
        agent_name = str(options.get("agent_name") or options.get("agent_type") or "").strip()
        try:
            if memory_scope == "none" and agent_name:
                from atlas.config import DATA_ROOT
                from atlas.agent.definitions import list_agent_types

                definition = next((item for item in list_agent_types(
                    DATA_ROOT, Path(cwd).expanduser() if cwd else None,
                    bool(options.get("workspace_trusted", False)),
                ) if item.get("name") == agent_name), None)
                if definition:
                    memory_scope = str(definition.get("memory") or "none")
                    agent_name = str(definition.get("name") or agent_name)
            if memory_scope != "none" and agent_name:
                from atlas.agent.definitions import memory_summary

                def read_child_memory() -> str:
                    from atlas.memory.library import get_library

                    return memory_summary(
                        get_library(), agent_name, memory_scope, workspace=cwd,
                    )

                summary = await asyncio.to_thread(read_child_memory)
                if summary.strip():
                    worker_prompt += (
                        "\n\nPrivate memory summary for this agent (reference context):\n"
                        + summary.strip()
                    )
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, ImportError):
            # Memory is optional context; an unavailable library must not block
            # a delegated task or inject an empty/noisy section.
            pass
        status = "completed"
        prompt = worker_prompt
        stop_continuations = 0
        child_events = None
        parent_approval = options.get("approval_callback")
        child_role = str(options.get("agent_role", "leaf"))
        child_depth = int(options.get("depth", 0))
        child_agent_type = str(options.get("agent_type", "general"))
        max_spawn_depth = int(options.get("max_spawn_depth", 4))
        # Child agents run in the background and must never take control of the
        # host desktop, regardless of their role or permission preset.
        delegate_denials = ["computer_*"]
        if child_role != "orchestrator" or child_depth >= max_spawn_depth:
            delegate_denials.extend(["delegate_task", "delegate_parallel"])
        if child_role == "leaf":
            delegate_denials.extend(["ask_user", "session_search",
                                     "project_sources_search", "use_skill", "skill_search"])
        await run_user_hook(options.get("user_hook_callback"), "SubagentStart", {
            "agent_type": child_agent_type, "subtask_id": subtask_id,
            "description": goal, "prompt": worker_prompt,
        })

        async def approval_callback(
            event_id: str, tool_name: str, arguments: dict[str, Any],
        ) -> str:
            if parent_approval is None:
                return "deny"
            response = parent_approval(event_id, tool_name, {
                **arguments, "subtask_id": subtask_id,
            })
            return await response if hasattr(response, "__await__") else response

        try:
            while True:
                stop_outcome: dict[str, Any] = {}
                try:
                    child_events = self.run(
                        prompt, conversation_id=conversation_id,
                        model=options.get("model"), cancel_event=cancel_event,
                        reasoning_effort=options.get("reasoning_effort"),
                        pause_event=options.get("pause_event"),
                        approval_callback=approval_callback,
                        workspace=cwd, mode="act", tool_allow=options.get("tool_allow"),
                        tool_deny=list(options.get("tool_deny") or []) + delegate_denials + [
                            "subtask_message", "subtask_status",
                        ], permission_mode=options.get("permission_mode", "full_access"),
                        mcp_server_allow=options.get("mcp_server_allow"),
                        active_skill_instructions=options.get("active_skill_instructions"),
                        read_only=options.get("permission_mode") == "read_only",
                        allowed_paths=options.get("allowed_paths") or [],
                        steer_queue=options.get("steer_queue"),
                        workspace_trusted=bool(options.get("workspace_trusted", False)),
                        agent_role=child_role, agent_depth=child_depth,
                        agent_type=str(options.get("agent_type", "general")),
                        stable_system_prefix=options.get("stable_system_prefix"),
                        memory_scope_id=subtask_id,
                        user_hook_callback=options.get("user_hook_callback"),
                        ssh_tool_callback=options.get("ssh_tool_callback"),
                        ssh_checkpoint_callback=options.get("ssh_checkpoint_callback"),
                        sandbox_tool_callback=options.get("sandbox_tool_callback"),
                        sandbox_enabled=bool(options.get("sandbox_enabled")),
                        parent_process_event_callback=options.get("parent_process_event_callback"),
                        subtask_started=options.get("subtask_started"),
                        subtask_progress=options.get("subtask_progress"),
                        subtask_completed=options.get("subtask_completed"),
                        subtask_group_completed=options.get("subtask_group_completed"),
                        run_id=subtask_id, worker=True,
                    )
                    async for event in child_events:
                        kind = event.get("type")
                        if kind == "chunk":
                            text = str(event.get("content", ""))
                            outputs.append(text)
                            result = on_progress(text)
                            if hasattr(result, "__await__"):
                                await result
                        elif kind == "tool_call":
                            name = str(event.get("name", "操作"))
                            args = event.get("arguments", {})
                            path = args.get("path") if isinstance(args, dict) else None
                            label = f"处理操作：{name}" + (f"（{Path(path).name}）" if path else "")
                            result = on_progress(label)
                            if hasattr(result, "__await__"):
                                await result
                        elif kind == "run_usage":
                            usage.append(dict(event.get("usage") or {}))
                        elif kind == "error":
                            status = "failed"
                            raise RuntimeError(str(event.get("detail") or "子任务执行失败。"))
                        elif kind == "cancelled":
                            status = "cancelled"
                            break
                    if cancel_event.is_set():
                        status = "cancelled"
                    elif status == "completed" and not "".join(outputs).strip():
                        # A worker that says nothing did not finish its task, whatever the loop reported.
                        status = "failed"
                finally:
                    stop_outcome = await run_user_hook(
                        options.get("user_hook_callback"), "SubagentStop", {
                            "agent_type": child_agent_type, "subtask_id": subtask_id,
                            "status": status,
                            "stop_hook_active": stop_continuations > 0,
                        },
                    )
                if (status != "cancelled" and stop_outcome.get("blocked")
                        and stop_continuations < _MAX_SUBAGENT_STOP_CONTINUATIONS):
                    # The hook demands more work: the same child session keeps
                    # running, no second runtime and no new conversation.
                    stop_continuations += 1
                    reason = str(stop_outcome.get("reason")
                                 or stop_outcome.get("additional_context") or "").strip()
                    status = "completed"
                    prompt = (
                        f"你刚才试图结束任务，但有钩子要求继续：{reason or '继续完成目标'}\n"
                        "请接着完成目标，完成后再次给出结论和证据。"
                    )
                    continue
                break
            return {
                "status": status, "result": "".join(outputs) or "子任务没有给出结果。",
                "evidence": usage, "session_id": conversation_id,
            }
        finally:
            try:
                if child_events is not None:
                    await child_events.aclose()
            finally:
                await run_user_hook(options.get("user_hook_callback"), "SessionEnd", {
                    "conversation_id": conversation_id, "reason": status,
                })

    async def _summarize_parallel_results(self, results: list[dict[str, Any]]) -> str:
        result = await self._model_router.complete_for(
            self._model_mgr.current_model, "moa",
            [{
                "role": "user",
                "content": (
                    "用中文把下面这些并行 Worker 的结果汇总成一段简洁、可操作的话给协调者："
                    "说明哪些失败了、各自改了哪些文件。不要应用或合并补丁。\n" + json.dumps([{
                        key: item.get(key) for key in (
                            "index", "title", "status", "summary", "changed_files",
                        )
                    } for item in results], ensure_ascii=False)
                ),
            }],
            max_tokens=600,
        )
        return str(result.text or "").strip()

    async def execute_code(
        self, code: str, *, run_id: str | None = None,
        conversation_id: str | None = None,
        tool_allow: list[str] | None = None, tool_deny: list[str] | None = None,
        read_only: bool = False, tool_catalog: list[dict[str, Any]] | None = None,
        event_callback: Any = None, cancel_event: Any = None, dry_run: bool = False,
        tool_dispatch: Any = None,
    ) -> dict[str, Any]:
        return await self._codeact.execute(
            code, run_id=run_id, conversation_id=conversation_id,
            tool_allow=tool_allow, tool_deny=tool_deny, read_only=read_only,
            tool_catalog=tool_catalog, event_callback=event_callback,
            cancel_event=cancel_event, dry_run=dry_run, tool_dispatch=tool_dispatch,
        )

    async def compact_context(self, context: dict[str, Any]) -> dict[str, Any]:
        return await self.context_maintenance.compact(context)

    def _checkpoint_path(
        self, raw_path: str, cwd: str | None = None,
        run_id: str | None = None, conversation_id: str | None = None,
    ) -> dict[str, Any]:
        path = Path(os.path.expandvars(os.path.expanduser(raw_path)))
        if not path.is_absolute():
            path = Path(cwd or Path.cwd()) / path
        path = path.resolve()
        root = path.parent
        while not root.exists() and root != root.parent:
            root = root.parent
        if not root.is_dir():
            raise ValueError("no existing workspace directory for checkpoint")
        relative = path.relative_to(root).as_posix()
        return self.checkpoints.create_checkpoint(
            root, [relative], run_id=run_id, conversation_id=conversation_id,
        )

    async def _emit_hook(self, runtime: AgentRunContext, point: str, **payload: Any) -> None:
        errors = await self.hooks.emit(point, **payload)
        if errors and runtime.event_queue is not None:
            await runtime.event_queue.put({"type": "hook_error", "point": point, "errors": errors})

    def _configured_trajectory_reviewer(self) -> TrajectoryReviewer:
        cfg = get_config()
        backend, model = cfg.trajectory_reviewer_backend, cfg.trajectory_reviewer_model
        if not cfg.trajectory_reviewer_enabled or backend != "litellm" or not model:
            return TrajectoryReviewer(backend=backend, model=model)

        async def review(events: list[dict[str, Any]], goal: str) -> dict[str, str]:
            result = await self._model_router.complete_for(
                model, "reflection",
                messages=[
                    {"role": "system", "content": (
                        "Review recent tool execution for a single concrete correction. "
                        "Return JSON with decision=continue or corrective_guidance and "
                        "optional concise guidance. Do not propose new work."
                    )},
                    {"role": "user", "content": json.dumps({
                        "goal": goal, "events": events,
                    }, ensure_ascii=False)},
                ],
                max_tokens=256,
            )
            try:
                return AgentOrchestrator._json_object(result.text)
            except (ValueError, json.JSONDecodeError):
                return {"decision": "continue"}

        return TrajectoryReviewer(review, backend=backend, model=model)

    # -- model-facing tools and Atlas tool adapters -------------------------

    def _model_facing_tools(self) -> list[dict[str, Any]]:
        """Assemble model-facing tools (body in :mod:`atlas.agent.tool_catalog`)."""
        return model_facing_tools(self)

    async def _execute_tools_node(self, state: ToolExecutionState) -> dict[str, Any]:
        """Execute tool calls from the last AI message (body in :mod:`atlas.agent.tool_node`).

        For tools in APPROVAL_REQUIRED_TOOLS, emits an approval.required
        event and waits for the approval callback before executing.
        """
        return await execute_tools_node(self, state)

    # -- public API ----------------------------------------------------------

    async def run(
        self,
        message: str,
        conversation_id: str,
        model: str | None = None,
        cancel_event: asyncio.Event | None = None,
        pause_event: asyncio.Event | None = None,
        approval_callback: Callable[[str, str, dict], Any] | None = None,
        plan_state: dict[str, Any] | None = None,
        plan_update_callback: Callable[[dict[str, Any]], Any] | None = None,
        force_plan: bool = False,
        evaluate_goal: bool = False,
        source_run_id: str | None = None,
        image_attachments: list[str] | None = None,
        video_attachments: list[str] | None = None,
        file_attachments: list[str] | None = None,
        active_skill_instructions: list[dict[str, str]] | None = None,
        run_id: str | None = None,
        steer_queue: asyncio.Queue[dict[str, str]] | None = None,
        inbox: DurableInbox | None = None,
        input_callback: Callable[[str, str, list[str] | None], Any] | None = None,
        runtime_event_callback: Callable[[dict[str, Any]], Any] | None = None,
        workspace: str | None = None,
        working_directory: str | None = None,
        working_directory_callback: Callable[[str | None], Any] | None = None,
        workspace_trusted: bool = False,
        agent_role: str = "general",
        agent_depth: int = 0,
        agent_type: str = "general",
        agent_preset_id: str = "default",
        agent_preset_capabilities: dict[str, Any] | None = None,
        permission_preset: str = "ask",
        moa: bool = False,
        workspace_rules: list[dict[str, Any]] | None = None,
        ignore_workspace_rules: bool = False,
        mode: str = "act",
        mode_explicit: bool | None = None,
        tool_mode: str = "native",
        tool_allow: list[str] | None = None,
        tool_deny: list[str] | None = None,
        mcp_server_allow: list[str] | None = None,
        read_only: bool = False,
        permission_mode: str = "full_access",
        allowed_paths: list[str] | None = None,
        user_hook_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        ssh_tool_callback: Callable[..., Any] | None = None,
        ssh_checkpoint_callback: Callable[[str, dict[str, Any]], Any] | None = None,
        sandbox_tool_callback: Callable[[str, str, dict[str, Any]], Any] | None = None,
        sandbox_enabled: bool = False,
        project_id: str | None = None,
        task_id: str | None = None,
        reasoning_effort: str | None = None,
        subtask_started: Callable[..., Any] | None = None,
        subtask_progress: Callable[..., Any] | None = None,
        subtask_completed: Callable[..., Any] | None = None,
        subtask_group_completed: Callable[..., Any] | None = None,
        worker: bool = False,
        stable_system_prefix: str | None = None,
        memory_scope_id: str = "",
        session_env: dict[str, str] | None = None,
        parent_process_event_callback: Callable[..., Any] | None = None,
        source: str = "foreground",
        ephemeral: bool = False,
        bypass_prompt_cache: bool = False,
        user_message_metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Run the agent on a user message, yielding streaming events.

        Historical keyword interface (H2.2): the arguments are packed into a
        :class:`~atlas.agent.run_phases.RunRequest` plus
        :class:`~atlas.agent.run_phases.RunCallbacks` pair and executed through
        :meth:`execute` — the single execution path all callers share.

        ``worker`` runs a delegated subtask: only the task, workspace and rules — no user memory,
        skill index or planning, and nothing is learned from it.
        Without this, workers followed the user's past interests instead of their goal.

        Args:
            message: The user's input text.
            conversation_id: Conversation to append to.
            model: Optional model override for this run.
            cancel_event: asyncio.Event — set to cancel the run.
            pause_event: asyncio.Event — clear to pause, set to resume.
            approval_callback: async (event_id, tool_name, args) -> 'allow'|'deny'
            plan_state: Previously persisted plan to resume.
            plan_update_callback: Persist generated or verified plan updates.
            force_plan: Create a verifiable plan even for a single-step request.
        """
        request = RunRequest(
            message=message, conversation_id=conversation_id, model=model,
            source=source,
            plan_state=plan_state, force_plan=force_plan, evaluate_goal=evaluate_goal,
            source_run_id=source_run_id, image_attachments=image_attachments,
            video_attachments=video_attachments, file_attachments=file_attachments,
            active_skill_instructions=active_skill_instructions, run_id=run_id,
            workspace=workspace, working_directory=working_directory,
            working_directory_callback=working_directory_callback,
            workspace_trusted=workspace_trusted,
            agent_role=agent_role, agent_depth=agent_depth, agent_type=agent_type,
            agent_preset_id=agent_preset_id,
            agent_preset_capabilities=agent_preset_capabilities,
            permission_preset=permission_preset,
            moa=moa, workspace_rules=workspace_rules,
            ignore_workspace_rules=ignore_workspace_rules, mode=mode,
            mode_explicit=(mode != "act" if mode_explicit is None else mode_explicit),
            tool_mode=tool_mode,
            tool_allow=tool_allow, tool_deny=tool_deny,
            mcp_server_allow=mcp_server_allow, read_only=read_only,
            permission_mode=permission_mode, allowed_paths=allowed_paths,
            sandbox_enabled=sandbox_enabled, project_id=project_id,
            task_id=task_id, reasoning_effort=reasoning_effort, worker=worker,
            stable_system_prefix=stable_system_prefix,
            memory_scope_id=memory_scope_id,
            session_env=dict(session_env or {}),
            ephemeral=ephemeral,
            bypass_prompt_cache=bypass_prompt_cache,
            inbox=inbox,
            user_message_metadata=(
                dict(user_message_metadata) if isinstance(user_message_metadata, dict) else None
            ),
        )
        callbacks = RunCallbacks(
            cancel_event=cancel_event, pause_event=pause_event,
            approval_callback=approval_callback,
            plan_update_callback=plan_update_callback,
            steer_queue=steer_queue, input_callback=input_callback,
            runtime_event_callback=runtime_event_callback,
            user_hook_callback=user_hook_callback,
            ssh_tool_callback=ssh_tool_callback,
            ssh_checkpoint_callback=ssh_checkpoint_callback,
            sandbox_tool_callback=sandbox_tool_callback,
            subtask_started=subtask_started, subtask_progress=subtask_progress,
            subtask_completed=subtask_completed,
            subtask_group_completed=subtask_group_completed,
            parent_process_event_callback=parent_process_event_callback,
        )
        async with aclosing(self.execute(request, callbacks)) as events:
            async for event in events:
                yield event

    def execute(
        self, request: "RunRequest", callbacks: "RunCallbacks",
    ) -> AsyncIterator[dict[str, Any]]:
        """Single execution path (H2.2): named phases over RunRequest/RunCallbacks.

        New callers should prefer this over the historical keyword interface.
        """
        async def scoped() -> AsyncIterator[dict[str, Any]]:
            async def publish_auxiliary_usage(usage: dict[str, Any]) -> None:
                callback = callbacks.runtime_event_callback
                if callback is None:
                    return
                published = callback({"type": "run_usage", "usage": usage})
                if hasattr(published, "__await__"):
                    await published

            from atlas.models.router import model_usage_callback

            async with aclosing(execute_run(self, request, callbacks)) as events:
                while True:
                    # Keep the usage callback scoped to one ``anext`` call. The
                    # outer async generator may be closed by a cancellation task;
                    # spanning a yield with a ContextVar token then resets that
                    # token from a different asyncio Context during aclose.
                    with model_usage_callback(publish_auxiliary_usage):
                        try:
                            event = await anext(events)
                        except StopAsyncIteration:
                            break
                    yield event

        return scoped()
    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _multimodal_content(
        message: str,
        image_attachments: list[str],
        video_attachments: list[str] | None = None,
        file_attachments: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Build the LiteLLM-compatible user content for a transient media turn.

        Image blocks stay exactly as before. Validated video and PDF/file data
        URLs become typed content blocks so the kernel's
        ``persist_session_attachments`` pass can replace them with durable
        ``atlas-attachment://`` refs in the stored user message.
        """
        media_attachments = [*(video_attachments or []), *(file_attachments or [])]
        default_text = (
            "Please review the attached media." if media_attachments
            else "Please describe these images."
        )
        blocks: list[dict[str, Any]] = [
            {"type": "text", "text": message or default_text},
        ]
        blocks.extend(
            {"type": "image_url", "image_url": {"url": image}}
            for image in image_attachments
        )
        blocks.extend(
            {"type": "video_url", "video_url": {"url": video}}
            for video in video_attachments or []
        )
        for index, document in enumerate(file_attachments or []):
            suffix = "pdf" if document.startswith("data:application/pdf;") else "bin"
            blocks.append({
                "type": "input_file",
                "file_data": document,
                "filename": f"attachment-{index + 1}.{suffix}",
            })
        return blocks

    @classmethod
    def _json_object(cls, raw: str, stage: str = "Model") -> dict[str, Any]:
        """Parse a JSON object out of a routed model completion's text.

        ``stage`` names the calling phase so a parse failure points at the real
        culprit — ``_json_object`` is shared by planning, verification, goal
        evaluation and trajectory review, and a hard-coded "Planner" label sent
        every failure to the wrong module.
        """
        raw = str(raw or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            raw = raw.split("\n", 1)[-1].removesuffix("```").strip()
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < start:
            raise ValueError(f"{stage} response did not contain a JSON object")
        value = json.loads(raw[start:end + 1])
        if not isinstance(value, dict):
            raise ValueError(f"{stage} response must be a JSON object")
        return value

    async def _create_plan(self, message: str, model: str) -> TaskPlan:
        messages = [{"role": "system", "content": (
            "Break the user's multi-step task into a concise ordered plan. "
            "Return only JSON with goal and subtasks. Each subtask needs a stable "
            "id, title, and a concrete verification condition."
        )}]
        messages.append({"role": "user", "content": message})
        result = await self._model_router.complete_for(
            model, "planning", messages, max_tokens=1200,
        )
        try:
            return TaskPlan.from_dict(self._json_object(result.text, "Planner"))
        except (ValueError, json.JSONDecodeError) as exc:
            # 上游偶发秒回非 JSON（实测失败耗时 1.8s vs 正常 2.6s+，同会话重试即过）。
            # 规划是优化项，一次抖动不该让整轮对话失败 —— 收紧提示词重试一次。
            log.warning("agent.plan_parse_retry", error=str(exc), exc_info=True)
            retry_messages = [
                *messages[:-1],
                {"role": "user", "content": (
                    f"{message}\n\nReturn ONLY a single JSON object, no prose, no "
                    "markdown fences. Required shape: "
                    '{"goal": "...", "subtasks": [{"id": "...", "title": "...", '
                    '"verification": "..."}]}'
                )},
            ]
            retry = await self._model_router.complete_for(
                model, "planning", retry_messages, max_tokens=1200,
            )
            return TaskPlan.from_dict(self._json_object(retry.text, "Planner"))

    async def _verify_plan(
        self, plan: TaskPlan, response_text: str, model: str,
    ) -> list[dict[str, Any]]:
        pending = [item for item in plan.subtasks if item.status != "completed"]
        if not pending:
            return []
        result = await self._model_router.complete_for(
            model, "reflection",
            messages=[
                {"role": "system", "content": (
                    "Verify each pending subtask against the assistant's final response. "
                    "Mark completed only when the response provides concrete evidence for "
                    "its verification condition. Return only JSON: {\"results\":["
                    "{\"id\":\"...\",\"completed\":true,\"evidence\":\"...\"}]}. "
                    "Omit unverified subtasks."
                )},
                {"role": "user", "content": json.dumps({
                    "subtasks": [item.__dict__ for item in pending],
                    "final_response": response_text,
                }, ensure_ascii=False)},
            ],
            max_tokens=1200,
        )
        results = self._json_object(result.text, "Plan verifier").get("results")
        if not isinstance(results, list):
            raise ValueError("Verifier response requires a results list")
        return results

    async def _evaluate_goal(
        self, goal: str, plan: TaskPlan | None, response_text: str, model: str,
    ) -> dict[str, Any]:
        """Judge the complete goal using the response and verified plan evidence."""
        if plan is None:
            return {
                "satisfied": False,
                "evidence": "",
                "reason": "No structured plan was available for goal evaluation.",
            }
        result = await self._model_router.complete_for(
            model, "reflection",
            messages=[
                {"role": "system", "content": (
                    "Evaluate whether the user's complete goal is satisfied. Check the "
                    "final response and every plan verification requirement and its "
                    "recorded evidence. A completed subtask alone is not proof. Return "
                    "only JSON with boolean satisfied, concise evidence, and reason. "
                    "Set satisfied true only when the response and evidence together "
                    "support every material part of the goal."
                )},
                {"role": "user", "content": json.dumps({
                    "goal": goal,
                    "plan": plan.to_dict(),
                    "final_response": response_text,
                }, ensure_ascii=False)},
            ],
            max_tokens=1200,
        )
        value = self._json_object(result.text, "Goal evaluator")
        satisfied = value.get("satisfied")
        evidence = value.get("evidence")
        reason = value.get("reason")
        if (
            not isinstance(satisfied, bool)
            or not isinstance(evidence, str)
            or not isinstance(reason, str)
            or (satisfied and not evidence.strip())
        ):
            return {
                "satisfied": False,
                "evidence": "",
                "reason": "Goal evaluator returned an invalid decision or missing evidence.",
            }
        return {
            "satisfied": satisfied,
            "evidence": evidence.strip(),
            "reason": reason.strip(),
        }

    @staticmethod
    def _recent_provider_messages(messages: list[BaseMessage], *, limit: int) -> list[BaseMessage]:
        """Keep a compacted tail aligned to complete provider tool-call cycles."""
        history = [item for item in messages if not isinstance(item, SystemMessage)]
        start = max(0, len(history) - limit)
        if start < len(history) and isinstance(history[start], ToolMessage):
            assistant = start - 1
            while assistant >= 0 and isinstance(history[assistant], ToolMessage):
                assistant -= 1
            if (assistant >= 0 and isinstance(history[assistant], AIMessage)
                    and history[assistant].tool_calls):
                start = assistant
            else:
                while start < len(history) and isinstance(history[start], ToolMessage):
                    start += 1
        return history[start:]

    @staticmethod
    def _to_litellm_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
        """Convert LangChain messages to LiteLLM-compatible dicts."""
        result: list[dict[str, Any]] = []
        for msg in messages:
            if isinstance(msg, SystemMessage):
                result.append({"role": "system", "content": msg.content})
            elif isinstance(msg, HumanMessage):
                result.append({"role": "user", "content": msg.content})
            elif isinstance(msg, AIMessage):
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.content or "",
                }
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc["args"]),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                result.append(entry)
            elif isinstance(msg, ToolMessage):
                result.append({
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id,
                    "content": msg.content,
                })
            else:
                result.append({"role": "user", "content": str(msg.content)})
        return result


# H2.2 module split: imported last so these modules can refer back to
# ``atlas.agent`` attributes (AgentRunContext, SYSTEM_PROMPT, get_config)
# lazily at call time without import cycles.
from atlas.agent.run_phases import RunCallbacks, RunRequest, execute_run
from atlas.agent.tool_catalog import model_facing_tools
from atlas.agent.tool_node import execute_tools_node

__all__ = [
    "AgentOrchestrator", "AgentRunContext", "RunCallbacks", "RunRequest",
    "SYSTEM_PROMPT", "ToolExecutionState",
]
