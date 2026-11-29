"""Goal execution cycle: execute → judge → continue (Wave 8 / W8-3).

Before this module the "run the goal, ask a judge whether it is done, otherwise
continue with the next concrete step" loop lived inside
``atlas.api.run_drive._run_scheduled_goal`` and was reachable only through the
legacy APScheduler callback.  This module is the production implementation of
that loop, owned by :mod:`atlas.automation`, so a timed tick and a manual
``run_now`` share one code path:

* :class:`ScheduleEngine` routes goal payloads to a ``goal_dispatch`` callable
  (:meth:`ScheduleEngine.set_goal_dispatch`).
* The production wiring gives it a :class:`GoalCycleRunner` built from the
  orchestrator turn seam and :func:`build_model_judge`.
* Tests inject a real subprocess turn runner and a scripted judge, or a fake
  goal-state API, and never touch a model.

The loop mirrors the old driver's semantics exactly:

1. record ``goal.triggered``;
2. reload the persisted goal state before every turn — a pause, clear or
   replacement wins over an in-flight response;
3. execute one turn; an execution failure records ``execution.error`` and
   pauses the goal;
4. reload state again, discard the response if the objective was replaced;
5. evaluate with the injected judge, record ``goal.evaluated`` (plus
   ``goal.planning_turn`` when the plan gate opens a planning round);
6. stop on ``blocked`` or ``should_continue == False``; otherwise continue with
   ``continuation_prompt``.

The judge is a plain callable ``(goal, response, state) -> (verdict, reason)``
where ``state`` is the :class:`atlas.engine.goals.GoalState` passed by
``GoalManager.evaluate_after_turn``.  ``build_model_judge`` adapts the routed
model API; ``None`` means "no judge wired" and the goal layer reports
``judge_unavailable`` instead of continuing blindly.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_MAX_GOAL_TURNS",
    "GOAL_ACTION",
    "GOAL_ACTION_PREFIX",
    "GOAL_SESSION_PREFIX",
    "MAX_PROMPT_CHARS",
    "EvidenceProvider",
    "GoalCycleError",
    "GoalCycleRunner",
    "GoalStateApi",
    "GoalTurnRequest",
    "GoalTurnNotReadyError",
    "SessionSyncGoalApi",
    "TurnRunner",
    "build_model_judge",
    "collect_goal_evidence",
    "goal_session_id",
    "goal_task_id_from_action",
    "is_goal_action",
]

#: Frozen API spelling for a goal row's ``action``.
GOAL_ACTION = "goal"
#: Internal ``agent:<...>`` spelling so the engine validates the action like any
#: other agent action while the HTTP layer keeps ``action="goal"``.
GOAL_ACTION_PREFIX = "agent:__atlas_goal__:"
#: Session id prefix for a scheduled goal; ``run_drive._goal_session_id`` and the
#: goal router must keep using this exact shape.
GOAL_SESSION_PREFIX = "scheduled-goal-"

#: Safety cap for one cycle.  The persisted goal budget
#: (``GoalState.max_turns``) normally stops earlier; this only prevents a
#: misbehaving judge that always returns "continue" from never returning.
DEFAULT_MAX_GOAL_TURNS = 50

Judge = Callable[[str, str, Any], "tuple[str, str]"]
TurnRunner = Callable[["GoalTurnRequest"], Awaitable[str]]


class GoalCycleError(RuntimeError):
    """A goal cycle was requested for something that is not a goal row."""


class GoalTurnNotReadyError(RuntimeError):
    """The turn seam is not ready (for example before deferred startup).

    Raising this from a turn runner is the retryable failure: the cycle records
    ``execution.deferred``, leaves the goal ``active`` (never pauses it) and
    returns ``ok=False`` so the ScheduleEngine applies its bounded failure
    backoff and retries the occurrence.
    """


def goal_session_id(task_id: str) -> str:
    """Conversation id shared by the goal state and the scheduled turn."""
    return f"{GOAL_SESSION_PREFIX}{str(task_id or '').strip()}"


def is_goal_action(action: Any) -> bool:
    text = str(action or "").strip()
    return text == GOAL_ACTION or text.startswith(GOAL_ACTION_PREFIX)


def goal_task_id_from_action(action: Any) -> str | None:
    text = str(action or "").strip()
    if text.startswith(GOAL_ACTION_PREFIX):
        return text[len(GOAL_ACTION_PREFIX) :].strip() or None
    return None


@dataclass(frozen=True)
class GoalTurnRequest:
    """Everything a turn runner needs; no engine or server globals."""

    task_id: str
    session_id: str
    run_id: str
    prompt: str
    objective: str
    turn: int
    trigger: str = "timed"
    payload: Mapping[str, Any] = field(default_factory=dict)


class GoalStateApi(Protocol):
    """The goal-state operations the cycle needs (``session_sync`` by default)."""

    @property
    def home(self) -> Path: ...

    def goal_state(self, session_id: str) -> dict[str, Any] | None: ...

    def evaluate(
        self, session_id: str, response: str, judge: Judge | None
    ) -> dict[str, Any]: ...

    def mutate(self, session_id: str, action: str, reason: str = "") -> dict[str, Any] | None: ...

    def record(
        self,
        session_id: str,
        event: str,
        data: Mapping[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]: ...


class SessionSyncGoalApi:
    """Production adapter over :mod:`atlas.engine.session_sync`.

    Imports are lazy so importing :mod:`atlas.automation.goal_judge` never
    touches Atlas configuration or opens the session database.
    """

    def __init__(self, home: str | Path | None = None) -> None:
        self._home = Path(home) if home is not None else None

    @property
    def home(self) -> Path:
        if self._home is not None:
            return self._home
        from atlas.config import DATA_ROOT

        return DATA_ROOT / "engine"

    def goal_state(self, session_id: str) -> dict[str, Any] | None:
        from atlas.engine.session_sync import goal_state

        return goal_state(self.home, session_id)

    def evaluate(
        self, session_id: str, response: str, judge: Judge | None
    ) -> dict[str, Any]:
        from atlas.engine.session_sync import evaluate_goal_after_turn

        return evaluate_goal_after_turn(self.home, session_id, response, judge)

    def mutate(self, session_id: str, action: str, reason: str = "") -> dict[str, Any] | None:
        from atlas.engine.session_sync import mutate_goal

        return mutate_goal(self.home, session_id, action, reason)

    def record(
        self,
        session_id: str,
        event: str,
        data: Mapping[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        from atlas.engine.session_sync import record_goal_event

        return record_goal_event(self.home, session_id, event, dict(data or {}), run_id)


#: Character budgets for the goal-judge prompt.  They are deliberately explicit
#: so a long session, a verbose tool result or a hostile transcript cannot blow
#: up the judge request; together they also give ``MAX_PROMPT_CHARS`` a hard
#: ceiling that tests assert against.
MAX_GOAL_CHARS = 4_000
MAX_CONTRACT_CHARS = 4_000
MAX_GOAL_STATE_CHARS = 2_000
MAX_EVIDENCE_CHARS = 24_000
MAX_LATEST_TURN_CHARS = 10_000
MAX_PROMPT_CHARS = 48_000
MAX_EVIDENCE_MESSAGE_CHARS = 1_200
MAX_EVIDENCE_TOOL_CHARS = 800

#: An evidence provider gets ``(session_id, goal_state, latest_response)`` and
#: returns a bounded, human-readable evidence block.  Keeping this injectable
#: lets tests prove earlier-turn evidence changes the verdict without a model,
#: and lets the production wiring choose where the session transcript lives.
EvidenceProvider = Callable[[str, Any, str], str]

_FILE_MUTATION_MARKERS = (
    "write", "edit", "create", "delete", "remove", "move", "rename", "patch", "apply",
)
_FILE_ARGUMENT_KEYS = ("path", "file_path", "filepath", "filename", "file", "target")


def _content_text(value: Any) -> str:
    """Plain text a stored message contributes, ignoring attachment payloads."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for block in value:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n".join(parts)


