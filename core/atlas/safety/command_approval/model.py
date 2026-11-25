"""Public data model for the command-approval analyzer."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .context import AnalysisContext

Severity = Literal["low", "medium", "high", "critical"]
Verdict = Literal["allow", "review", "deny"]

SEVERITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}


@dataclass(frozen=True, slots=True)
class BypassFinding:
    """One concrete reason a command is not plainly safe."""

    dimension: str
    severity: str
    detail: str


@dataclass(frozen=True, slots=True)
class ApprovalAssessment:
    """Closed result of one :func:`analyze_command` call.

    ``verdict`` is ``allow`` only when the command parsed fully and produced no
    finding at all. ``fail_closed`` is set whenever the analyzer could not read
    the command to the end (parser budget, unterminated quoting, unresolvable
    command word); that always means ``verdict == "deny"``.
    """

    raw: str
    normalized: str
    tokens: tuple[str, ...]
    verdict: Verdict
    fail_closed: bool
    findings: tuple[BypassFinding, ...]
    dangerous_classes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Dimension:
    """One registered bypass dimension.

    ``severity`` is the default severity of findings from this dimension;
    ``probe`` may yield a different severity per finding. ``dangerous_class``
    groups the dimension for allowlist exclusion (``None`` for structural
    parser findings that are never allowlist material either way).
    """

    id: str
    description: str
    severity: str
    dangerous_class: str | None
    probe: Callable[[AnalysisContext], Iterable[tuple[str, str]]]
