"""Bounded work accounting for the command-approval analyzer.

Nothing here executes a shell. Every pass over an untrusted command draws from
one shared :class:`BudgetGuard`: characters, tokens and wall-clock time. Any of
the three running out ends the analysis fail-closed, so a pathological command
cannot drive unbounded scanning, deep recursion or super-linear regex work.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

# A command this long without a single separator has no compound-command use and
# makes every later pass inspect one giant token.
MAX_SEPARATOR_FREE_CHARS = 4_096
# Real shells nest substitutions a handful of levels deep; more is an attack.
MAX_SUBSTITUTION_DEPTH = 32
# Command substitutions and carrier payloads (`bash -c`, `cmd /c`, `env -S`)
# are re-analyzed as commands; each level must be strictly shorter, so the cap
# only bounds pathological nesting.
MAX_ANALYSIS_DEPTH = 6
# Wall-clock checks every N processed characters (monotonic clock reads are not
# free; a coarse cadence still bounds a single pathological pass).
_TIME_CHECK_INTERVAL_CHARS = 4_096


@dataclass(frozen=True, slots=True)
class ParserBudget:
    """Work limits for one :func:`analyze_command` call.

    ``max_chars`` bounds the command text itself, ``max_tokens`` bounds the
    token stream produced from it, and ``max_seconds`` bounds wall-clock time
    spent in the analyzer across every nested pass.
    """

    max_chars: int = 100_000
    max_tokens: int = 8_192
    max_seconds: float = 1.0


class ParserBudgetExceeded(Exception):  # noqa: N818 - budget exhaustion is not a recoverable error
    """One analyzer pass spent more than its budget."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class BudgetGuard:
    """Mutable accounting shared by every pass of one analysis."""

    __slots__ = ("budget", "chars", "tokens", "started", "_next_time_check")

    def __init__(self, budget: ParserBudget) -> None:
        self.budget = budget
        self.chars = 0
        self.tokens = 0
        self.started = time.monotonic()
        self._next_time_check = min(_TIME_CHECK_INTERVAL_CHARS, max(1, budget.max_chars))

    def charge(self, units: int = 1) -> None:
        """Account for *units* consumed characters."""
        if units < 0:
            units = 0
        self.chars += units
        if self.chars > self.budget.max_chars:
            raise ParserBudgetExceeded("character budget exceeded")
        if self.chars >= self._next_time_check:
            self._next_time_check = self.chars + _TIME_CHECK_INTERVAL_CHARS
            self.check_time()

    def charge_span(self, length: int) -> None:
        """Account for a span skipped without a per-character loop."""
        if length > 0:
            self.charge(length)

    def token(self) -> None:
        self.tokens += 1
        if self.tokens > self.budget.max_tokens:
            raise ParserBudgetExceeded("token budget exceeded")

    def check_time(self, *, force: bool = False) -> None:
        if force or time.monotonic() - self.started > self.budget.max_seconds:
            if time.monotonic() - self.started > self.budget.max_seconds:
                raise ParserBudgetExceeded("time budget exceeded")