def _tool_calls_summary(value: Any) -> str:
    """Compact ``name(arguments)`` list from a stored assistant tool-call array."""
    if not isinstance(value, list):
        return ""
    entries: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(function.get("name") or item.get("name") or "").strip()
        arguments = function.get("arguments", item.get("arguments"))
        if isinstance(arguments, (dict, list)):
            arguments = json.dumps(arguments, ensure_ascii=False, default=str)
        text = str(arguments or "").strip()
        entries.append(f"{name or '?'}({text[:400]})")
    return ", ".join(entries)


def _tool_call_file_targets(value: Any) -> list[str]:
    """File paths named by mutating tool calls; this is the transcript-level
    record of file changes available to the judge."""
    if not isinstance(value, list):
        return []
    found: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        function = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(function.get("name") or item.get("name") or "").strip()
        if not any(marker in name.lower() for marker in _FILE_MUTATION_MARKERS):
            continue
        arguments = function.get("arguments", item.get("arguments"))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (TypeError, ValueError):
                arguments = {}
        if not isinstance(arguments, dict):
            continue
        for key in _FILE_ARGUMENT_KEYS:
            candidate = arguments.get(key)
            if isinstance(candidate, str) and candidate.strip():
                found.append(candidate.strip()[:300])
            elif isinstance(candidate, list):
                found.extend(
                    str(entry)[:300]
                    for entry in candidate
                    if isinstance(entry, str) and entry.strip()
                )
    return found


