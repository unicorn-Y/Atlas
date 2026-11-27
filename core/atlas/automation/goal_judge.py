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
    "GoalCycleError",
    "GoalCycleRunner",
    "GoalStateApi",
    "GoalTurnRequest",
    "GoalTurnNotReadyError",
    "SessionSyncGoalApi",
    "TurnRunner",
    "build_model_judge",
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


def build_model_judge(model_manager: Any) -> Judge | None:
    """Conservative goal judge backed by the routed Atlas model API.

    Returns ``None`` when no model manager/route is wired; the goal layer then
    reports ``judge_unavailable`` instead of failing with an AttributeError.
    The returned callable blocks on the model call, so it must be invoked from a
    worker thread (``GoalCycleRunner`` runs ``evaluate`` in
    :func:`asyncio.to_thread` exactly like the old driver did).
    """
    if model_manager is None or getattr(model_manager, "model_router", None) is None:
        return None

    def judge(goal: str, response: str, state: Any) -> tuple[str, str]:
        contract = state.contract.render_block() if state.has_contract() else (
            "(no completion contract)"
        )
        prompt = (
            "Determine whether the user's goal is fully complete based only on the assistant's "
            "latest turn and the completion contract. Return one JSON object with keys verdict "
            "(done, continue, or blocked) and reason. Use done only when the requested outcome "
            "is demonstrably achieved; use blocked only for a real blocker; otherwise continue."
            "\n\n"
            f"GOAL:\n{goal[:4000]}\n\nCONTRACT:\n{contract[:4000]}\n\n"
            f"LATEST TURN:\n{response[-10000:]}"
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
