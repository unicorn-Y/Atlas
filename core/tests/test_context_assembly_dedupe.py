"""Context assembly deduplication of repeated prompt paragraphs."""

from __future__ import annotations

import pytest

from atlas.context_assembly import (
    AssemblyBudget,
    ContextAssembler,
    SectionKind,
    assemble_context,
    dedupe_sections,
    SectionContent,
)

pytestmark = pytest.mark.unit


def test_dedupe_sections_keeps_first_occurrence_and_reports_identity() -> None:
    sections = (
        SectionContent(SectionKind.SYSTEM, "Rule A\n\nRule B"),
        SectionContent(SectionKind.INSTRUCTIONS, "Rule B\n\nRule C"),
        SectionContent(SectionKind.DEVELOPER_MESSAGES, "Rule A\n\nShip it."),
    )
    deduped = dedupe_sections(sections)
    assert deduped[0].text == "Rule A\n\nRule B"
    assert deduped[1].text == "Rule C"
    assert deduped[2].text == "Ship it."
    assert [part.kind for part in deduped] == [
        SectionKind.SYSTEM, SectionKind.INSTRUCTIONS, SectionKind.DEVELOPER_MESSAGES,
    ]


def test_assemble_context_dedupe_lowers_repeated_instruction_text() -> None:
    result = assemble_context(
        system="You are Atlas.\n\nAlways run tests.",
        instructions="Always run tests.\n\nProject rule: no force push.",
        developer_messages="You are Atlas.",
        dedupe=True,
        budget=AssemblyBudget(total_tokens=10_000),
    )
    assert result.text.count("Always run tests.") == 1
    assert result.text.count("You are Atlas.") == 1
    assert result.section(SectionKind.INSTRUCTIONS).text == "Project rule: no force push."


def test_context_assembler_defaults_to_dedupe(tmp_path) -> None:
    assembler = ContextAssembler(tmp_path, env={"TERM": "xterm"})
    result = assembler.assemble(
        system="Workspace rules:\n\nKeep diffs small.",
        workspace="Keep diffs small.",
        developer_messages=["Keep diffs small."],
        include_instructions=False,
        include_time_context=False,
    )
    assert result.text.count("Keep diffs small.") == 1


def test_kernel_build_prompt_dedupes_policy_duplicated_by_identity() -> None:
    from atlas.engine.kernel.prompt import build_prompt

    result = build_prompt(
        identity="You are Atlas.\n\nAlways run tests.",
        tool_policy="Always run tests.\n\nUse tools carefully.",
        rules="",
        workspace=None,
        env_info=None,
    )
    assert result.system_prompt.count("Always run tests.") == 1
    assert "Use tools carefully." in result.system_prompt


def test_workspace_rule_assembly_dedupes_repeated_paragraphs() -> None:
    from atlas.engine.kernel.context import assemble_workspace_rules

    text = assemble_workspace_rules([
        "Workspace instructions from A:\n\nKeep diffs small.",
        "Workspace instructions from B:\n\nKeep diffs small.",
    ])
    assert text.count("Keep diffs small.") == 1