def _clip_middle(text: str, limit: int) -> str:
    """Clip *text* to *limit* characters, keeping its beginning and its end.

    The beginning carries the earliest goal turns and the end carries the most
    recent ones, so neither side of the multi-turn evidence is lost when the
    transcript exceeds the prompt budget.
    """
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 96:
        return text[:limit]
    marker = "\n…(evidence truncated)…\n"
    head = int(limit * 0.6)
    tail = max(0, limit - head - len(marker))
    return text[:head] + marker + text[-tail:] if tail else text[:limit]


def _goal_state_summary(state: Any) -> str:
    """Bounded snapshot of the persisted goal state, including milestone progress."""
    lines: list[str] = []
    status = str(getattr(state, "status", "") or "")
    if status:
        lines.append(f"status: {status}")
    turns_used = getattr(state, "turns_used", None)
    max_turns = getattr(state, "max_turns", None)
    if isinstance(turns_used, int) and isinstance(max_turns, int):
        lines.append(f"rounds: {turns_used}/{max_turns}")
    subgoals = getattr(state, "subgoals", None)
    if isinstance(subgoals, list) and subgoals:
        completed = getattr(state, "completed_subgoals", None)
        done = {int(item) for item in completed or [] if str(item).isdigit()}
        for index, text in enumerate(subgoals, 1):
            lines.append(f"- [{'x' if index in done else ' '}] {index}. {str(text)[:300]}")
    return "\n".join(lines)


