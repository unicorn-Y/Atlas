"""Fail-closed command approval analyzer (28 bypass dimensions) and allowlist suggester.

Public surface::

    analyze_command(command, *, cwd=None, budget=None) -> ApprovalAssessment
    ApprovalAllowlistSuggester().suggest(records) -> list[AllowlistProposal]

``analyze_command`` never executes a shell and never reads the filesystem.
``verdict`` is ``allow`` only for a fully parsed command with zero findings;
any finding makes it ``review``, and high/critical findings, unparseable text
or an exhausted parser budget make it ``deny`` with ``fail_closed=True``.
Every dimension is registered explicitly in :data:`DIMENSIONS`.
"""

from __future__ import annotations

from .allowlist_suggester import AllowlistProposal, ApprovalAllowlistSuggester
from .analyzer import DIMENSIONS, analyze_command
from .model import ApprovalAssessment, BypassFinding, Dimension, Severity, Verdict
from .parser_budget import ParserBudget, ParserBudgetExceeded

__all__ = [
    "AllowlistProposal",
    "ApprovalAllowlistSuggester",
    "ApprovalAssessment",
    "BypassFinding",
    "DIMENSIONS",
    "Dimension",
    "ParserBudget",
    "ParserBudgetExceeded",
    "Severity",
    "Verdict",
    "analyze_command",
]
