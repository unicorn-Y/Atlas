"""Parser budget: pathological inputs must fail closed quickly, never hang."""

from __future__ import annotations

import time

import pytest

from atlas.safety.command_approval import ParserBudget, analyze_command

BOUNDED_SECONDS = 2.0


def _timed(command, **kwargs):
    started = time.perf_counter()
    assessment = analyze_command(command, **kwargs)
    return assessment, time.perf_counter() - started


@pytest.mark.unit
def test_fifty_thousand_char_separator_free_input_fails_closed_under_two_seconds():
    assessment, elapsed = _timed("A" * 50_000)
    assert elapsed < BOUNDED_SECONDS, elapsed
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_fifty_thousand_char_deep_substitution_nesting_fails_closed_under_two_seconds():
    command = ";$(" * 12_500 + "A" * (50_000 - 3 * 12_500)
    assessment, elapsed = _timed(command)
    assert elapsed < BOUNDED_SECONDS, elapsed
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_fifty_thousand_char_unterminated_quote_fails_closed_under_two_seconds():
    command = "'" + ("x;" * 24_000)[:49_999]
    assessment, elapsed = _timed(command)
    assert elapsed < BOUNDED_SECONDS, elapsed
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_fifty_thousand_char_token_flood_fails_closed_under_two_seconds():
    command = "echo x; " * 7_000
    assessment, elapsed = _timed(command)
    assert elapsed < BOUNDED_SECONDS, elapsed
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_explicit_character_budget_rejects_oversized_command():
    assessment = analyze_command(
        "echo " + "a" * 2_000, budget=ParserBudget(max_chars=1_000, max_tokens=100, max_seconds=1.0)
    )
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_exhausted_time_budget_fails_closed():
    assessment = analyze_command(
        "ls -la", budget=ParserBudget(max_chars=10_000, max_tokens=1_000, max_seconds=0.0)
    )
    assert assessment.verdict == "deny"
    assert assessment.fail_closed is True
    assert "parser_incomplete" in {finding.dimension for finding in assessment.findings}


@pytest.mark.unit
def test_normal_command_stays_fast_and_parseable_with_default_budget():
    assessment, elapsed = _timed("git status --short")
    assert elapsed < 0.5, elapsed
    assert assessment.verdict == "allow"
    assert assessment.fail_closed is False


@pytest.mark.unit
def test_budget_is_a_frozen_dataclass_with_three_limits():
    budget = ParserBudget(max_chars=10, max_tokens=20, max_seconds=0.5)
    assert (budget.max_chars, budget.max_tokens, budget.max_seconds) == (10, 20, 0.5)
    with pytest.raises(Exception):
        budget.max_chars = 11  # type: ignore[misc]
