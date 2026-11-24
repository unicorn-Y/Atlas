"""Per-preset persona templates (port of DSH ``persona``).

A persona contributes two ordered system-prompt sections, a prefix and a
suffix, to the prompt the preset's agent runs with. The template grammar is the
same as DSH's: every complete ``{{name}}`` group is interpolated strictly
against the variables the renderer is given. A missing variable is an error,
never an empty string: silently dropping ``{{workspace}}`` would produce a
prompt that lies about what the agent is looking at.

``complete`` makes the prefix the complete system prompt: the suffix and every
other section are suppressed at render. ``include_runtime_context`` records
whether dynamic runtime-context snapshots are shown for this persona's agent
scope.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

PERSONA_PREFIX_SECTION = "deployment:persona-prefix"
PERSONA_SUFFIX_SECTION = "deployment:persona-suffix"

#: DSH renders the prefix before first-party guidance and the suffix after it.
PERSONA_PREFIX_ORDER = 10
PERSONA_SUFFIX_ORDER = 90

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}")
#: Any ``{{…}}`` left after interpolation means a malformed template (for
#: example ``{{ }}`` or an unclosed group); failing loud beats shipping it.
_RESIDUAL_GROUP = re.compile(r"\{\{|\}\}")


class PersonaTemplateError(ValueError):
    """A persona template references a variable the caller did not supply."""


def render_template(text: str, variables: Mapping[str, Any]) -> str:
    """Interpolate a DSH-style persona template strictly.

    Only complete ``{{name}}`` groups are interpolated; single braces are
    literal. Group content is whitespace tolerant, the name must be an
    identifier, and every referenced name must exist in *variables*.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise PersonaTemplateError(f"unknown persona template variable: {name}")
        return str(variables[name])

    rendered = _PLACEHOLDER.sub(replace, text)
    if _RESIDUAL_GROUP.search(_PLACEHOLDER.sub("", text)):
        raise PersonaTemplateError("malformed persona template group")
    return rendered


@dataclass(frozen=True)
class Persona:
    """A preset's identity contribution to the system prompt.

    Field semantics mirror DSH ``@deepseek-ai/dsh-persona``: *prefix* is the
    ``deployment:persona-prefix`` section, *suffix* the section rendered after
    first-party guidance, *complete* makes the prefix the whole system prompt,
    and *include_runtime_context* gates runtime snapshots.
    """

    prefix: str = ""
    suffix: str = ""
    complete: bool = False
    include_runtime_context: bool = True

    def validate(self) -> None:
        for label, value in (("prefix", self.prefix), ("suffix", self.suffix)):
            if not isinstance(value, str):
                raise ValueError(f"persona.{label} must be a string")
        if self.complete and not self.prefix.strip():
            raise ValueError("persona.complete requires a non-empty prefix")
        # Validate the template shape now rather than at first render; a typo
        # should fail preset registration, not someone's run.
        for label, value in (("prefix", self.prefix), ("suffix", self.suffix)):
            if _RESIDUAL_GROUP.search(_PLACEHOLDER.sub("", value)):
                raise ValueError(f"persona.{label} has a malformed template group")

    def render_prefix(self, variables: Mapping[str, Any] | None = None) -> str:
        return render_template(self.prefix, variables or {})

    def render_suffix(self, variables: Mapping[str, Any] | None = None) -> str:
        # A complete persona is the whole prompt; the suffix never renders.
        return "" if self.complete else render_template(self.suffix, variables or {})

    def sections(self, variables: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Ordered prompt sections for the preset's agent scope.

        Empty text drops the section, matching the DSH registry. ``complete``
        drops the suffix outright and carries the marker the prompt assembler
        uses to suppress every other section.
        """
        values = variables or {}
        prefix = self.render_prefix(values)
        sections: list[dict[str, Any]] = []
        if prefix.strip():
            section: dict[str, Any] = {
                "name": PERSONA_PREFIX_SECTION,
                "order": PERSONA_PREFIX_ORDER,
                "text": prefix,
                "include_runtime_context": self.include_runtime_context,
            }
            if self.complete:
                section["complete"] = True
            sections.append(section)
        if not self.complete:
            suffix = self.render_suffix(values)
            if suffix.strip():
                sections.append({
                    "name": PERSONA_SUFFIX_SECTION,
                    "order": PERSONA_SUFFIX_ORDER,
                    "text": suffix,
                })
        return sections

    def as_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "suffix": self.suffix,
            "complete": self.complete,
            "include_runtime_context": self.include_runtime_context,
        }

    @classmethod
    def from_dict(cls, value: Any) -> Persona:
        if value is None:
            return cls()
        if isinstance(value, Persona):
            return value
        if not isinstance(value, dict):
            raise ValueError("persona must be an object")
        persona = cls(
            prefix=str(value.get("prefix") or ""),
            suffix=str(value.get("suffix") or ""),
            complete=bool(value.get("complete", False)),
            include_runtime_context=bool(value.get("include_runtime_context", True)),
        )
        persona.validate()
        return persona


__all__ = [
    "PERSONA_PREFIX_SECTION",
    "PERSONA_SUFFIX_SECTION",
    "Persona",
    "PersonaTemplateError",
    "render_template",
]
