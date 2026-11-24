"""Canonical model-facing rendering for Agent Skills.

The shapes mirror DSH's ``skill`` package (``renderSkillContent`` and the
session catalog) so a skill loaded through Atlas reads the same way to a model
as one loaded through DSH: a framed ``<skill_content>`` block with a resource
hint followed by the instruction body verbatim.  Metadata is escaped; the body
is trusted local content and is deliberately not rewritten.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "catalog_entries",
    "escape_attr",
    "escape_text",
    "normalize_description",
    "render_skill_catalog",
    "render_skill_content",
]

_WHITESPACE_RE = re.compile(r"\s+")


def escape_attr(value: str) -> str:
    """Escape a value embedded in a double-quoted framing attribute."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
    )


def escape_text(value: str) -> str:
    """Escape provider-supplied prose embedded inside skill markup."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def normalize_description(value: str, max_length: int | None = 500) -> str:
    """Collapse whitespace and bound a catalog description."""
    text = _WHITESPACE_RE.sub(" ", str(value or "")).strip()
    if max_length is None or max_length <= 0 or len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    return text[: max_length - 3] + "..."


def _resource_hint(
    provider: str,
    resource_base: object,
) -> list[str]:
    if resource_base is None:
        return [
            f'Resources for this skill are managed by provider "{escape_text(provider)}".',
            "Load referenced resources only as needed.",
        ]
    if isinstance(resource_base, str):
        return [
            f"Base directory for this skill: {escape_text(resource_base)}",
            "Resolve relative paths mentioned by this skill against the base directory "
            "before using them. Load referenced resources only as needed.",
        ]
    if isinstance(resource_base, Mapping):
        kind = str(resource_base.get("kind", ""))
        if kind == "directory":
            return [
                f"Base directory for this skill: "
                f"{escape_text(str(resource_base.get('path', '')))}",
                "Resolve relative paths mentioned by this skill against the base directory "
                "before using them. Load referenced resources only as needed.",
            ]
        if kind == "url":
            return [
                f"Base URL for this skill: {escape_text(str(resource_base.get('url', '')))}",
                "Resolve relative URLs mentioned by this skill against the base URL before "
                "using them. Load referenced resources only as needed.",
            ]
        if kind == "opaque":
            return [
                f"Resources for this skill: "
                f"{escape_text(str(resource_base.get('description', '')))}",
                "Load referenced resources only as needed.",
            ]
    return [
        f'Resources for this skill are managed by provider "{escape_text(provider)}".',
        "Load referenced resources only as needed.",
    ]


def _risk_lines(risks: Sequence[object]) -> list[str]:
    """Render static script-risk annotations into the resource hint.

    Only local bundled files are annotated here; the annotation itself never
    executes or reads the file.  Callers decide whether reading such a file
    additionally needs an approval.
    """
    lines: list[str] = []
    for risk in risks:
        if isinstance(risk, Mapping):
            path = str(risk.get("relative_path", ""))
            reasons = risk.get("reasons", ())
        else:
            path = str(getattr(risk, "relative_path", ""))
            reasons = getattr(risk, "reasons", ())
        if not path:
            continue
        detail = ", ".join(str(reason) for reason in reasons)
        lines.append(f"- {escape_text(path)}" + (f" ({escape_text(detail)})" if detail else ""))
    if not lines:
        return []
    return [
        "Bundled executable/script files (reading them requires approval):",
        *lines,
    ]


def render_skill_content(
    *,
    name: str,
    body: str,
    provider: str = "atlas",
    resource_base: object = None,
    risks: Sequence[object] = (),
) -> str:
    """Render one loaded skill for the model.

    The exact shape is shared with the DSH ``skill`` tool result: the name rides
    an escaped attribute, provider-supplied resource prose is escaped, and the
    instruction body is embedded verbatim because it is trusted local content.
    """
    lines: list[str] = [
        f'<skill_content name="{escape_attr(name)}">',
        "<skill_resources>",
        *_resource_hint(provider, resource_base),
        *_risk_lines(risks),
        "</skill_resources>",
        "",
        "<skill_instructions>",
        str(body),
        "</skill_instructions>",
        "</skill_content>",
    ]
    return "\n".join(lines)


def _entry(entry: object) -> tuple[str, str] | None:
    if isinstance(entry, Mapping):
        name = entry.get("name")
        description = entry.get("description", "")
    else:
        name = getattr(entry, "name", None)
        description = getattr(entry, "description", "")
    if not isinstance(name, str) or not name:
        return None
    return name, str(description)


def catalog_entries(
    skills: Iterable[object],
    *,
    description_max_length: int = 500,
) -> list[dict[str, str]]:
    """Project skills into the durable name/description entries a catalog records."""
    entries: list[dict[str, str]] = []
    for skill in skills:
        projected = _entry(skill)
        if projected is None:
            continue
        name, description = projected
        entries.append({
            "name": name,
            "description": normalize_description(description, description_max_length),
        })
    return entries


def render_skill_catalog(
    skills: Iterable[object],
    *,
    description_max_length: int = 500,
    incomplete: bool = False,
    update: bool = False,
) -> str:
    """Render the model-facing ``<available_skills>`` catalog block.

    The caller is responsible for filtering model-visible skills first; this
    function only projects and frames what it is given.  An empty catalog is
    rendered as an explicit empty statement so the model never infers old
    names, and *incomplete* adds the same retry notice DSH publishes.
    """
    entries = catalog_entries(skills, description_max_length=description_max_length)
    if entries:
        header = (
            "The available skill catalog changed. This complete catalog replaces "
            "every earlier available-skills list in this session:"
            if update
            else "A skill is a reusable set of task-specific instructions. "
                 "The following skills are available in this session:"
        )
        lines = [f"- `{name}`: {escape_text(description)}"
                 for name, description in ((item["name"], item["description"]) for item in entries)]
        body = [
            header,
            "",
            "<available_skills>",
            *lines,
            "</available_skills>",
        ]
        if incomplete:
            body.append("")
            body.append(
                "Some skills could not be checked. Only confirmed skills are listed; "
                "discovery will be retried on the next request."
            )
        body.extend([
            "",
            "If the user names a skill, or the task clearly matches a skill's "
            "description, call the `skill` tool with the exact name before acting.",
        ])
    else:
        body = [
            "No skills are currently available through the `skill` tool. "
            "Do not use names from earlier skill catalogs."
            if not incomplete
            else "No skills could be confirmed in this discovery attempt. "
                 "Do not use names from earlier skill catalogs.",
        ]
        if incomplete:
            body.append("Skill discovery will be retried on the next request.")
    return "\n".join(["<system-reminder>", *body, "</system-reminder>"])
