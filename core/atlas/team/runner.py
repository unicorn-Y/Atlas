"""Real execution seam for the multi-agent team board (DSH team parity).

The W9-3 coordinator shipped with an *injected* runner and no production
implementation: every ``/api/teams/{team}/tasks/{task}/run`` returned
``runner_not_configured``. This module closes that gap without adding a second
agent core.

Design boundaries:

* Execution is the canonical ``AgentOrchestrator._run_atlas_subtask`` path —
  the same independent child session, policy, hooks and cancellation the
  built-in ``delegate_task`` and the workflow node runner already use.
* The durable board stays in :class:`atlas.team.store.TeamStore`. Live member
  messages ride the existing :class:`atlas.agent.mailbox.AgentMailbox` under
  ``member@team_id``; a running child receives them through its steer queue,
  queued messages are drained into the next task's context.
* Nothing here executes tools itself. Approvals, sandboxing, workspace rules
  and tool permissions are the child run's own contract.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog

log = structlog.get_logger()

__all__ = ["TeamAgentRunner", "TeamRunner", "install_team_runner", "team_address"]

_ADDRESS_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]+")
_SUBTASK_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_CONTEXT_CHARS = 8000
_MAX_MESSAGES = 20
_MAX_PROGRESS_LINES = 40


def team_address(member: str, team_id: str) -> str | None:
    """Return a mailbox address for a member, or ``None`` when it cannot be one.

    ``AgentMailbox`` addresses accept ``[A-Za-z0-9_.:-]`` only. A team name or
    member name with spaces/CJK keeps working on the durable board; it simply
    has no live mailbox, and the coordinator's delivery attempt is skipped.
    """
    clean_member = _ADDRESS_UNSAFE.sub("_", str(member or "")).strip("_")
    clean_team = _ADDRESS_UNSAFE.sub("_", str(team_id or "")).strip("_")
    if not clean_member or not clean_team:
        return None
    if clean_member[0] in "_.:-" or clean_team[0] in "_.:-":
        return None
    return f"{clean_member}@{clean_team}"


class TeamAgentRunner:
    """Run one claimed team task through the canonical native subagent loop.

    ``orchestrator`` may be an object or a zero-argument callable returning it,
    so the app can install the runner before/after the orchestrator field is
    populated without rebuilding the coordinator.
    """

    def __init__(
        self,
        orchestrator: Any | Callable[[], Any] | None,
        *,
        permission_mode: str = "full_access",
        max_progress_lines: int = _MAX_PROGRESS_LINES,
        mailbox: Any | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self.permission_mode = permission_mode
        self.max_progress_lines = max_progress_lines
        #: Mailbox owned by the app team wiring. When set, it is authoritative:
        #: the coordinator delivers to the same object, so a message can never
        #: land in a queue this runner does not read.
        self._mailbox_seam = mailbox

    def set_mailbox(self, mailbox: Any | None) -> None:
        """Install or replace the live member mailbox."""
        self._mailbox_seam = mailbox

    def _resolve_orchestrator(self) -> Any:
        source = self._orchestrator
        if callable(source) and not hasattr(source, "_run_atlas_subtask"):
            source = source()
        return source

    async def __call__(self, team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        orchestrator = self._resolve_orchestrator()
        runner = getattr(orchestrator, "_run_atlas_subtask", None)
        if not callable(runner):
            raise RuntimeError("team runner requires the native Atlas subagent executor")

        team_id = str(team.get("team_id") or "")
        task_id = str(task.get("task_id") or "")
        owner = str(task.get("owner") or "")
        if not owner:
            raise RuntimeError("team task needs an owner before it can run")
        workspace = str(team.get("workspace") or "").strip()
        if not workspace:
            raise RuntimeError("team workspace is required for task execution")
        if not Path(workspace).expanduser().is_dir():
            raise RuntimeError(f"team workspace does not exist: {workspace}")

        member = self._member(team, owner)
        model = str(member.get("model") or team.get("model") or "") or None
        permission_mode = str(
            member.get("permission_mode") or team.get("permission_mode") or self.permission_mode
        )
        subtask_id = self._subtask_id(team_id, task_id)
        steer_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        progress: list[str] = []

        async def on_progress(text: str) -> None:
            value = str(text or "").strip()
            if value and len(progress) < self.max_progress_lines:
                progress.append(value[:400])

        mailbox = self._resolve_mailbox(orchestrator)
        address = team_address(owner, team_id)
        pending = await self._drain(mailbox, address)
        pump = self._start_pump(mailbox, address, steer_queue) if address else None
        options = {
            "model": model,
            "permission_mode": permission_mode,
            "agent_role": "leaf",
            "agent_type": "team_member",
            "depth": 1,
            "steer_queue": steer_queue,
            "workspace_trusted": bool(team.get("workspace_trusted", False)),
        }
        goal = self._goal_text(team, task)
        context = self._context_text(team, task, pending)
        try:
            result = await runner(
                goal=goal,
                context=context,
                cwd=workspace,
                subtask_id=subtask_id,
                atlas_options=options,
                on_progress=on_progress,
            )
        finally:
            if pump is not None:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)

        status = str(result.get("status") or "failed")
        summary = str(result.get("result") or "").strip()
        if status != "completed":
            raise RuntimeError(summary or f"team task {status}")
        changed = [str(item) for item in result.get("changed_files") or () if str(item)]
        payload = {
            "summary": summary,
            "status": status,
            "session_id": str(result.get("session_id") or ""),
            "tokens": result.get("tokens") or {},
            "changed_files": changed,
        }
        if progress:
            payload["progress"] = progress
        return {"result": payload, "artifacts": changed}

    # -- inputs --

    @staticmethod
    def _member(team: dict[str, Any], owner: str) -> dict[str, Any]:
        for member in team.get("members") or ():
            if isinstance(member, dict) and str(member.get("name") or "") == owner:
                return member
        return {}

    def _resolve_mailbox(self, orchestrator: Any) -> Any | None:
        if self._mailbox_seam is not None:
            return self._mailbox_seam
        delegation = getattr(orchestrator, "_delegation", None)
        return getattr(delegation, "mailbox", None)

    @staticmethod
    def _subtask_id(team_id: str, task_id: str) -> str:
        raw = f"team_{team_id}_{task_id}"
        clean = _SUBTASK_ID_UNSAFE.sub("_", raw)
        return clean[:128] or "team_task"

    @staticmethod
    def _goal_text(team: dict[str, Any], task: dict[str, Any]) -> str:
        title = str(task.get("title") or "").strip()
        description = str(task.get("description") or "").strip()
        team_goal = str(team.get("goal") or "").strip()
        parts = [f"团队任务：{title}"]
        if description:
            parts.append(description)
        if team_goal:
            parts.append(f"团队目标：{team_goal}")
        parts.append(
            "你是在团队看板中被分配该任务的成员。直接完成工作；需要向协调者或同伴汇报时"
            "调用 team_send_message（kind=brief/update/question/handoff/verdict），"
            "需要查看看板时调用 team_status。最终回复会被登记为该任务的结果。"
        )
        return "\n\n".join(parts)

    def _context_text(
        self,
        team: dict[str, Any],
        task: dict[str, Any],
        pending: list[str],
    ) -> str:
        lines = [
            f"team_id: {team.get('team_id', '')}",
            f"member: {task.get('owner', '')}",
            f"workspace: {team.get('workspace', '')}",
        ]
        if task.get("depends_on"):
            lines.append(f"depends_on: {', '.join(str(item) for item in task['depends_on'])}")
        tasks = team.get("_tasks") or []
        if tasks:
            lines.append("")
            lines.append("当前任务板：")
            for row in tasks[:40]:
                lines.append(
                    f"- [{row.get('status', '')}] {row.get('task_id', '')} "
                    f"{row.get('title', '')} (owner={row.get('owner') or '-'})"
                )
        messages = team.get("_messages") or []
        if messages:
            lines.append("")
            lines.append("最近的团队消息：")
            for row in messages[-_MAX_MESSAGES:]:
                body = str(row.get("body") or "").replace("\n", " ")[:200]
                lines.append(
                    f"- {row.get('from_member', '')} -> {row.get('to_member', '')} "
                    f"[{row.get('kind', '')}] {body}"
                )
        if pending:
            lines.append("")
            lines.append("你不在线时收到的团队消息：")
            lines.extend(f"- {item}" for item in pending)
        text = "\n".join(lines)
        return text[:_MAX_CONTEXT_CHARS]

    # -- live mailbox --

    @staticmethod
    async def _drain(mailbox: Any, address: str | None) -> list[str]:
        if mailbox is None or address is None:
            return []
        try:
            messages = await mailbox.receive(address, wait=False, limit=_MAX_MESSAGES)
        except (RuntimeError, ValueError, TypeError, OSError):
            return []
        return [f"{item.sender}: {item.content}" for item in messages]

    @staticmethod
    def _start_pump(
        mailbox: Any, address: str, steer_queue: asyncio.Queue[dict[str, Any]],
    ) -> asyncio.Task[Any] | None:
        if mailbox is None:
            return None

        async def pump() -> None:
            while True:
                messages = await mailbox.receive(address, wait=True)
                for message in messages:
                    steer_queue.put_nowait({
                        "content": (
                            f"[团队消息 {message.sender}] {message.content}"
                        ),
                        "event_id": f"team-mail-{message.revision}",
                        "sender": message.sender,
                        "mail_revision": message.revision,
                    })

        try:
            return asyncio.get_running_loop().create_task(pump(), name=f"team-mailbox-{address}")
        except RuntimeError:
            return None


def _board_snapshot(coordinator: Any, team_id: str) -> dict[str, Any]:
    """Attach the live board rows the runner passes as model context."""
    try:
        snapshot = coordinator.status(team_id)
    except (LookupError, ValueError, TypeError, RuntimeError):
        return {}
    return {
        "_tasks": snapshot.get("tasks") or [],
        "_messages": snapshot.get("messages") or [],
    }


def _live_mailbox(services: Any, coordinator: Any) -> Any | None:
    """Resolve the one mailbox the coordinator and the runner must share.

    The orchestrator-owned delegation mailbox only exists after the
    orchestrator does, so this is called both at install time and on every
    bound run. One implementation keeps those two paths from drifting apart
    (they were two copies of the same six statements).
    """
    orchestrator = getattr(services, "orchestrator", None)
    delegation = getattr(orchestrator, "_delegation", None)
    delegate_mailbox = getattr(delegation, "mailbox", None)
    coordinator_mailbox = getattr(coordinator, "_mailbox", None)
    return coordinator_mailbox if coordinator_mailbox is not None else delegate_mailbox


def _bind_mailbox(coordinator: Any, runner: TeamAgentRunner, mailbox: Any | None) -> None:
    """Point the coordinator and the runner at the same mailbox object."""
    if mailbox is None:
        return
    setter = getattr(coordinator, "set_mailbox", None)
    if callable(setter) and getattr(coordinator, "_mailbox", None) is not mailbox:
        setter(mailbox)
    runner.set_mailbox(mailbox)


def install_team_runner(services: Any, coordinator: Any | None = None) -> TeamAgentRunner | None:
    """Bind the native runner and live mailbox to the app's team coordinator.

    Returns the installed runner (or ``None`` when no coordinator exists). A
    missing orchestrator is not an error at install time: the provider resolves
    lazily and ``run_task`` keeps returning ``runner_not_configured`` semantics
    until the executor exists.

    Wiring contract (proved end to end in the PACK-43 tests):
    coordinator.dispatch_task → run_task → claim on the durable board →
    ``TeamAgentRunner`` → canonical child run → board row updated →
    ``team.updated`` emitted. The runner enriches the team row with the board
    snapshot it passes as model context.
    """
    coordinator = coordinator if coordinator is not None else getattr(services, "team_coordinator", None)
    if coordinator is None:
        return None

    def provider() -> Any:
        return getattr(services, "orchestrator", None)

    runner = TeamAgentRunner(provider, mailbox=_live_mailbox(services, coordinator))

    async def bound(team: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        # Re-resolve: the orchestrator (and therefore the delegation mailbox)
        # may have been created after this runner was installed.
        _bind_mailbox(coordinator, runner, _live_mailbox(services, coordinator))
        enriched = {**team, **_board_snapshot(coordinator, str(team.get("team_id") or ""))}
        return await runner(enriched, task)

    setter = getattr(coordinator, "set_runner", None)
    if callable(setter):
        setter(bound)
    else:  # pragma: no cover - older coordinator shape
        coordinator._runner = bound

    _bind_mailbox(coordinator, runner, _live_mailbox(services, coordinator))
    return runner


#: Documented production name for the team executor. The class keeps its
#: historical ``TeamAgentRunner`` name so existing imports continue to work.
TeamRunner = TeamAgentRunner
