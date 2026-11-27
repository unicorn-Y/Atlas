# Ported from openai/codex@6c0c6759d0617d7670826b61aca0a931bbb6db1f: codex-rs/models-manager/src/collaboration_mode_presets.rs (Apache-2.0)
# Ported from openai/codex@6c0c6759d0617d7670826b61aca0a931bbb6db1f: codex-rs/core/src/tools/handlers/plan.rs (Apache-2.0)
# SPDX-License-Identifier: Apache-2.0
# Behavior from Claude Code v2.1.296 docs: https://code.claude.com/docs/en/permission-modes#analyze-before-you-edit-with-plan-mode
"""Plan mode policy using Atlas TaskPlan, TodoStore and plan persistence callback."""

from __future__ import annotations

import inspect
from typing import Any, Callable, Mapping, Sequence

from atlas.agent.planning import TaskPlan
from atlas.agent.todo_state import TodoStore
from atlas.engine.kernel.tools import EDIT_TOOL_NAMES, READ_ONLY_TOOLS as KERNEL_READ_ONLY_TOOLS

#: Actions ``local_file`` may perform without changing user state. The same
#: classifier ``ToolScheduler.supports_parallel`` uses for local_file, so plan
#: mode, parallel scheduling and approval agree on what "read" means.
READ_ONLY_FILE_ACTIONS = frozenset({"read", "list", "glob", "search", "stat"})

READ_ONLY_TOOLS = frozenset({
    "read_file", "search_files", "glob", "grep", "Read", "Glob", "Grep",
    "local_file",
    "web_search", "web_fetch", "deep_research", "WebSearch", "WebFetch", "session_search", "clarify", "ask_user",
    "android_preflight", "android_discover_project", "android_list_devices",
    "android_list_avds", "android_logs", "android_ui_status",
    "android_ui_describe", "android_ui_resolve", "ios_preflight",
    "ios_list_simulators", "ios_discover_project", "ios_logs", "ios_ui_status",
    "ios_ui_describe", "view_image", "update_plan", "list_available_plugins_to_install",
    "TaskGet", "TaskList", "tool_search", "skill_search", "use_skill", "memory_search",
})


def tool_is_read_only(name: str, arguments: Mapping[str, Any] | None = None) -> bool:
    """One answer for "may plan mode run this call?".

    ``local_file`` is one tool whose safety depends on its action, so it is
    classified here exactly as the scheduler classifies it: read-shaped actions
    pass, anything else does not. Edit tools are never read-only even when the
    name would otherwise appear in a set.
    """
    if name in EDIT_TOOL_NAMES:
        return False
    if name == "local_file":
        action = str((arguments or {}).get("action") or "read").lower()
        return action in READ_ONLY_FILE_ACTIONS
    return name in READ_ONLY_TOOLS or name in KERNEL_READ_ONLY_TOOLS


class PlanMode:
    """Wrap the caller's existing session/run context; never open another store.

    Persist via the existing run_drive plan_update_callback. `session_state` may
    be AgentRunContext or its current state dictionary. Approval must originate
    from user input; a model tool cannot authorize execution.
    """
    def __init__(self, session_state: Any, config: Mapping[str, Any] | None = None, *,
                 plan_state: Mapping[str, Any] | None = None,
                 plan_update_callback: Callable[[dict[str, Any]], Any] | None = None,
                 todo_store: TodoStore | None = None):
        self.state = session_state
        self.config = dict(config or {})
        self.persist = plan_update_callback
        self.todo_store = todo_store or self._get("todo_store", None)
        value = plan_state or self._get("plan_state", None)
        self._restored_mode: str | None = None
        self.plan = None
        if value:
            snapshot = dict(value)
            stored_mode = str(snapshot.get("mode") or "")
            # A mode-only snapshot is how EnterPlanMode survives a resume before
            # the model has produced a plan; it is not a corrupt TaskPlan.
            if stored_mode in {"act", "plan"}:
                self._restored_mode = stored_mode
                self._set("mode", stored_mode)
            try:
                self.plan = TaskPlan.from_dict(snapshot)
            except ValueError:
                self.plan = None

    def _get(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default) if isinstance(self.state, dict) else getattr(self.state, key, default)

    def _set(self, key: str, value: Any) -> None:
        if isinstance(self.state, dict):
            self.state[key] = value
        else:
            setattr(self.state, key, value)

    @property
    def active(self) -> bool:
        return self._get("mode", "act") == "plan"

    def enter(self) -> None:
        self._set("mode", "plan")

    def approve(self, *, user_approved: bool) -> None:
        if not user_approved:
            raise PermissionError("Execution requires user approval of the plan")
        self._set("mode", "act")

    def require_tool(self, name: str, *, read_only: bool = False,
                     arguments: Mapping[str, Any] | None = None) -> None:
        if self.active and not tool_is_read_only(name, arguments) and not read_only:
            raise PermissionError(f"Tool {name} is unavailable in read-only plan mode")

    def filter_tools(self, tools: Sequence[Mapping[str, Any]], *,
                     read_only_names: Sequence[str] = ()) -> list[Mapping[str, Any]]:
        if not self.active:
            return list(tools)
        names = frozenset(read_only_names)
        return [
            tool for tool in tools
            if tool_is_read_only(str((tool.get("function") or tool).get("name", "")))
            or str((tool.get("function") or tool).get("name", "")) in names
        ]

    async def update_plan(self, value: Mapping[str, Any]) -> dict[str, Any]:
        plan = TaskPlan.from_dict(dict(value))
        snapshot = plan.to_dict()
        # Persist the live mode beside the plan: a resumed session must not come
        # back in plan mode with execution tools, nor in act mode while the
        # transcript still says "wait for approval".
        snapshot["mode"] = str(self._get("mode", "act"))
        if self.persist is None:
            raise RuntimeError("Plan updates require the existing plan_update_callback")
        result = self.persist(snapshot)
        if inspect.isawaitable(result):
            await result
        # Commit only after the existing state persistence succeeds.
        self.plan = plan
        self._set("plan_state", snapshot)
        if self.todo_store is not None:
            self.todo_store.write([
                {"id": item.id, "content": item.title, "status": item.status}
                for item in plan.subtasks
            ])
        return {"type": "plan_updated", "plan": snapshot, "resumed": False}

    def model_settings(self, model: str, effort: str | None = None) -> tuple[str, str | None]:
        if not self.active:
            return model, effort
        engine = self.config.get("engine", self.config)
        # Empty/invalid overrides should fall back as a unit; a configured
        # planning model is otherwise an explicit override for this phase.
        override_model = engine.get("planning_model")
        selected = str(override_model).strip() if isinstance(override_model, str) and override_model.strip() else model
        from atlas.models.reasoning_stages import effort_for_phase, load_stage_config
        stage = self.config.get("reasoning_stages")
        if stage is None:
            stage = load_stage_config()
        # Codex's Plan preset retains the current model and sets effort to medium;
        # keep Atlas's explicit planning overrides ahead of that default.
        override_effort = engine.get("planning_reasoning_effort")
        planning_effort = str(override_effort).strip() if isinstance(override_effort, str) and override_effort.strip() else (
            effort_for_phase(stage, "planning") or "medium"
        )
        return selected, planning_effort

    def prompt(self) -> str:
        if not self.active:
            return ""
        return (
            "Plan mode: investigate with read-only tools, produce a concrete plan, "
            "and wait for the user's approval before execution. Do not edit files, "
            "run commands, start processes, or delegate work that changes state."
        )