def collect_goal_evidence(
    home: str | Path,
    session_id: str,
    *,
    response: str = "",
    max_chars: int = MAX_EVIDENCE_CHARS,
) -> str:
    """Read the session transcript into a bounded multi-turn evidence block.

    The block deliberately covers everything the judge may need to verify the
    goal beyond the current answer: every prior user/assistant turn, tool calls
    with their arguments, tool results, files named by mutating tools, and any
    ``changed_files`` metadata recorded on a row.  Only the final assistant row
    that merely repeats *response* is skipped because the prompt carries the
    latest turn separately.
    """
    from atlas.engine.session_sync import read_session_all_messages

    messages = read_session_all_messages(home, session_id)
    if not messages:
        return ""
    last_assistant_index = -1
    for index, message in enumerate(messages):
        if isinstance(message, dict) and message.get("role") == "assistant":
            last_assistant_index = index
    lines: list[str] = []
    touched_files: list[str] = []
    turn = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        text = _content_text(message.get("content"))
        if role == "user":
            turn += 1
            lines.append(f"[turn {turn} user]\n{text[:MAX_EVIDENCE_MESSAGE_CHARS]}")
            continue
        if role == "assistant":
            if index == last_assistant_index and response and text.strip() == response.strip():
                continue
            block = [f"[turn {turn or 1} assistant]\n{text[:MAX_EVIDENCE_MESSAGE_CHARS]}"]
            tool_calls = metadata.get("tool_calls")
            summary = _tool_calls_summary(tool_calls)
            if summary:
                block.append(f"tool calls: {summary[:MAX_EVIDENCE_TOOL_CHARS]}")
            touched_files.extend(_tool_call_file_targets(tool_calls))
            lines.append("\n".join(block))
            continue
        if role == "tool":
            name = str(
                metadata.get("tool_name") or metadata.get("name")
                or message.get("name") or "tool"
            )
            call_id = str(metadata.get("tool_call_id") or message.get("tool_call_id") or "")
            header = f"[tool result: {name}" + (f" {call_id}" if call_id else "") + "]"
            lines.append(f"{header}\n{text[:MAX_EVIDENCE_TOOL_CHARS]}")
            continue
        if role == "system":
            changed = metadata.get("changed_files")
            if isinstance(changed, list):
                touched_files.extend(
                    str(item) for item in changed if isinstance(item, str) and item.strip()
                )
    if touched_files:
        unique_files = list(dict.fromkeys(touched_files))
        lines.append(
            "files touched by tools:\n"
            + "\n".join(f"- {item}" for item in unique_files[:80])
        )
    return _clip_middle("\n\n".join(lines), max_chars)


def _default_evidence_provider(session_id: str, state: Any, response: str) -> str:
    """Production evidence reader: the goal session's canonical transcript."""
    try:
        home = getattr(state, "goal_home", None)
        if home is None:
            from atlas.config import DATA_ROOT

            home = Path(DATA_ROOT) / "engine"
        return collect_goal_evidence(home, session_id, response=response)
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        log.warning("goal.judge_evidence_unavailable", session_id=session_id, exc_info=True)
        return ""


def _build_judge_prompt(
    goal: str, contract: str, goal_state: str, evidence: str, response: str,
) -> str:
    instruction = (
        "Determine whether the user's goal is fully complete using the complete multi-turn "
        "evidence, the persisted goal state and the completion contract. Evidence includes "
        "prior user and assistant turns, tool calls and their results, files touched by tools, "
        "and task/turn outputs; do not judge from the latest reply alone. Return one JSON "
        "object with keys verdict (done, continue, or blocked) and reason. Use done only when "
        "the requested outcome is demonstrably achieved; use blocked only for a real blocker; "
        "otherwise continue."
    )
    head = (
        f"{instruction}\n\nGOAL:\n{goal[:MAX_GOAL_CHARS]}"
        f"\n\nCONTRACT:\n{contract[:MAX_CONTRACT_CHARS]}"
        f"\n\nGOAL STATE:\n{goal_state[:MAX_GOAL_STATE_CHARS]}"
        "\n\nTURN EVIDENCE (chronological; prior turns, tool calls/results, files touched):\n"
    )
    tail = f"\n\nLATEST TURN:\n{response[-MAX_LATEST_TURN_CHARS:]}"
    evidence_budget = MAX_PROMPT_CHARS - len(head) - len(tail)
    evidence_text = _clip_middle(
        evidence or "(no prior-turn evidence available)", max(512, evidence_budget),
    )
    prompt = head + evidence_text + tail
    if len(prompt) > MAX_PROMPT_CHARS:
        # Last-resort hard ceiling; the explicit budgets above normally prevent
        # this branch, but a future edit must not silently exceed the contract.
        prompt = prompt[:MAX_PROMPT_CHARS]
    return prompt


