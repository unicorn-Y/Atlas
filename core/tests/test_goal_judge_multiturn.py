"""G049: the goal judge must verify against complete multi-turn evidence."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.automation.goal_judge import (
    MAX_PROMPT_CHARS,
    build_model_judge,
    collect_goal_evidence,
)
from atlas.engine.goals import GoalContract, GoalManager
from atlas.engine.session_sync import append_session_message


def _tool_call(name: str, arguments: str, call_id: str = "call-1") -> list[dict]:
    return [{
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }]


def _seed_goal_session(home: Path, session_id: str = "scheduled-goal-evidence") -> str:
    append_session_message(home, session_id, "user", "Fix the failing config loader.")
    append_session_message(
        home, session_id, "assistant", "I will update the loader.",
        {"tool_calls": _tool_call("write_file", '{"path": "src/config.py", "content": "..."}')},
    )
    append_session_message(
        home, session_id, "tool", "TOOL RESULT: tests passed after editing src/config.py",
        {"tool_name": "write_file", "tool_call_id": "call-1"},
    )
    append_session_message(home, session_id, "user", "Please finish the remaining checks.")
    append_session_message(home, session_id, "assistant", "All checks are now green.")
    return session_id


@pytest.mark.unit
def test_collect_goal_evidence_covers_prior_turns_tools_and_files(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    home.mkdir()
    session_id = _seed_goal_session(home)

    evidence = collect_goal_evidence(home, session_id, response="All checks are now green.")

    assert "[turn 1 user]" in evidence
    assert "Fix the failing config loader." in evidence
    assert "write_file" in evidence and "src/config.py" in evidence
    assert "TOOL RESULT: tests passed" in evidence
    assert "[turn 2 user]" in evidence
    assert "files touched by tools:" in evidence
    # The latest assistant reply is carried separately as LATEST TURN.
    assert "All checks are now green." not in evidence


class _ScriptedRouter:
    """Answers done only when the prompt carries earlier-turn tool evidence."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete_for(self, model, purpose, messages, max_tokens=None):
        del model, purpose, max_tokens
        prompt = str(messages[0]["content"])
        self.prompts.append(prompt)
        if "TOOL RESULT: tests passed" in prompt:
            return SimpleNamespace(
                text='{"verdict": "done", "reason": "earlier tool evidence proves it"}',
            )
        return SimpleNamespace(
            text='{"verdict": "continue", "reason": "latest reply alone is not enough"}',
        )


class _Manager:
    def __init__(self) -> None:
        self.model_router = _ScriptedRouter()
        self.current_model = "fake-model"


class _State:
    def __init__(self, session_id: str = "") -> None:
        self.session_id = session_id
        self.status = "active"
        self.turns_used = 2
        self.max_turns = 20
        self.subgoals = ["edit the loader", "run the checks"]
        self.completed_subgoals = [1]

    def has_contract(self) -> bool:
        return True

    @property
    def contract(self):
        return GoalContract(
            outcome="All checks pass.",
            verification="Tool result shows tests passed.",
        )


@pytest.mark.unit
def test_earlier_turn_evidence_changes_the_verdict(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    home.mkdir()
    session_id = _seed_goal_session(home)
    manager = _Manager()

    without_evidence = build_model_judge(
        manager, evidence_provider=lambda *_args: "",
    )
    assert without_evidence is not None
    assert without_evidence("Fix the loader", "All checks are now green.", _State(session_id)) == (
        "continue", "latest reply alone is not enough",
    )

    with_evidence = build_model_judge(
        manager,
        evidence_provider=lambda sid, _state, response: collect_goal_evidence(
            home, sid, response=response,
        ),
    )
    assert with_evidence is not None
    assert with_evidence("Fix the loader", "All checks are now green.", _State(session_id)) == (
        "done", "earlier tool evidence proves it",
    )
    assert len(manager.model_router.prompts) == 2


@pytest.mark.unit
def test_goal_judge_prompt_is_bounded_but_keeps_both_evidence_edges() -> None:
    manager = _Manager()
    huge_evidence = "EARLY-MARKER\n" + ("x" * 200_000) + "\nLATE-MARKER"

    judge = build_model_judge(
        manager, evidence_provider=lambda *_args: huge_evidence,
    )
    assert judge is not None
    verdict, _reason = judge(
        "goal " * 10_000,
        "latest " * 20_000 + "TAIL-MARKER",
        _State("s1"),
    )
    assert verdict == "continue"
    prompt = manager.model_router.prompts[-1]
    assert len(prompt) <= MAX_PROMPT_CHARS
    assert "EARLY-MARKER" in prompt
    assert "LATE-MARKER" in prompt
    assert "TAIL-MARKER" in prompt
    assert "TURN EVIDENCE" in prompt
    assert "GOAL STATE" in prompt


@pytest.mark.unit
def test_goal_manager_exposes_session_id_to_the_judge(tmp_path: Path) -> None:
    manager = GoalManager("goal-session", home=tmp_path / "engine")
    manager.set("Ship the report.")
    seen: dict[str, str] = {}

    def judge(_goal: str, _response: str, state) -> tuple[str, str]:
        seen["session_id"] = str(getattr(state, "session_id", ""))
        return "continue", "not yet"

    decision = manager.evaluate_after_turn("draft", judge=judge)
    assert decision["should_continue"] is True
    assert seen["session_id"] == "goal-session"
    # The transient session identity must not leak into the persisted goal JSON.
    assert "session_id" not in manager.state.to_json()


@pytest.mark.unit
def test_default_judge_reads_the_goal_session_transcript(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    home.mkdir()
    session_id = _seed_goal_session(home, "goal-session-evidence")
    manager = GoalManager(session_id, home=home)
    manager.set("Fix the loader")
    router_manager = _Manager()

    judge = build_model_judge(router_manager)
    assert judge is not None
    decision = manager.evaluate_after_turn("All checks are now green.", judge=judge)

    assert decision["status"] == "done"
    assert "TOOL RESULT: tests passed" in router_manager.model_router.prompts[-1]
