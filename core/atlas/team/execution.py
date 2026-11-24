"""Team task execution wiring (W9-3 follow-up): real agent runner + live mailbox.

``TeamCoordinator`` deliberately takes an injected async ``runner`` and an
optional ``AgentMailbox``; the server constructed it with neither, so a board
task could be claimed and then only reported ``runner_not_configured``. This
module supplies the shortest real seam using components that already exist:

* execution: one :meth:`AgentOrchestrator.run` turn per task, in the team's
  workspace and conversation, with the task title/description as the prompt;
* result: the streamed assistant text plus the tool names the task used;
* delivery: :meth:`TeamCoordinator.send_message` records the structured result
  on the durable board and fans it out to every member address through the
  coordinator's ``AgentMailbox`` (``send_nowait``), which is the same in-process
  wakeup path live subagents already pump.

The composition root only needs one call after it constructs the coordinator
and orchestrator::

    from atlas.team.execution import wire_team_execution
    wire_team_execution(services)

Nothing here opens a new store or a second mailbox when the orchestrator's
delegation service already owns one.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

Runner = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]

_MAX_SUMMARY_CHARS = 8_000
_MAX_PROMPT_DESCRIPTION_CHARS = 8_000


def _member_names(team: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for member in team.get("members") or ():
        if isinstance(member, dict):
            name = str(member.get("name") or "").strip()
        else:
            name = str(member or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def build_task_prompt(team: dict[str, Any], task: dict[str, Any]) -> str:
    """One bounded prompt describing the board task and its team context."""
    lines = [
        "You are executing one task on a shared multi-agent team board.",
        f"Team: {str(team.get('name') or '')}",
    ]
    goal = str(team.get("goal") or "").strip()
    if goal:
        lines.append(f"Team goal: {goal}")
    lines.append(f"Task: {str(task.get('title') or '')}")
    description = str(task.get("description") or "").strip()
    if description:
        lines.append(f"Task details: {description[:_MAX_PROMPT_DESCRIPTION_CHARS]}")
    owner = str(task.get("owner") or "").strip()
    if owner:
        lines.append(f"Task owner: {owner}")
    members = _member_names(team)
    if members:
        lines.append(f"Team members: {', '.join(members)}")
    lines.append(
        "Do only this task. End with a concise result summary; the board records "
        "your reply and delivers it to the team."
    )
    return "\n".join(lines)


def build_agent_runner(
    orchestrator: Any,
    *,
    coordinator: Any | None = None,
    permission_mode: str = "full_access",
    workspace_trusted: bool = True,
    max_summary_chars: int = _MAX_SUMMARY_CHARS,
) -> Runner:
    """Return a ``TeamCoordinator`` runner backed by one real agent turn."""

    async def runner(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        team_id = str(team.get("team_id") or "")
        task_id = str(task.get("task_id") or "")
        owner = str(task.get("owner") or "").strip()
        conversation_id = str(team.get("conversation_id") or "").strip() or f"team-{team_id}"
        workspace = str(team.get("workspace") or "").strip() or None
        run_id = f"team-{team_id}-{task_id}"

        chunks: list[str] = []
        final_response = ""
        tool_names: list[str] = []
        tool_errors = 0

        async for event in orchestrator.run(
            build_task_prompt(team, task),
            conversation_id,
            run_id=run_id,
            source_run_id=run_id,
            workspace=workspace,
            working_directory=workspace,
            workspace_trusted=bool(workspace_trusted and workspace),
            permission_mode=permission_mode,
            agent_role="worker",
            agent_type="worker",
        ):
            kind = str(event.get("type") or "")
            if kind == "chunk":
                chunks.append(str(event.get("content") or ""))
            elif kind == "tool_call":
                name = str(event.get("name") or "").strip()
                if name and name not in tool_names:
                    tool_names.append(name)
            elif kind == "tool_result" and event.get("is_error"):
                tool_errors += 1
            elif kind == "atlas.result":
                result = event.get("result")
                if isinstance(result, dict):
                    final_response = str(result.get("final_response") or "")

        summary = "".join(chunks).strip() or final_response
        if len(summary) > max_summary_chars:
            summary = summary[:max_summary_chars]

        result = {
            "team_id": team_id,
            "task_id": task_id,
            "owner": owner,
            "summary": summary,
            "tool_calls": tool_names,
            "tool_errors": tool_errors,
            "run_id": run_id,
        }
        if coordinator is not None and owner and owner in _member_names(team):
            # Durable board row + live AgentMailbox fan-out (send_nowait).
            coordinator.send_message(
                team_id,
                owner,
                to_member="all",
                kind="verdict",
                body=json.dumps(
                    {"type": "team.task.result", "status": "reported", **result},
                    ensure_ascii=False,
                ),
            )
        return {"result": result, "artifacts": []}

    return runner


def wire_team_execution(services: Any) -> dict[str, Any]:
    """Attach the real runner and a live mailbox to ``services.team_coordinator``.

    Returns a machine-readable receipt so the caller can log exactly which
    seams were present. It is inert when the coordinator is absent.
    """
    coordinator = getattr(services, "team_coordinator", None)
    if coordinator is None:
        return {"wired": False, "reason": "team_coordinator_missing"}
    orchestrator = getattr(services, "orchestrator", None)
    if orchestrator is None or not hasattr(orchestrator, "run"):
        return {"wired": False, "reason": "orchestrator_missing"}

    mailbox = None
    source = "new"
    delegation = getattr(orchestrator, "_delegation", None)
    if delegation is not None:
        mailbox = getattr(delegation, "mailbox", None)
        source = "delegation"
    if mailbox is None:
        from atlas.agent.mailbox import AgentMailbox

        mailbox = AgentMailbox()
        source = "app"
        if getattr(services, "team_mailbox", None) is None:
            # Exposed for live members that want to receive team fan-out; the
            # shared AppServices class is unchanged.
            services.team_mailbox = mailbox

    coordinator.set_mailbox(mailbox)
    coordinator.set_runner(build_agent_runner(orchestrator, coordinator=coordinator))
    return {
        "wired": True,
        "runner": "agent_orchestrator.run",
        "mailbox_source": source,
        "mailbox_type": type(mailbox).__name__,
    }


__all__ = ["Runner", "build_agent_runner", "build_task_prompt", "wire_team_execution"]