def build_model_judge(
    model_manager: Any, *, evidence_provider: EvidenceProvider | None = None,
) -> Judge | None:
    """Conservative goal judge backed by the routed Atlas model API.

    Returns ``None`` when no model manager/route is wired; the goal layer then
    reports ``judge_unavailable`` instead of failing with an AttributeError.
    The returned callable blocks on the model call, so it must be invoked from a
    worker thread (``GoalCycleRunner`` runs ``evaluate`` in
    :func:`asyncio.to_thread` exactly like the old driver did).

    ``evidence_provider`` supplies the multi-turn evidence block.  It defaults
    to reading the session transcript below ``DATA_ROOT/engine``; tests inject
    a scripted provider.  The judge only attempts a transcript read when the
    goal state carries a ``session_id`` (``GoalManager`` attaches it), so a
    stand-alone state object keeps the previous latest-turn behavior.
    """
    if model_manager is None or getattr(model_manager, "model_router", None) is None:
        return None
    provider = evidence_provider or _default_evidence_provider

    def judge(goal: str, response: str, state: Any) -> tuple[str, str]:
        contract = state.contract.render_block() if state.has_contract() else (
            "(no completion contract)"
        )
        evidence = ""
        session_id = str(getattr(state, "session_id", "") or "")
        if session_id:
            try:
                evidence = str(provider(session_id, state, response) or "")
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                log.warning("goal.judge_evidence_read_failed", session_id=session_id, exc_info=True)
        prompt = _build_judge_prompt(
            goal, contract, _goal_state_summary(state), evidence, response,
        )
        result = asyncio.run(
            model_manager.model_router.complete_for(
                model_manager.current_model,
                "goal_judge",
                [{"role": "user", "content": prompt}],
                max_tokens=300,
            )
        )
        text = str(result.text or "")
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return "continue", "Goal judge returned no valid JSON verdict."
        try:
            verdict_data = json.loads(text[start : end + 1])
        except (TypeError, ValueError):
            return "continue", "Goal judge returned malformed JSON."
        verdict = str(verdict_data.get("verdict") or "").strip().lower()
        if verdict not in {"done", "continue", "blocked"}:
            return "continue", "Goal judge returned an unknown verdict."
        return verdict, str(verdict_data.get("reason") or "")[:1000]

    return judge


