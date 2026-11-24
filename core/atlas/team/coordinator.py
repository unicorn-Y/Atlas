"""Multi-agent team coordination (W9-3).

``TeamCoordinator`` owns the team lifecycle, the shared task board (dependency
validation, atomic claim, complete/fail transitions) and the structured member
message bus. Persistence is delegated to :class:`atlas.team.store.TeamStore`;
model execution is an injected async ``runner`` so unit tests never touch a
provider. Every state change is announced as a ``team.updated`` event through an
optional emitter (sync or awaitable).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from atlas.team.store import TeamStore

TASK_STATUSES: frozenset[str] = frozenset({
    "pending", "in_progress", "blocked", "completed", "failed",
})
MESSAGE_KINDS: frozenset[str] = frozenset({
    "brief", "update", "question", "handoff", "verdict",
})
MAX_MESSAGE_BODY = 20_000
EVENT_NAME = "team.updated"

Runner = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
Emitter = Callable[[str, dict[str, Any]], Awaitable[Any] | Any]

# Emitter failures must not break state transitions. Explicit tuple only: a bug
# that raises anything else still surfaces instead of being silently discarded.
_EMITTER_ERRORS = (RuntimeError, ValueError, TypeError, OSError)
# Runner failures translated into a failed task. Everything else propagates.
_RUNNER_ERRORS = (TimeoutError, OSError, RuntimeError, ValueError)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class TeamError(Exception):
    """Base team error carrying a stable machine code and HTTP status."""

    code = "team_error"
    status_code = 500

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        text = message or code or type(self).code
        super().__init__(text)
        self.message = text
        self.code = code or type(self).code
        self.status_code = status_code if status_code is not None else type(self).status_code


class TeamNotFoundError(TeamError):
    code = "team_not_found"
    status_code = 404


class TeamValidationError(TeamError):
    code = "team_validation_error"
    status_code = 400


class TeamConflictError(TeamError):
    code = "team_conflict"
    status_code = 409


class TeamCycleError(TeamError):
    code = "team_cycle"
    status_code = 409


class TeamCoordinator:
    """Team store facade plus validation, transitions and optional execution."""

    def __init__(
        self,
        store: TeamStore | None = None,
        runner: Runner | None = None,
        emitter: Emitter | None = None,
        mailbox: Any | None = None,
    ) -> None:
        self._store = store if store is not None else TeamStore()
        self._runner = runner
        self._emitter = emitter
        #: Optional live delivery seam: ``atlas.agent.mailbox.AgentMailbox``.
        #: The database row is the durable board log; a running member receives
        #: the same payload through its ``member@team_id`` mailbox.
        self._mailbox = mailbox
        #: Background executions started by ``dispatch_task``. ``run_task`` is
        #: synchronous to its caller; a dispatch is the async surface a team
        #: panel uses so the HTTP request does not hold a whole child run open.
        self._background: dict[tuple[str, str], asyncio.Task[Any]] = {}

    @property
    def store(self) -> TeamStore:
        """Backing store, exposed for read-only integrations."""
        return self._store

    @property
    def has_runner(self) -> bool:
        """Whether a real execution seam is installed."""
        return self._runner is not None

    def set_runner(self, runner: Runner | None) -> None:
        """Install or replace the async task execution seam used by ``run_task``."""
        self._runner = runner

    def set_emitter(self, emitter: Emitter | None) -> None:
        """Install or replace the event sink used by every state change."""
        self._emitter = emitter

    def set_mailbox(self, mailbox: Any | None) -> None:
        """Install or replace the live agent-mailbox delivery seam."""
        self._mailbox = mailbox

    # -- teams --

    def create_team(
        self,
        name: str,
        goal: str = "",
        workspace: str = "",
        members: Iterable[Any] = (),
        conversation_id: str = "",
        team_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip() if isinstance(name, str) else ""
        if not clean_name:
            raise TeamValidationError("team name is required", code="invalid_team_name")
        resolved_id = team_id or uuid.uuid4().hex[:12]
        if not isinstance(resolved_id, str) or not resolved_id.strip():
            raise TeamValidationError("team_id must be a non-empty string", code="invalid_team_id")
        now = _now()
        team = self._store.save_team({
            "team_id": resolved_id.strip(),
            "name": clean_name,
            "goal": str(goal or ""),
            "workspace": str(workspace or ""),
            "conversation_id": str(conversation_id or ""),
            "members": self._normalize_members(members),
            "created_at": now,
            "updated_at": now,
        })
        self._emit("team_created", team)
        return team

    def list_teams(self) -> list[dict[str, Any]]:
        return self._store.list_teams()

    # -- tasks --

    def upsert_task(
        self,
        team_id: str,
        title: str,
        description: str = "",
        owner: str | None = None,
        depends_on: Iterable[str] = (),
        task_id: str | None = None,
        status: str = "pending",
    ) -> dict[str, Any]:
        team = self._require_team(team_id)
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            raise TeamValidationError("task title is required", code="invalid_task_title")
        if status not in TASK_STATUSES:
            raise TeamValidationError(f"invalid task status: {status}", code="invalid_task_status")
        if owner is not None and (
            not isinstance(owner, str) or owner == "" or owner not in self._member_names(team)
        ):
            raise TeamValidationError(f"owner is not a team member: {owner}", code="invalid_owner")
        dependencies = self._normalize_dependencies(depends_on)
        resolved_id = task_id or uuid.uuid4().hex[:12]
        if not isinstance(resolved_id, str) or not resolved_id.strip():
            raise TeamValidationError("task_id must be a non-empty string", code="invalid_task_id")
        resolved_id = resolved_id.strip()
        existing = self._store.get_task(resolved_id)
        if existing is not None and existing["team_id"] != team_id:
            raise TeamValidationError(
                f"task_id belongs to another team: {resolved_id}", code="task_id_conflict"
            )
        if resolved_id in dependencies:
            raise TeamCycleError(
                f"task cannot depend on itself: {resolved_id}", code="task_cycle"
            )
        self._validate_dependencies(team_id, dependencies)
        self._assert_acyclic(team_id, resolved_id, dependencies)
        now = _now()
        task = self._store.upsert_task({
            "task_id": resolved_id,
            "team_id": team_id,
            "title": clean_title,
            "description": str(description or ""),
            "owner": owner,
            "status": status,
            "depends_on": dependencies,
            # Upsert keeps the original creation time and prior execution output;
            # only the editable fields above are replaced.
            "result": existing["result"] if existing is not None else None,
            "artifacts": existing["artifacts"] if existing is not None else [],
            "created_at": existing["created_at"] if existing is not None else now,
            "updated_at": now,
        })
        self._emit("task_upserted", team, task)
        return task

    def claim_task(self, team_id: str, task_id: str, owner: str) -> dict[str, Any]:
        """Claim one pending, unblocked task for ``owner``.

        Claiming is idempotent for the same owner: replaying it returns the
        already-claimed row instead of a conflict, so a retried tool call — or a
        dispatch after an explicit claim — cannot strand a task. A *different*
        owner is still a conflict, and the underlying store UPDATE remains the
        atomic authority, so two concurrent claims can never both win.

        ``depends_on`` gates execution, not only the status view: a task whose
        dependencies are not all completed raises ``task_blocked``.
        """
        team = self._require_team(team_id)
        if not isinstance(owner, str) or owner == "":
            raise TeamValidationError("owner is required", code="invalid_owner")
        if owner not in self._member_names(team):
            raise TeamValidationError(f"owner is not a team member: {owner}", code="invalid_owner")
        current = self._require_task(team_id, task_id)
        if current["status"] == "in_progress" and current["owner"] == owner:
            self._emit("task_claim_replayed", team, current)
            return current
        if current["status"] != "pending":
            raise TeamConflictError(
                f"task is not claimable: {task_id}", code="task_not_claimable"
            )
        self._assert_ready(team_id, current)
        task = self._store.claim_task(team_id, task_id, owner)
        if task is None:
            raise TeamConflictError(
                f"task is not claimable: {task_id}", code="task_not_claimable"
            )
        self._emit("task_claimed", team, task)
        return task

    def release_task(self, team_id: str, task_id: str) -> dict[str, Any]:
        """Return an in-progress claim to the board as unowned ``pending``.

        Used by cancel paths and by a member that cannot finish its task; the
        row keeps its dependencies, result and artifacts untouched.
        """
        team = self._require_team(team_id)
        task = self._require_task(team_id, task_id)
        if task["status"] != "in_progress":
            return task
        released = self._store.update_task(task_id, status="pending", owner=None)
        self._emit("task_released", team, released)
        return released

    def is_task_ready(self, team_id: str, task_id: str) -> bool:
        """Whether every dependency of ``task_id`` is completed in this team."""
        self._require_team(team_id)  # 404 before trusting a task row
        task = self._require_task(team_id, task_id)
        return not self._unmet_dependencies(team_id, task)

    def task_view(self, team_id: str, task_id: str) -> dict[str, Any]:
        """One task plus the runtime-derived readiness a panel needs."""
        task = self._require_task(team_id, task_id)
        unmet = self._unmet_dependencies(team_id, task)
        return {
            "team_id": team_id,
            "task": task,
            "ready": not unmet,
            "blocked_by": unmet,
            "claimable": task["status"] == "pending" and not unmet,
            "dispatched": (team_id, task_id) in self._background,
        }

    def complete_task(
        self,
        team_id: str,
        task_id: str,
        *,
        owner: str | None = None,
        result: Any = None,
        artifacts: Iterable[str] = (),
    ) -> dict[str, Any]:
        team = self._require_team(team_id)
        task = self._require_task(team_id, task_id)
        if task["status"] != "in_progress":
            raise TeamConflictError(
                f"task is not in progress: {task_id}", code="task_not_in_progress"
            )
        if owner is not None and task["owner"] != owner:
            raise TeamConflictError(
                f"task owner mismatch: {task_id}", code="task_owner_mismatch"
            )
        try:
            json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise TeamValidationError(
                "result must be JSON serializable", code="invalid_result"
            ) from exc
        updated = self._store.update_task(
            task_id,
            status="completed",
            result=result,
            artifacts=self._normalize_artifacts(artifacts),
        )
        self._emit("task_completed", team, updated)
        return updated

    def fail_task(
        self,
        team_id: str,
        task_id: str,
        *,
        owner: str | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        team = self._require_team(team_id)
        task = self._require_task(team_id, task_id)
        if task["status"] in {"completed", "failed"}:
            raise TeamConflictError(
                f"task is already terminal: {task_id}", code="task_terminal"
            )
        if owner is not None and task["owner"] != owner:
            raise TeamConflictError(
                f"task owner mismatch: {task_id}", code="task_owner_mismatch"
            )
        updated = self._store.update_task(
            task_id,
            status="failed",
            result={"error": "" if error is None else str(error)},
        )
        self._emit("task_failed", team, updated)
        return updated

    # -- messages --

    def send_message(
        self,
        team_id: str,
        from_member: str,
        *,
        to_member: str = "all",
        kind: str = "update",
        body: str = "",
    ) -> dict[str, Any]:
        team = self._require_team(team_id)
        names = self._member_names(team)
        if kind not in MESSAGE_KINDS:
            raise TeamValidationError(f"invalid message kind: {kind}", code="invalid_message_kind")
        text = body if isinstance(body, str) else ""
        if not text.strip():
            raise TeamValidationError("message body is required", code="invalid_message_body")
        if len(text) > MAX_MESSAGE_BODY:
            raise TeamValidationError(
                f"message body exceeds {MAX_MESSAGE_BODY} characters",
                code="message_body_too_long",
            )
        if not isinstance(from_member, str) or from_member not in names:
            raise TeamValidationError(
                f"sender is not a team member: {from_member}", code="invalid_sender"
            )
        recipient = "all" if to_member is None else to_member
        if recipient != "all" and (not isinstance(recipient, str) or recipient not in names):
            raise TeamValidationError(
                f"recipient is not a team member: {recipient}", code="invalid_recipient"
            )
        message = self._store.add_message({
            "message_id": uuid.uuid4().hex[:12],
            "team_id": team_id,
            "from_member": from_member,
            "to_member": recipient,
            "kind": kind,
            "body": text,
            "created_at": _now(),
        })
        self._deliver_live(team_id, names, from_member, recipient, text)
        self._emit("message_sent", team)
        return message

    def _deliver_live(
        self, team_id: str, names: tuple[str, ...], from_member: str,
        recipient: str, text: str,
    ) -> None:
        """Hand the durable row to a running member's AgentMailbox, if wired.

        ``AgentMailbox`` is the in-process wakeup path used by live subagents;
        the team store remains the durable board of record. A full queue or an
        absent receiver is not an error: the message is still on the board.

        Broadcast delivery order is *contractual*: ``names`` is the ascending
        member-name tuple from :meth:`_member_names`, so two identical boards
        deliver in the identical order on every run and every
        ``PYTHONHASHSEED``. It was a ``set`` before, which made the order (and
        therefore any test or client observing it) hash-dependent.
        """
        if self._mailbox is None:
            return
        targets = names if recipient == "all" else (recipient,)
        sender_address = f"{from_member}@{team_id}"
        for target in targets:
            try:
                self._mailbox.send_nowait(sender_address, f"{target}@{team_id}", text)
            except (ValueError, TypeError, AttributeError, RuntimeError, asyncio.QueueFull):
                continue

    # -- status --

    def status(self, team_id: str) -> dict[str, Any]:
        team = self._require_team(team_id)
        tasks = self._store.list_tasks(team_id)
        messages = self._store.list_messages(team_id, limit=50)
        counts = dict.fromkeys(sorted(TASK_STATUSES), 0)
        for task in tasks:
            status = task.get("status", "")
            counts[status] = counts.get(status, 0) + 1
        completed_ids = {
            task["task_id"] for task in tasks if task.get("status") == "completed"
        }
        pending = [task for task in tasks if task.get("status") == "pending"]
        blocked_tasks = [
            task for task in pending
            if not set(task.get("depends_on") or ()) <= completed_ids
        ]
        blocked_ids = {task["task_id"] for task in blocked_tasks}
        return {
            "team": team,
            "tasks": tasks,
            "messages": messages,
            "counts": counts,
            "blocked": [task["task_id"] for task in blocked_tasks],
            "blocked_tasks": blocked_tasks,
            # Ready = pending and every dependency completed, in the store's
            # deterministic (created_at, task_id) order.
            "ready": [task["task_id"] for task in pending
                      if task["task_id"] not in blocked_ids],
            "dispatched": sorted(key[1] for key in self._background),
            "runner_wired": self._runner is not None,
        }

    # -- execution --

    def dispatch_task(self, team_id: str, task_id: str, owner: str) -> dict[str, Any]:
        """Claim and run a task in the background; the board stays authoritative.

        The returned mapping is the immediate acknowledgement. Progress,
        completion and failure are announced as ``team.updated`` frames, and
        ``status()`` reports the task ids still dispatched. Dispatch is refused
        when no runner is installed so a board row never sits claimed forever
        waiting for an executor that does not exist, and when the task's
        dependencies are incomplete so a blocked task cannot be run out of
        order.
        """
        self._require_team(team_id)
        task = self._require_task(team_id, task_id)
        if self._runner is None:
            raise TeamConflictError("team runner is not configured", code="runner_not_configured")
        if not isinstance(owner, str) or not owner.strip():
            raise TeamValidationError("owner is required", code="invalid_owner")
        key = (team_id, task_id)
        existing = self._background.get(key)
        if existing is not None and not existing.done():
            raise TeamConflictError(
                f"task is already dispatched: {task_id}", code="task_already_dispatched",
            )
        if task["status"] == "pending":
            self._assert_ready(team_id, task)
        elif not (task["status"] == "in_progress" and task["owner"] == owner.strip()):
            raise TeamConflictError(
                f"task is not dispatchable: {task_id}", code="task_not_claimable"
            )
        background = asyncio.create_task(
            self.run_task(team_id, task_id, owner),
            name=f"team-task:{team_id}:{task_id}",
        )
        self._background[key] = background

        def settled(done: asyncio.Task[Any]) -> None:
            self._background.pop(key, None)
            if not done.cancelled():
                done.exception()

        background.add_done_callback(settled)
        return {"status": "dispatched", "team_id": team_id, "task_id": task_id, "owner": owner}

    def dispatch_next_ready(self, team_id: str, owner: str) -> dict[str, Any]:
        """Dispatch the oldest ready pending task to ``owner``.

        Ready tasks are taken in the store's ``(created_at, task_id)`` order, so
        two identical boards always dispatch the same task first — no dict,
        file-system or hash order can influence which one runs.
        """
        team = self._require_team(team_id)
        if not isinstance(owner, str) or not owner.strip():
            raise TeamValidationError("owner is required", code="invalid_owner")
        if owner.strip() not in self._member_names(team):
            raise TeamValidationError(f"owner is not a team member: {owner}", code="invalid_owner")
        for task in self._store.list_tasks(team_id):
            if task.get("status") != "pending":
                continue
            if self._unmet_dependencies(team_id, task):
                continue
            if (team_id, task["task_id"]) in self._background:
                continue
            return self.dispatch_task(team_id, task["task_id"], owner.strip())
        raise TeamConflictError("no ready task to dispatch", code="no_ready_task")

    async def cancel_task(self, team_id: str, task_id: str) -> dict[str, Any]:
        """Cancel a dispatched run and return its claim to the board.

        The task becomes unowned ``pending`` again so another member (or a
        later dispatch) can take it instead of the row sitting claimed forever.
        A task with no live dispatch is left alone, so the call is idempotent.
        """
        self._require_team(team_id)  # 404 before any dispatch bookkeeping
        running = self._background.pop((team_id, task_id), None)
        cancelled = False
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            cancelled = True
        # Re-read after the cancel settled: ``run_task`` may have completed or
        # failed the row between the dispatch lookup and the cancellation.
        task = self._require_task(team_id, task_id)
        if task["status"] == "in_progress":
            task = self.release_task(team_id, task_id)
        return {
            "status": "cancelled" if cancelled else "idle",
            "team_id": team_id,
            "task_id": task_id,
            "task": task,
        }

    async def wait_background(self, timeout: float | None = None) -> int:
        """Await outstanding dispatched runs; returns how many were awaited."""
        tasks = [task for task in self._background.values() if not task.done()]
        if tasks:
            # ``asyncio.wait`` never cancels the children on timeout, unlike
            # ``wait_for(gather(...))``; a slow run stays dispatch-tracked.
            await asyncio.wait(tasks, timeout=timeout)
        return len(tasks)

    async def cancel_background(self) -> int:
        """Cancel and await every dispatched task; called on app shutdown."""
        tasks = [task for task in self._background.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background.clear()
        return len(tasks)

    async def run_task(self, team_id: str, task_id: str, owner: str) -> dict[str, Any]:
        team = self._require_team(team_id)
        claimed = self.claim_task(team_id, task_id, owner)
        if self._runner is None:
            snapshot = self.status(team_id)
            snapshot["task"] = claimed
            snapshot["task_status"] = claimed["status"]
            snapshot["status"] = "error"
            snapshot["error"] = "runner_not_configured"
            return snapshot
        try:
            outcome = self._runner(team, claimed)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except _RUNNER_ERRORS as exc:
            return self.fail_task(team_id, task_id, owner=owner, error=str(exc))
        if not isinstance(outcome, dict):
            return self.fail_task(
                team_id, task_id, owner=owner, error="runner returned a non-dict result"
            )
        return self.complete_task(
            team_id,
            task_id,
            owner=owner,
            result=outcome.get("result"),
            artifacts=outcome.get("artifacts") or (),
        )

    # -- internals --

    def _emit(self, action: str, team: dict[str, Any], task: dict[str, Any] | None = None) -> None:
        if self._emitter is None:
            return
        payload = {
            "team_id": str(team.get("team_id") or ""),
            "conversation_id": str(team.get("conversation_id") or ""),
            "team_status": str(team.get("status") or "active"),
            "task_id": str(task.get("task_id") or "") if task else "",
            "task_status": str(task.get("status") or "") if task else "",
            "action": action,
        }
        try:
            outcome = self._emitter(EVENT_NAME, payload)
        except _EMITTER_ERRORS:
            return
        if inspect.isawaitable(outcome):
            self._drain_awaitable(outcome)

    def _drain_awaitable(self, outcome: Awaitable[Any]) -> None:
        async def consume() -> None:
            try:
                await outcome
            except _EMITTER_ERRORS:
                return

        def run() -> None:
            asyncio.run(consume())

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(consume())
            return
        # A sync coordinator method cannot re-enter the caller's loop. Running the
        # emitter to completion on a helper thread means the callback has fired
        # before the state-changing method returns, matching the sync case.
        worker = threading.Thread(target=run)
        worker.start()
        worker.join()

    @staticmethod
    def _member_names(team: dict[str, Any]) -> tuple[str, ...]:
        """Member names in ascending order — the contractual delivery order.

        Returns a tuple, never a set: every consumer must iterate the same
        sequence on every run so broadcast delivery does not vary with
        ``PYTHONHASHSEED`` or with the member order stored on disk.
        """
        names = {
            str(member.get("name") or "")
            for member in team.get("members") or ()
            if isinstance(member, dict)
        }
        names.discard("")
        return tuple(sorted(names))

    @staticmethod
    def _normalize_members(members: Iterable[Any]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for member in members:
            if isinstance(member, str):
                name, role, extra = member.strip(), "", {}
            elif isinstance(member, dict):
                name = str(member.get("name") or "").strip()
                role = str(member.get("role") or "")
                extra = {
                    key: value
                    for key, value in member.items()
                    if key not in {"name", "role"}
                }
            else:
                raise TeamValidationError(
                    f"member must be a name or object: {member!r}", code="invalid_member"
                )
            if not name:
                raise TeamValidationError("member name is required", code="invalid_member")
            if name in seen:
                raise TeamValidationError(f"duplicate member: {name}", code="duplicate_member")
            seen.add(name)
            normalized.append({"name": name, "role": role, **extra})
        return normalized

    @staticmethod
    def _normalize_dependencies(depends_on: Iterable[str] | None) -> list[str]:
        if depends_on is None:
            return []
        items = [depends_on] if isinstance(depends_on, str) else list(depends_on)
        dependencies: list[str] = []
        for dependency in items:
            if not isinstance(dependency, str) or not dependency.strip():
                raise TeamValidationError(
                    f"dependency must be a task id: {dependency!r}", code="invalid_dependency"
                )
            clean = dependency.strip()
            if clean not in dependencies:
                dependencies.append(clean)
        return dependencies

    @staticmethod
    def _normalize_artifacts(artifacts: Iterable[str] | None) -> list[str]:
        if artifacts is None:
            return []
        items = [artifacts] if isinstance(artifacts, str) else list(artifacts)
        normalized: list[str] = []
        for artifact in items:
            if not isinstance(artifact, str):
                raise TeamValidationError(
                    f"artifact must be a path string: {artifact!r}", code="invalid_artifact"
                )
            normalized.append(artifact)
        return normalized

    def _validate_dependencies(self, team_id: str, dependencies: Iterable[str]) -> None:
        for dependency in dependencies:
            task = self._store.get_task(dependency)
            if task is None or task["team_id"] != team_id:
                raise TeamValidationError(
                    f"dependency not found in team: {dependency}", code="unknown_dependency"
                )

    def _unmet_dependencies(self, team_id: str, task: dict[str, Any]) -> list[str]:
        """Dependencies of ``task`` that are not completed in ``team_id``.

        Deterministic: the task row stores its dependency ids in declaration
        order, so the reported list is stable and matches what a panel shows.
        """
        unmet: list[str] = []
        for dependency in task.get("depends_on") or ():
            row = self._store.get_task(str(dependency))
            if row is None or row["team_id"] != team_id or row.get("status") != "completed":
                unmet.append(str(dependency))
        return unmet

    def _assert_ready(self, team_id: str, task: dict[str, Any]) -> None:
        """Refuse to start work whose prerequisites are not done."""
        unmet = self._unmet_dependencies(team_id, task)
        if unmet:
            raise TeamConflictError(
                "task dependencies are not complete: " + ", ".join(unmet),
                code="task_blocked",
            )

    def _assert_acyclic(
        self, team_id: str, task_id: str, depends_on: Iterable[str]
    ) -> None:
        graph: dict[str, list[str]] = {
            task["task_id"]: list(task.get("depends_on") or ())
            for task in self._store.list_tasks(team_id)
        }
        graph[task_id] = list(depends_on)
        visiting: set[str] = set()
        visited: set[str] = set()

        def walk(node: str) -> None:
            if node in visited:
                return
            if node in visiting:
                raise TeamCycleError(
                    f"dependency cycle detected at task: {node}", code="task_cycle"
                )
            visiting.add(node)
            for dependency in graph.get(node, ()):
                walk(dependency)
            visiting.discard(node)
            visited.add(node)

        for node in graph:
            walk(node)

    def _require_team(self, team_id: str) -> dict[str, Any]:
        team = self._store.get_team(team_id)
        if team is None:
            raise TeamNotFoundError(f"team not found: {team_id}")
        return team

    def _require_task(self, team_id: str, task_id: str) -> dict[str, Any]:
        task = self._store.get_task(task_id)
        if task is None or task["team_id"] != team_id:
            raise TeamNotFoundError(f"task not found: {task_id}", code="task_not_found")
        return task


_coordinator: TeamCoordinator | None = None


def get_coordinator() -> TeamCoordinator:
    """Return the process-wide coordinator, creating the default lazily."""
    global _coordinator
    if _coordinator is None:
        _coordinator = TeamCoordinator()
    return _coordinator


def set_coordinator(coordinator: TeamCoordinator | None) -> None:
    """Install (or clear, with ``None``) the process-wide coordinator."""
    global _coordinator
    _coordinator = coordinator


def reset_coordinator() -> None:
    """Drop the singleton so the next ``get_coordinator`` builds a fresh one."""
    global _coordinator
    _coordinator = None
