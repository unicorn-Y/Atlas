"""First-class prompt sections: injectionTarget, cacheHint, and one budget.

These tests pin the production wiring: ``atlas.engine.kernel.prompt.build_prompt``
assembles its identity/policy/rules/environment/goal/skills parts as sections
through :class:`ContextAssembler`, derives the provider cache prefix from
``cacheHint``, and enforces a single section budget.
"""

from __future__ import annotations

import pytest

from atlas.agent import prompt_cache_boundary as boundary
from atlas.context_assembly import (
    AssemblyBudget,
    CacheHint,
    ContextAssembler,
    InjectionTarget,
    SectionContent,
    SectionKind,
    TRUNCATION_MARKER,
    assemble_sections,
)

pytestmark = pytest.mark.unit


def setup_function() -> None:
    with boundary._lock:
        boundary._prefixes.clear()


# ---------------------------------------------------------------------------
# section model
# ---------------------------------------------------------------------------


def test_section_rejects_unknown_injection_or_cache_values() -> None:
    with pytest.raises(ValueError):
        SectionContent(SectionKind.SYSTEM, "x", injection_target="assistant")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SectionContent(SectionKind.SYSTEM, "x", cache_hint="forever")  # type: ignore[arg-type]


def test_cache_boundary_is_the_leading_run_of_stable_sections() -> None:
    result = assemble_sections(
        (
            SectionContent(SectionKind.SYSTEM, "identity"),
            SectionContent(SectionKind.WORKSPACE, "cwd=/w", cache_hint=CacheHint.DYNAMIC),
            # A later stable section still renders, but cannot join the prefix.
            SectionContent(
                SectionKind.DEVELOPER_MESSAGES, "late stable", cache_hint=CacheHint.STABLE,
            ),
        ),
        estimator=lambda text: len(text),
        budget=AssemblyBudget(total_tokens=1000),
    )
    assert result.cache_boundary_index == 1
    assert result.stable_prefix == "identity"
    assert result.text == "identity\n\ncwd=/w\n\nlate stable"
    assert result.volatile_text == "cwd=/w\n\nlate stable"
    assert result.stats()["workspace"]["cache_hint"] == "dynamic"
    assert result.to_dict()["cache_boundary_index"] == 1


def test_meta_user_sections_are_separated_from_the_system_prompt() -> None:
    result = assemble_sections(
        (
            SectionContent(SectionKind.SYSTEM, "identity"),
            SectionContent(
                SectionKind.DEVELOPER_MESSAGES, "user note",
                injection_target=InjectionTarget.META_USER, cache_hint=CacheHint.DYNAMIC,
            ),
        ),
        estimator=lambda text: len(text),
    )
    assert result.system_text == "identity"
    assert result.meta_user_text == "user note"
    assert result.text == "identity\n\nuser note"
    assert result.stats()["developer-messages"]["injection_target"] == "meta_user"


def test_assembler_method_uses_its_configured_budget(tmp_path) -> None:
    assembler = ContextAssembler(
        tmp_path, budget=AssemblyBudget(total_tokens=2), dedupe=False,
    )
    result = assembler.assemble_sections(
        (
            SectionContent(SectionKind.SYSTEM, "abcdefgh"),
            SectionContent(SectionKind.WORKSPACE, "ijklmnop", cache_hint=CacheHint.DYNAMIC),
        ),
    )
    # Fair allocation: both sections are clipped to fit two 4-char tokens.
    assert result.used_tokens <= 2
    assert result.truncated is True


# ---------------------------------------------------------------------------
# production prompt builder
# ---------------------------------------------------------------------------


def test_build_prompt_splits_stable_prefix_from_dynamic_context() -> None:
    from atlas.engine.kernel.prompt import build_prompt

    first = build_prompt(
        identity="You are Atlas.",
        tool_policy="Use tools carefully.",
        rules="Project rule: keep diffs small.",
        goal="Ship the release.",
        skills=(),
        workspace=None,
        env_info={"cwd": "C:/work/alpha", "platform": "win32"},
    )
    assert first.stable_prefix == (
        "You are Atlas.\n\nUse tools carefully.\n\nProject rule: keep diffs small."
    )
    assert first.system_prompt.startswith(first.stable_prefix)
    assert "Current goal:\nShip the release." in first.system_prompt
    assert "C:/work/alpha" in first.system_prompt

    # Second turn: only dynamic inputs change. The registered prefix must be
    # byte-identical, so the provider prefix cache still hits.
    second = build_prompt(
        identity="You are Atlas.",
        tool_policy="Use tools carefully.",
        rules="Project rule: keep diffs small.",
        goal="Review the diff instead.",
        skills=(),
        workspace=None,
        env_info={"cwd": "C:/work/alpha", "platform": "win32"},
    )
    assert second.stable_prefix == first.stable_prefix
    assert second.system_prompt != first.system_prompt
    boundary.register_stable_prefix(second.stable_prefix)
    assert boundary.find_stable_prefix(second.system_prompt) == second.stable_prefix


def test_build_prompt_assembled_system_prompt_stays_the_entire_prefix() -> None:
    from atlas.engine.kernel.prompt import build_prompt

    assembled = "Assembled harness scaffold.\n\nSecond stable paragraph."
    result = build_prompt(
        assembled_system_prompt=assembled,
        identity="Extra identity.",
        rules="Extra rule.",
        goal="Do the task.",
    )
    assert result.stable_prefix == assembled
    assert result.system_prompt.startswith(assembled + "\n\n")
    assert "Extra identity." in result.system_prompt
    assert "Do the task." in result.system_prompt


def test_build_prompt_enforces_one_section_budget() -> None:
    from atlas.engine.kernel.prompt import build_prompt

    result = build_prompt(
        identity="identity",
        tool_policy="policy",
        rules="R" * 4000,
        goal="goal",
        env_info=None,
        section_budget=AssemblyBudget(total_tokens=50),
    )
    # 50 tokens * 4 chars/token minus the truncation marker.
    assert len(result.system_prompt) <= 50 * 4
    assert TRUNCATION_MARKER.strip() in result.system_prompt
    # The registered prefix can never exceed the prompt it came from.
    assert result.system_prompt.startswith(result.stable_prefix)


def test_build_prompt_without_dynamic_parts_keeps_the_prefix_whole() -> None:
    from atlas.engine.kernel.prompt import build_prompt

    result = build_prompt(identity="Only identity.", tool_policy="", rules="", history=())
    assert result.stable_prefix == result.system_prompt == "Only identity."
    assert result.messages[0] == {"role": "system", "content": "Only identity."}