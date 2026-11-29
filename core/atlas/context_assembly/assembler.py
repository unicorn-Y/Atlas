"""High-level assembler: domain inputs in, one budgeted prompt section out.

``ContextAssembler`` owns the workspace root and the injectable seams (token
estimator, budget, clock, per-domain limits, environment snapshot) so callers
pass only what changes per turn. It is a thin composition layer: each domain
module keeps its own validation and budget accounting, and the result exposes
every section's used/limit/dropped statistics for the caller's diagnostics.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from atlas.context_assembly.budget import TokenEstimator, coerce_estimator
from atlas.context_assembly.file_references import (
    FileReference,
    FileReferenceLimits,
    resolve_file_references,
)
from atlas.context_assembly.instructions import (
    InstructionOptions,
    InstructionSet,
    load_instructions,
    render_instructions,
)
from atlas.context_assembly.paths import normalize_root
from atlas.context_assembly.sections import (
    DEFAULT_SEPARATOR,
    AssemblyBudget,
    AssemblyResult,
    CacheHint,
    SectionContent,
    SectionKind,
    assemble_sections,
)
from atlas.context_assembly.session_references import (
    SessionReference,
    SessionReferenceBlock,
    SessionReferenceLimits,
    render_session_references,
)
from atlas.context_assembly.time_context import (
    Clock,
    SystemClock,
    TerminalContext,
    build_time_context,
    detect_terminal_context,
)

__all__ = ["ContextAssembler"]


def _drop_labels(items: Sequence[object]) -> tuple[str, ...]:
    """Flatten domain drop records to stable ``identifier: reason`` strings."""
    labels: list[str] = []
    for item in items:
        identifier = (
            getattr(item, "reference", None)
            or getattr(item, "session_id", None)
            or getattr(item, "path", None)
            or ""
        )
        labels.append(f"{identifier}: {getattr(item, 'reason', '')}")
    return tuple(labels)


class ContextAssembler:
    """Compose the seven prompt segments for one workspace under one budget."""

    def __init__(
        self,
        workspace_root: str | os.PathLike[str],
        *,
        estimator: TokenEstimator | None = None,
        budget: AssemblyBudget | None = None,
        clock: Clock | None = None,
        timezone: str | None = None,
        instruction_options: InstructionOptions | None = None,
        file_reference_limits: FileReferenceLimits | None = None,
        session_reference_limits: SessionReferenceLimits | None = None,
        env: Mapping[str, str] | None = None,
        separator: str = DEFAULT_SEPARATOR,
        dedupe: bool = True,
    ) -> None:
        self.workspace_root: Path = normalize_root(workspace_root)
        self.estimator = coerce_estimator(estimator)
        if budget is not None and not isinstance(budget, AssemblyBudget):
            raise TypeError("budget must be an AssemblyBudget")
        self.budget = budget if budget is not None else AssemblyBudget()
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.timezone = timezone
        self.instruction_options = instruction_options or InstructionOptions()
        self.file_reference_limits = file_reference_limits or FileReferenceLimits()
        self.session_reference_limits = session_reference_limits or SessionReferenceLimits()
        self.env = env
        self.separator = separator
        self.dedupe = bool(dedupe)

    def assemble_sections(
        self,
        sections: Sequence[SectionContent],
        *,
        dedupe: bool | None = None,
    ) -> AssemblyResult:
        """Budget pre-built sections with this assembler's estimator/budget.

        Production prompt builders own their section *content* (identity,
        policy, rules, environment, goal, skills) but should not re-implement
        token accounting, so they hand the sections here. ``dedupe=None`` uses
        the assembler's configured paragraph dedupe.
        """
        return assemble_sections(
            tuple(sections),
            estimator=self.estimator,
            budget=self.budget,
            separator=self.separator,
            dedupe=self.dedupe if dedupe is None else bool(dedupe),
        )

    def assemble(
        self,
        *,
        system: str = "",
        workspace: str = "",
        developer_messages: Sequence[str] = (),
        file_references: Sequence[FileReference | str] = (),
        session_references: Sequence[SessionReference] = (),
        cwd: str | os.PathLike[str] | None = None,
        now: datetime | None = None,
        terminal: TerminalContext | None = None,
        include_instructions: bool = True,
        include_time_context: bool = True,
        include_terminal_context: bool = True,
    ) -> AssemblyResult:
        """Load the domains named by the inputs and assemble one prompt.

        Domains that were consulted keep a section record even when they
        contributed no text, so their drop statistics stay visible. Passing
        ``now`` overrides the constructor clock for this one call; passing
        ``terminal`` overrides environment detection.
        """
        sections: list[SectionContent] = []

        if include_instructions:
            instruction_set: InstructionSet = load_instructions(
                self.workspace_root,
                cwd=cwd,
                options=self.instruction_options,
            )
            sections.append(SectionContent(
                kind=SectionKind.INSTRUCTIONS,
                text=render_instructions(instruction_set),
                label="workspace-instructions",
                dropped=_drop_labels(instruction_set.drops),
                cache_hint=CacheHint.STABLE,
            ))

        sections.append(SectionContent(
            kind=SectionKind.SYSTEM,
            text=system,
            cache_hint=CacheHint.STABLE,
        ))
        sections.append(SectionContent(
            kind=SectionKind.WORKSPACE,
            text=workspace,
            cache_hint=CacheHint.DYNAMIC,
        ))

        file_reference_set = resolve_file_references(
            self.workspace_root,
            tuple(file_references),
            limits=self.file_reference_limits,
        )
        sections.append(SectionContent(
            kind=SectionKind.FILE_REFERENCE,
            text=file_reference_set.text,
            label="file-references",
            dropped=_drop_labels(file_reference_set.drops),
            cache_hint=CacheHint.DYNAMIC,
        ))

        session_reference_block: SessionReferenceBlock = render_session_references(
            tuple(session_references),
            limits=self.session_reference_limits,
        )
        sections.append(SectionContent(
            kind=SectionKind.SESSION_REFERENCE,
            text=session_reference_block.text,
            label="session-references",
            dropped=_drop_labels(session_reference_block.drops),
            cache_hint=CacheHint.DYNAMIC,
        ))

        if include_time_context:
            terminal_context = terminal
            if terminal_context is None and include_terminal_context and self.env is not None:
                terminal_context = detect_terminal_context(self.env)
            instant = now if now is not None else self.clock.now()
            time_block = build_time_context(
                instant,
                timezone=self.timezone,
                terminal=terminal_context,
            )
            sections.append(SectionContent(
                kind=SectionKind.TIME_CONTEXT,
                text=time_block.render(),
                label="time-context",
                cache_hint=CacheHint.DYNAMIC,
            ))

        developer_text = "\n\n".join(
            str(message) for message in developer_messages if str(message).strip()
        )
        sections.append(SectionContent(
            kind=SectionKind.DEVELOPER_MESSAGES,
            text=developer_text,
            cache_hint=CacheHint.DYNAMIC,
        ))

        return assemble_sections(
            tuple(sections),
            estimator=self.estimator,
            budget=self.budget,
            separator=self.separator,
            dedupe=self.dedupe,
        )