class GoalCycleRunner:
    """Drive one goal row to completion, a blocker, or the round budget.

    ``turn_runner`` executes a single agent turn and returns the assistant text.
    ``judge`` is the completion judge (``None`` keeps the goal active without
    continuing).  ``goal_api`` defaults to :class:`SessionSyncGoalApi`; tests
    inject an in-memory implementation so the cycle is hermetic.
    """

    def __init__(
        self,
        *,
        turn_runner: TurnRunner | None = None,
        judge: Judge | None = None,
        goal_api: GoalStateApi | None = None,
        max_turns: int = DEFAULT_MAX_GOAL_TURNS,
        record_events: bool = True,
    ) -> None:
        if max_turns < 1:
            raise ValueError("max_turns must be >= 1")
        self._turn_runner = turn_runner
        self._judge = judge
        self._goal_api = goal_api if goal_api is not None else SessionSyncGoalApi()
        self._max_turns = int(max_turns)
        self._record_events = bool(record_events)

    @property
    def goal_api(self) -> GoalStateApi:
        return self._goal_api

    def set_turn_runner(self, runner: TurnRunner | None) -> None:
        self._turn_runner = runner

    def set_judge(self, judge: Judge | None) -> None:
        self._judge = judge

    async def __call__(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Dispatch a schedule payload; the engine treats this like a turn."""
        action = payload.get("action")
        if not is_goal_action(action):
            raise GoalCycleError(f"payload action is not a goal row: {action!r}")
        task_id = str(payload.get("task_id") or "").strip()
        if not task_id:
            raise GoalCycleError("goal payload is missing task_id")
        # The goal state and the agent conversation are one session, exactly like
        # run_drive._goal_session_id: a schedule row's optional session_id must
        # not move the goal's persisted state to a different conversation.
        session_id = goal_session_id(task_id)
        run_id = str(payload.get("run_id") or "").strip()
        trigger = str(payload.get("trigger") or payload.get("reason") or "timed")
        return await self.run(
            task_id=task_id,
            session_id=session_id,
            run_id=run_id or None,
            trigger=trigger,
            payload=payload,
        )

    async def run(
        self,
        *,
        task_id: str,
        session_id: str | None = None,
        run_id: str | None = None,
        trigger: str = "timed",
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute the full goal loop for *task_id* and return a result mapping.

        The result is consumed by the engine's ``_failure_summary``: ``ok`` is
        ``False`` only when the turn itself failed, so a blocked or paused goal
        is a successful schedule run rather than an infrastructure error.
        """
        if self._turn_runner is None:
            raise GoalCycleError("goal cycle has no turn runner wired")
        session = session_id or goal_session_id(task_id)
        run_tag = run_id or ""
        state = await asyncio.to_thread(self._goal_api.goal_state, session)
        if self._record_events:
            await asyncio.to_thread(
                self._goal_api.record, session, "goal.triggered",
                {"task_id": task_id, "trigger": trigger}, run_tag or None,
            )
        if state is None:
            return self._result(
                task_id, session, run_tag, ok=True, skipped="goal_missing", turns=0,
            )
        if str(state.get("status") or "") != "active":
            return self._result(
                task_id, session, run_tag, ok=True, skipped="goal_not_active", turns=0,
                status=str(state.get("status") or ""),
            )
        objective = str(state.get("goal") or "").strip()
        if not objective:
            return self._result(
                task_id, session, run_tag, ok=True, skipped="goal_empty", turns=0,
            )

        active_objective = ""
        prompt = ""
        turns = 0
        last_text = ""
        last_decision: dict[str, Any] = {}
        while turns < self._max_turns:
            if objective != active_objective:
                active_objective = objective
                prompt = objective
            request = GoalTurnRequest(
                task_id=task_id,
                session_id=session,
                run_id=run_tag,
                prompt=prompt or objective,
                objective=objective,
                turn=turns + 1,
                trigger=trigger,
                payload=dict(payload or {}),
            )
            try:
                text = await self._turn_runner(request)
            except asyncio.CancelledError:
                raise
            except GoalTurnNotReadyError as exc:
                detail = f"goal turn unavailable: {exc}"[:500]
                log.warning("goal.turn_deferred task_id=%s: %s", task_id, detail)
                if self._record_events:
                    await asyncio.to_thread(
                        self._goal_api.record, session, "execution.deferred",
                        {"detail": detail}, run_tag or None,
                    )
                return self._result(
                    task_id, session, run_tag, ok=False, turns=turns, error=detail,
                    status="active", verdict="turn_unavailable",
                )
            except (OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError, ImportError, AssertionError, ExceptionGroup) as exc:
                # the goal record carries the failure
                detail = f"Goal execution raised {type(exc).__name__}: {exc}"[:500]
                log.warning("goal.execution_failed", task_id=task_id, error=detail)
                if self._record_events:
                    await asyncio.to_thread(
                        self._goal_api.record, session, "execution.error",
                        {"detail": detail}, run_tag or None,
                    )
                await asyncio.to_thread(self._goal_api.mutate, session, "pause", detail)
                return self._result(
                    task_id, session, run_tag, ok=False, turns=turns,
                    error=detail, status="paused", verdict="execution_error",
                )
            turns += 1
            last_text = str(text or "")

            current = await asyncio.to_thread(self._goal_api.goal_state, session)
            if current is None or str(current.get("status") or "") != "active":
                return self._result(
                    task_id, session, run_tag, ok=True, text=last_text, turns=turns,
                    verdict="inactive", status=str((current or {}).get("status") or "cleared"),
                )
            replacement = str(current.get("goal") or "").strip()
            if replacement != objective:
                # The objective was replaced while the model was running; the
                # response belongs to the old goal and must not be evaluated.
                if not replacement:
                    return self._result(
                        task_id, session, run_tag, ok=True, turns=turns,
                        skipped="goal_empty", verdict="replaced", status="active",
                    )
                objective = replacement
                continue

            decision = await asyncio.to_thread(
                self._goal_api.evaluate, session, last_text, self._judge
            )
            last_decision = dict(decision or {})
            # Keep the verifier's complete, bounded decision available to the
            # caller while deriving continuation from the persisted status.
            # A stale/malformed `should_continue=True` must never restart a
            # goal that the manager has already marked done or paused.
            reported_verdict = str(last_decision.get("verdict") or "")
            reported_status = str(last_decision.get("status") or "")
            effective_continue = bool(last_decision.get("should_continue")) and reported_status == "active"
            effective_verdict = reported_verdict
            if reported_status == "done":
                effective_verdict = "done"
            elif reported_status == "paused" and reported_verdict not in {"blocked", "budget_exhausted"}:
                effective_verdict = "paused"
            verification = {
                "verdict": effective_verdict,
                "judge_verdict": reported_verdict,
                "reason": str(last_decision.get("reason") or "")[:1000],
                "status": reported_status,
                "should_continue": effective_continue,
            }
            if self._record_events:
                await asyncio.to_thread(
                    self._goal_api.record, session, "goal.evaluated",
                    {
                        **verification,
                        "planning_turn": bool(last_decision.get("planning_turn")),
                        "plan_attempts": last_decision.get("plan_attempts"),
                        "milestones": last_decision.get("milestones"),
                    },
                    run_tag or None,
                )
                if last_decision.get("planning_turn"):
                    await asyncio.to_thread(
                        self._goal_api.record, session, "goal.planning_turn",
                        {
                            "attempt": last_decision.get("plan_attempts"),
                            "max_attempts": last_decision.get("max_plan_attempts"),
                            "milestones": last_decision.get("milestones", 0),
                            "expiring": last_decision.get("plan_gate_expiring", False),
                        },
                        run_tag or None,
                    )
            if effective_verdict == "blocked":
                return self._result(
                    task_id, session, run_tag, ok=True, text=last_text, turns=turns,
                    verdict="blocked", reason=str(last_decision.get("reason") or ""),
                    status=str(last_decision.get("status") or "paused"),
                    verification=verification,
                )
            effective_status = reported_status
            if not effective_continue:
                return self._result(
                    task_id, session, run_tag, ok=True, text=last_text, turns=turns,
                    verdict=effective_verdict,
                    reason=str(last_decision.get("reason") or ""),
                    status=effective_status,
                    verification=verification,
                )
            prompt = str(last_decision.get("continuation_prompt") or objective)

        if self._record_events:
            await asyncio.to_thread(
                self._goal_api.record, session, "goal.cycle_cap",
                {"turns": turns, "max_turns": self._max_turns}, run_tag or None,
            )
        return self._result(
            task_id, session, run_tag, ok=True, text=last_text, turns=turns,
            verdict="cycle_cap", reason=f"cycle stopped after {turns} turns",
            status=str(last_decision.get("status") or "active"),
            verification=verification if turns else None,
        )

    @staticmethod
    def _result(
        task_id: str,
        session_id: str,
        run_id: str,
        *,
        ok: bool,
        turns: int,
        text: str = "",
        skipped: str = "",
        verdict: str = "",
        reason: str = "",
        status: str = "",
        error: str = "",
        verification: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": ok,
            "task_id": task_id,
            "session_id": session_id,
            "run_id": run_id,
            "text": text,
            "turns": turns,
            "skipped": skipped,
            "verdict": verdict,
            "reason": reason,
            "status": status,
            "error": error,
            "verification": dict(verification) if verification is not None else None,
        }
