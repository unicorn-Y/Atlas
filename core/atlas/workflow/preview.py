"""Bounded static preview for the workflow confirmation window.

The confirmation must show the script and its phase timeline before anything
executes.  This module reads only the source text (plus the DSL parser, which
is pure and already runs before a DSL workflow executes); it never spawns a
subagent, compiles TypeScript, or touches the workspace.
"""

from __future__ import annotations

import re
from typing import Any

from .script import ScriptError, parse_script

__all__ = ["build_workflow_preview"]

MAX_PREVIEW_SCRIPT_BYTES = 200_000
MAX_PREVIEW_PHASES = 64
MAX_PREVIEW_STEPS = 256

_TS_PHASE_RE = re.compile(r"""\bphase\(\s*["'`]([^"'`\n]{1,160})["'`]\s*\)""")
_TS_AGENT_RE = re.compile(r"""\bagent\(\s*["'`]([^"'`\n]{1,160})["'`]""")
_TS_ASK_RE = re.compile(r"\.ask\s*(?:<[^>]{0,400}>)?\s*\(")


def _bounded_script(source: str) -> tuple[str, bool]:
    encoded = source.encode("utf-8")
    if len(encoded) <= MAX_PREVIEW_SCRIPT_BYTES:
        return source, False
    truncated = encoded[:MAX_PREVIEW_SCRIPT_BYTES].decode("utf-8", errors="ignore")
    return truncated, True


def _dsl_preview(source: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        plan = parse_script(source, args=args or None)
    except (ScriptError, ValueError, TypeError):
        # A broken script never reaches the window in ZCode; callers can still
        # render a lightweight source-only preview if they choose to.
        return {"phases": [], "steps": [], "valid": False}
    phases: list[dict[str, Any]] = []
    for title in plan.phases[:MAX_PREVIEW_PHASES]:
        phases.append({
            "title": title,
            "nodes": [node["id"] for node in plan.nodes if node.get("phase") == title][:MAX_PREVIEW_STEPS],
        })
    steps = [
        {"id": node["id"], "title": node.get("goal", "")[:160], "phase": node.get("phase")}
        for node in plan.nodes[:MAX_PREVIEW_STEPS]
    ]
    return {"phases": phases, "steps": steps, "valid": True}


def _typescript_preview(source: str) -> dict[str, Any]:
    phases = list(dict.fromkeys(_TS_PHASE_RE.findall(source)))[:MAX_PREVIEW_PHASES]
    agent_names = list(dict.fromkeys(_TS_AGENT_RE.findall(source)))[:MAX_PREVIEW_STEPS]
    asks = len(_TS_ASK_RE.findall(source))
    return {
        "phases": [{"title": title, "nodes": []} for title in phases],
        "steps": [{"id": f"agent:{index + 1}", "title": name, "phase": None}
                  for index, name in enumerate(agent_names)],
        "asks": asks,
        "valid": True,
    }


def build_workflow_preview(
    *,
    name: str,
    source: str,
    language: str,
    script_path: str | None = None,
    saved: dict[str, Any] | None = None,
    args: dict[str, Any] | None = None,
    max_concurrency: int | None = None,
    subagent_model: str | None = None,
    predecessor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the display payload the confirmation window draws.

    Fields are bounded because the payload rides the approval event and is
    persisted with the run's transcript.
    """

    script, truncated = _bounded_script(source)
    static = (
        _typescript_preview(source)
        if str(language or "").lower() == "typescript"
        else _dsl_preview(source, args or {})
    )
    phases = static.get("phases") or []
    preview: dict[str, Any] = {
        "kind": "workflow",
        "name": str(name or "")[:160] or "Workflow",
        "language": "typescript" if str(language or "").lower() == "typescript" else "dsl",
        "phaseCount": len(phases),
        "phases": phases,
        "steps": static.get("steps") or [],
        "asks": static.get("asks", len(static.get("steps") or [])),
        "valid": bool(static.get("valid")),
        "script": script,
        "scriptTruncated": truncated,
        "scriptPath": script_path,
        "saved": saved,
        "args": dict(args or {}),
        "maxConcurrency": max_concurrency,
        "subagentModel": subagent_model,
        "predecessor": predecessor,
    }
    return preview