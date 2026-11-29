"""Deterministic segmented context assembler.

The render order is fixed and documented here, independent of how a caller
orders its inputs, of dict/set iteration order, and of ``PYTHONHASHSEED``:

    1. ``system``            — identity and policy
    2. ``instructions``      — AGENTS.md / CLAUDE.md chain
    3. ``workspace``         — environment facts
    4. ``file-ref``          — referenced files
    5. ``session-ref``       — cross-session summaries
    6. ``time-context``      — current time and optional terminal facts
    7. ``developer-messages``— trailing developer instructions

Sections are clipped, never reordered, and the joined text is verified against
the total token budget. Allocation is max-min fair: every section first receives
its requested tokens up to its own cap, and when the requests exceed the total,
the surplus is split at an equal per-section level; any one-token remainder is
handed out in ``AssemblyBudget.priority`` order (default: the render order
above). No section is starved below an equal share while another holds more
than it asked for. Every section reports requested/used/limit tokens, whether
it was clipped, and the stable reason codes of items its domain layer dropped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
import re

from atlas.context_assembly.budget import (
    TRUNCATION_MARKER,
    TokenEstimator,
    allocate_order,
    clip_text,
    coerce_estimator,
    fit_prefix,
    require_non_negative_int,
)

__all__ = [
    "DEFAULT_SEPARATOR",
    "DEFAULT_TOTAL_TOKENS",
    "SEGMENT_ORDER",
    "TRUNCATION_MARKER",
    "AssemblyBudget",
    "AssemblyResult",
    "CacheHint",
    "InjectionTarget",
    "SectionContent",
    "SectionKind",
    "SectionRender",
    "assemble_context",
    "assemble_sections",
    "dedupe_sections",
]

DEFAULT_TOTAL_TOKENS = 16_000
DEFAULT_SEPARATOR = "\n\n"
_MAX_ASSEMBLY_ATTEMPTS = 8


class SectionKind(StrEnum):
    """The seven context segments, in their stable render order."""

    SYSTEM = "system"
    INSTRUCTIONS = "instructions"
    WORKSPACE = "workspace"
    FILE_REFERENCE = "file-ref"
    SESSION_REFERENCE = "session-ref"
    TIME_CONTEXT = "time-context"
    DEVELOPER_MESSAGES = "developer-messages"


class InjectionTarget(StrEnum):
    """Where a rendered section belongs on the wire.

    ``SYSTEM`` sections become the system prompt; ``META_USER`` sections are
    turn-attached developer/user metadata (ZCode's ``meta_user``) that must not
    pollute the cacheable system prefix.
    """

    SYSTEM = "system"
    META_USER = "meta_user"


class CacheHint(StrEnum):
    """Whether a section may join the provider prefix-cache boundary.

    ``STABLE`` means the bytes only change when the workspace/instructions
    change; ``DYNAMIC`` means they are recomputed every turn (time, recall,
    live environment). Only the leading run of ``STABLE`` sections is
    registered as the provider cache prefix.
    """

    STABLE = "stable"
    DYNAMIC = "dynamic"


#: The one stable order. Roles are read by the model in prompt order, so a
#: change here is a behavior change, not a formatting change.
SEGMENT_ORDER: tuple[SectionKind, ...] = (
    SectionKind.SYSTEM,
    SectionKind.INSTRUCTIONS,
    SectionKind.WORKSPACE,
    SectionKind.FILE_REFERENCE,
    SectionKind.SESSION_REFERENCE,
    SectionKind.TIME_CONTEXT,
    SectionKind.DEVELOPER_MESSAGES,
)


@dataclass(frozen=True, slots=True)
class AssemblyBudget:
    """Hard totals plus optional per-section caps and allocation priority."""

    total_tokens: int = DEFAULT_TOTAL_TOKENS
    section_limits: tuple[tuple[SectionKind, int], ...] = ()
    priority: tuple[SectionKind, ...] = SEGMENT_ORDER

    def __post_init__(self) -> None:
        require_non_negative_int(self.total_tokens, "total_tokens")
        seen: set[SectionKind] = set()
        for kind, limit in self.section_limits:
            if not isinstance(kind, SectionKind):
                raise ValueError(f"section_limits keys must be SectionKind: {kind!r}")
            if kind in seen:
                raise ValueError(f"duplicate section limit for {kind.value}")
            seen.add(kind)
            require_non_negative_int(limit, f"section limit for {kind.value}")
        if not self.priority:
            raise ValueError("budget priority must not be empty")
        for kind in self.priority:
            if not isinstance(kind, SectionKind):
                raise ValueError(f"budget priority entries must be SectionKind: {kind!r}")
        allocate_order(
            tuple(kind.value for kind in self.priority),
            tuple(kind.value for kind in SEGMENT_ORDER),
        )

    def limit_for(self, kind: SectionKind) -> int:
        """The per-section hard cap (``total_tokens`` when none is set)."""
        for candidate, limit in self.section_limits:
            if candidate is kind:
                return min(limit, self.total_tokens)
        return self.total_tokens

    def allocation_order(self) -> tuple[SectionKind, ...]:
        """Sections in budget-allocation order; deterministic and complete."""
        names = allocate_order(
            tuple(kind.value for kind in self.priority),
            tuple(kind.value for kind in SEGMENT_ORDER),
        )
        return tuple(SectionKind(name) for name in names)


@dataclass(frozen=True, slots=True)
class SectionContent:
    """One section's rendered source text before budgeting.

    ``limit`` may only narrow the budget's per-section cap, never widen it.
    ``dropped`` carries the domain layer's stable ``identifier: reason``
    records for items its own limits refused.
    """

    kind: SectionKind
    text: str = ""
    limit: int | None = None
    label: str = ""
    dropped: tuple[str, ...] = ()
    injection_target: InjectionTarget = InjectionTarget.SYSTEM
    cache_hint: CacheHint = CacheHint.STABLE

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SectionKind):
            raise ValueError(f"section kind must be a SectionKind: {self.kind!r}")
        if not isinstance(self.text, str):
            raise TypeError("section text must be a string")
        if self.limit is not None:
            require_non_negative_int(self.limit, "section content limit")
        if not isinstance(self.dropped, tuple):
            object.__setattr__(self, "dropped", tuple(self.dropped))
        if not isinstance(self.injection_target, InjectionTarget):
            raise ValueError(
                f"injection_target must be an InjectionTarget: {self.injection_target!r}"
            )
        if not isinstance(self.cache_hint, CacheHint):
            raise ValueError(f"cache_hint must be a CacheHint: {self.cache_hint!r}")


@dataclass(frozen=True, slots=True)
class SectionRender:
    """Per-section budget outcome for one assembly."""

    kind: SectionKind
    order: int
    label: str
    present: bool
    text: str
    used_tokens: int
    limit_tokens: int
    requested_tokens: int
    dropped: tuple[str, ...]
    truncated: bool
    injection_target: InjectionTarget = InjectionTarget.SYSTEM
    cache_hint: CacheHint = CacheHint.STABLE


@dataclass(frozen=True, slots=True)
class AssemblyResult:
    """The assembled prompt plus per-section budget statistics."""

    text: str
    sections: tuple[SectionRender, ...]
    budget: AssemblyBudget
    used_tokens: int
    truncated: bool
    separator: str = DEFAULT_SEPARATOR

    def section(self, kind: SectionKind) -> SectionRender:
        """Return one section's render record (KeyError when absent)."""
        for render in self.sections:
            if render.kind is kind:
                return render
        raise KeyError(f"section not present in assembly: {kind.value}")

    @property
    def cache_boundary_index(self) -> int:
        """How many leading sections are in the provider's cacheable prefix.

        The first ``DYNAMIC`` section ends the boundary. A stable section that
        appears later still renders (its content is useful) but cannot be part
        of the prefix, because prefix caching only covers a contiguous run.
        """
        for index, render in enumerate(self.sections):
            if render.cache_hint is not CacheHint.STABLE:
                return index
        return len(self.sections)

    @property
    def stable_prefix(self) -> str:
        """The contiguous leading stable sections, ready for ``register_stable_prefix``."""
        return self.separator.join(
            render.text
            for render in self.sections[: self.cache_boundary_index]
            if render.text
        )

    @property
    def volatile_text(self) -> str:
        """Everything after the cache boundary (recomputed every turn)."""
        return self.separator.join(
            render.text for render in self.sections[self.cache_boundary_index :] if render.text
        )

    def _target_text(self, target: InjectionTarget) -> str:
        return self.separator.join(
            render.text for render in self.sections
            if render.injection_target is target and render.text
        )

    @property
    def system_text(self) -> str:
        """Sections headed for the system prompt."""
        return self._target_text(InjectionTarget.SYSTEM)

    @property
    def meta_user_text(self) -> str:
        """Sections that belong in turn-attached user metadata, not the system prompt."""
        return self._target_text(InjectionTarget.META_USER)

    def stats(self) -> dict[str, dict[str, object]]:
        """Per-section used/limit/dropped stats, in stable order."""
        return {
            render.kind.value: {
                "order": render.order,
                "present": render.present,
                "used_tokens": render.used_tokens,
                "limit_tokens": render.limit_tokens,
                "requested_tokens": render.requested_tokens,
                "dropped": list(render.dropped),
                "truncated": render.truncated,
                "injection_target": render.injection_target.value,
                "cache_hint": render.cache_hint.value,
            }
            for render in self.sections
        }

    def to_dict(self) -> dict[str, object]:
        """Serializable diagnostics; key order is the render order."""
        return {
            "text": self.text,
            "used_tokens": self.used_tokens,
            "budget_tokens": self.budget.total_tokens,
            "truncated": self.truncated,
            "cache_boundary_index": self.cache_boundary_index,
            "sections": self.stats(),
        }


def dedupe_sections(sections: Sequence[SectionContent]) -> tuple[SectionContent, ...]:
    """Drop paragraph-level duplicates that already appeared in an earlier section.

    The production prompt builder has several historical layers (workspace
    rules, project instructions, developer messages) that can each repeat the
    same paragraph. Deduplication is order-stable: the first occurrence wins,
    later identical paragraphs are removed from that section, and a section
    that becomes empty is still returned so its budget statistics remain
    visible. Comparison ignores whitespace-only differences.
    """
    seen: set[str] = set()
    result: list[SectionContent] = []
    for section in sections:
        if not isinstance(section, SectionContent):
            raise TypeError("sections must contain SectionContent items")
        if not section.text:
            result.append(section)
            continue
        paragraphs = re.split(r"\n\s*\n", section.text)
        kept: list[str] = []
        for paragraph in paragraphs:
            canonical = " ".join(paragraph.split())
            if not canonical:
                continue
            if canonical in seen:
                continue
            seen.add(canonical)
            kept.append(paragraph.strip())
        text = "\n\n".join(kept)
        result.append(
            section if text == section.text else SectionContent(
                kind=section.kind,
                text=text,
                limit=section.limit,
                label=section.label,
                dropped=section.dropped,
                injection_target=section.injection_target,
                cache_hint=section.cache_hint,
            )
        )
    return tuple(result)


def _index_sections(sections: Sequence[SectionContent]) -> dict[SectionKind, SectionContent]:
    indexed: dict[SectionKind, SectionContent] = {}
    for section in sections:
        if not isinstance(section, SectionContent):
            raise TypeError("sections must contain SectionContent items")
        if section.kind in indexed:
            raise ValueError(f"duplicate section kind: {section.kind.value}")
        indexed[section.kind] = section
    return indexed


def _fair_allocation(
    needs: dict[SectionKind, int],
    allocation_order: tuple[SectionKind, ...],
    total: int,
) -> dict[SectionKind, int]:
    """Split ``total`` tokens max-min fairly, with deterministic leftovers.

    Every section's request is ``needs[kind]`` (already capped by its own hard
    limit). When the requests fit, every section gets exactly what it asked.
    Otherwise the largest equal level ``L`` whose sum of ``min(need, L)`` fits
    is chosen, and the sub-``L`` remainder is handed out in the supplied
    priority order. The result sums to at most ``total``.
    """
    allocations = {kind: 0 for kind in needs}
    if total <= 0 or not needs:
        return allocations
    requested = sum(needs.values())
    if requested <= total:
        return dict(needs)
    low, high, level = 0, max(needs.values()), 0
    while low <= high:
        middle = (low + high) // 2
        if sum(min(need, middle) for need in needs.values()) <= total:
            level = middle
            low = middle + 1
        else:
            high = middle - 1
    allocations = {kind: min(need, level) for kind, need in needs.items()}
    leftover = total - sum(allocations.values())
    for kind in allocation_order:
        if leftover <= 0:
            break
        if kind not in allocations:
            continue
        room = needs[kind] - allocations[kind]
        grant = min(room, leftover)
        allocations[kind] += grant
        leftover -= grant
    return allocations


def _render_sections(
    indexed: dict[SectionKind, SectionContent],
    budget: AssemblyBudget,
    attempt_total: int,
    estimator: TokenEstimator,
) -> tuple[SectionRender, ...]:
    total = require_non_negative_int(attempt_total, "attempt_total")
    order = budget.allocation_order()
    present = [kind for kind in SEGMENT_ORDER if kind in indexed]
    needs: dict[SectionKind, int] = {}
    for kind in present:
        content = indexed[kind]
        cap = budget.limit_for(kind)
        if content.limit is not None:
            cap = min(cap, content.limit)
        needs[kind] = min(estimator.estimate(content.text), cap)
    allocations = _fair_allocation(needs, order, total)
    allocated: dict[SectionKind, SectionRender] = {}
    for kind in present:
        content = indexed[kind]
        limit = allocations.get(kind, 0)
        text, truncated = clip_text(content.text, limit, estimator)
        used = estimator.estimate(text)
        if used > limit:  # defensive: never let a weird estimator overshoot
            text = fit_prefix(text, limit, estimator)
            used = estimator.estimate(text)
            truncated = True
        allocated[kind] = SectionRender(
            kind=kind,
            order=SEGMENT_ORDER.index(kind),
            label=content.label or kind.value,
            present=bool(content.text),
            text=text,
            used_tokens=used,
            limit_tokens=limit,
            requested_tokens=estimator.estimate(content.text),
            dropped=content.dropped,
            truncated=truncated,
            injection_target=content.injection_target,
            cache_hint=content.cache_hint,
        )
    return tuple(allocated[kind] for kind in SEGMENT_ORDER if kind in allocated)


def _join(renders: tuple[SectionRender, ...], separator: str) -> str:
    return separator.join(render.text for render in renders if render.text)


def assemble_sections(
    sections: Sequence[SectionContent],
    *,
    estimator: TokenEstimator | None = None,
    budget: AssemblyBudget | None = None,
    separator: str = DEFAULT_SEPARATOR,
    dedupe: bool = False,
) -> AssemblyResult:
    """Assemble sections under one hard token budget.

    Input order is irrelevant: the result is ordered by
    :data:`SEGMENT_ORDER` and allocated by ``budget.priority``. With
    ``dedupe=True`` paragraph-level repeats across sections are removed before
    budgeting (the first occurrence wins). The returned ``text`` always
    estimates at or below ``budget.total_tokens`` with the estimator that
    produced it.
    """
    resolved_estimator = coerce_estimator(estimator)
    resolved_budget = budget if budget is not None else AssemblyBudget()
    indexed = _index_sections(
        dedupe_sections(sections) if dedupe else sections
    )

    attempt_total = resolved_budget.total_tokens
    renders = _render_sections(indexed, resolved_budget, attempt_total, resolved_estimator)
    text = _join(renders, separator)
    overflow = resolved_estimator.estimate(text) - resolved_budget.total_tokens
    attempts = 0
    while overflow > 0 and attempts < _MAX_ASSEMBLY_ATTEMPTS:
        attempts += 1
        attempt_total = max(0, attempt_total - overflow)
        renders = _render_sections(indexed, resolved_budget, attempt_total, resolved_estimator)
        text = _join(renders, separator)
        overflow = resolved_estimator.estimate(text) - resolved_budget.total_tokens
    hard_cut = overflow > 0
    if hard_cut:
        text = fit_prefix(text, resolved_budget.total_tokens, resolved_estimator)

    return AssemblyResult(
        text=text,
        sections=renders,
        budget=resolved_budget,
        used_tokens=resolved_estimator.estimate(text),
        truncated=hard_cut or any(render.truncated for render in renders),
        separator=separator,
    )


def assemble_context(
    *,
    system: str = "",
    instructions: str = "",
    workspace: str = "",
    file_references: str = "",
    session_references: str = "",
    time_context: str = "",
    developer_messages: str = "",
    estimator: TokenEstimator | None = None,
    budget: AssemblyBudget | None = None,
    separator: str = DEFAULT_SEPARATOR,
    dedupe: bool = False,
) -> AssemblyResult:
    """Assemble already-rendered section texts; the low-ceremony hook entry."""
    sections = (
        SectionContent(SectionKind.SYSTEM, system),
        SectionContent(SectionKind.INSTRUCTIONS, instructions),
        SectionContent(SectionKind.WORKSPACE, workspace),
        SectionContent(SectionKind.FILE_REFERENCE, file_references),
        SectionContent(SectionKind.SESSION_REFERENCE, session_references),
        SectionContent(SectionKind.TIME_CONTEXT, time_context),
        SectionContent(SectionKind.DEVELOPER_MESSAGES, developer_messages),
    )
    return assemble_sections(
        sections, estimator=estimator, budget=budget, separator=separator,
        dedupe=dedupe,
    )
