"""Code-health ratchet: targets, rule table, and the enforcement switch.

A unit's cap is per unit: a function, class or file already over its target keeps its
value on the base revision as its cap and may only go down; new code must meet the
target. Pattern rules (bare ``except:``, mutable default arguments) compare multisets of
fingerprints, so fixing one violation and adding another still fails.

``ENFORCEMENT`` is the master switch and is read from ``main`` by the runner (or from an
explicit ``--enforcement-ref``), never from the branch under test, so a pull request
cannot relax its own check. The value is one of ``blocking`` (violations fail),
``advisory`` (violations print, the run passes) or ``off`` (the ratchet is skipped).
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass

ENFORCEMENT = "blocking"
ENFORCEMENT_MODES: tuple[str, ...] = ("blocking", "advisory", "off")

# Per-unit caps. FILE_LINES is measured per file; FUNC_LINES, CLASS_METHODS and NESTING
# per unit; the pattern rules count occurrences inside one scope.
TARGETS: dict[str, int] = {
    "FILE_LINES": 2000,
    "FUNC_LINES": 300,
    "CLASS_METHODS": 25,
    "NESTING": 6,
    "BARE_EXCEPT": 0,
    "MUTABLE_DEFAULT": 0,
}

PY_EXCLUDE: tuple[str, ...] = (
    "node_modules/*",
    "*/node_modules/*",
    "*/__pycache__/*",
    ".git/*",
)


@dataclass(frozen=True)
class Rule:
    """One measured property; ``kind`` says where its cap lives."""

    id: str
    title: str
    fix: str
    kind: str  # "file" | "unit" | "pattern"


RULES: tuple[Rule, ...] = (
    Rule(
        "FILE_LINES",
        "file too long",
        "split the module into a package: move an existing function or class into a "
        "topic module (moved code keeps its cap), never a new flat sibling module",
        "file",
    ),
    Rule(
        "FUNC_LINES",
        "function too long",
        "extract phases into named helpers; moved helpers keep their own cap",
        "unit",
    ),
    Rule(
        "CLASS_METHODS",
        "class has too many methods",
        "split the class along its responsibilities; moved methods keep their own cap",
        "unit",
    ),
    Rule(
        "NESTING",
        "control flow nested too deeply",
        "return early, or extract the inner block into a helper",
        "unit",
    ),
    Rule(
        "BARE_EXCEPT",
        "bare `except:`",
        "catch a named exception; a bare except also swallows KeyboardInterrupt and "
        "SystemExit",
        "pattern",
    ),
    Rule(
        "MUTABLE_DEFAULT",
        "mutable default argument",
        "use `None` as the default and create the list/dict/set inside the function; a "
        "mutable default is shared across every call",
        "pattern",
    ),
)

RULES_BY_ID: dict[str, Rule] = {rule.id: rule for rule in RULES}
UNIT_RULES: tuple[Rule, ...] = tuple(rule for rule in RULES if rule.kind == "unit")
PATTERN_RULES: tuple[Rule, ...] = tuple(rule for rule in RULES if rule.kind == "pattern")
ALLOW_SYNTAX = "# health: allow <RULE> -- <why>"


def parse_enforcement(text: str) -> str:
    """The module-level ``ENFORCEMENT`` value (the last assignment wins, as at runtime).

    Missing, unparseable or unknown values mean ``blocking`` so no edit relaxes the
    check by accident.
    """
    try:
        body = ast.parse(text).body
    except SyntaxError:
        return "blocking"
    found: str | None = None
    for node in body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "ENFORCEMENT" for t in targets):
            continue
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            found = node.value.value
    return found if found in ENFORCEMENT_MODES else "blocking"


def in_scope(path: str) -> bool:
    """Tracked paths the engine measures: Python files outside vendored trees."""
    normalized = str(path).replace("\\", "/")
    if not normalized.endswith(".py"):
        return False
    parts = normalized.split("/")
    if "__pycache__" in parts or ".git" in parts:
        return False
    return not any(part == "node_modules" for part in parts)


def rule_applies(rule: Rule, path: str) -> bool:
    """All rules apply to every in-scope path today; kept as one gate for future excludes."""
    return in_scope(path)


def rule_ids(registry: Sequence[Rule] = RULES) -> tuple[str, ...]:
    return tuple(rule.id for rule in registry)


__all__ = [
    "ALLOW_SYNTAX",
    "ENFORCEMENT",
    "ENFORCEMENT_MODES",
    "PATTERN_RULES",
    "PY_EXCLUDE",
    "RULES",
    "RULES_BY_ID",
    "TARGETS",
    "UNIT_RULES",
    "Rule",
    "in_scope",
    "parse_enforcement",
    "rule_applies",
    "rule_ids",
]