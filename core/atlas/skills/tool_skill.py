"""Model-facing on-demand Skill loading and contained resource reads.

DSH exposes one ``skill`` tool whose only job is lazy-loading a full skill body
after a cheap catalog listed its name and description.  Atlas already had a
``skill`` invocation path inside the agent orchestrator, but it returned an
opaque string and never exposed bundled resources.  This module supplies the
ToolRegistry-compatible surface the composition root can register:

* ``skill`` — load the instruction body for one model-visible skill, with its
  resource base and static script-risk annotations;
* ``skill_resource`` — read one bundled reference/template through
  :class:`~atlas.skills.resources.SkillResourceGuard`; executable/script files
  require an approval decision before their contents are returned.

The module deliberately performs no registration at import time.  Build the
definitions, then hand them to ``ToolRegistry.register`` (see
:meth:`atlas.skills.tool_surface.ToolSurfaceDefinition.register`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from atlas.skills import SkillInfo, SkillManager
from atlas.skills.activation import current_os
from atlas.skills.rendering import render_skill_catalog, render_skill_content
from atlas.skills.resources import (
    BundledScriptRisk,
    SkillResourceBinary,
    SkillResourceDenied,
    SkillResourceGuard,
    authorize_bundled_script,
    detect_bundled_file_risk,
    guard_for_skill,
    scan_bundled_scripts,
)
from atlas.skills.tool_surface import ToolSurfaceDefinition

__all__ = [
    "build_skill_catalog",
    "build_skill_tools",
    "skill_resource_tool",
    "skill_tool",
]

_SKILL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_DEFAULT_MAX_RESOURCE_BYTES = 512 * 1024
_MAX_RESOURCE_ARG_BYTES = 1024 * 1024


def _json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False)


def _error(message: str, *, code: str, **extra: Any) -> str:
    return _json({"error": message, "code": code, **extra})


def _workspace(
    kwargs: Mapping[str, Any],
    default: Path | str | None = None,
) -> Path:
    for key in ("working_dir", "workspace", "cwd"):
        value = kwargs.get(key)
        if value is not None and str(value).strip():
            return Path(str(value)).expanduser()
    if default is not None and str(default).strip():
        return Path(str(default)).expanduser()
    return Path.cwd()


def _available_tools(
    kwargs: Mapping[str, Any],
    default: Sequence[str] | None = None,
) -> Sequence[str] | None:
    direct = kwargs.get("available_tools")
    if direct is not None:
        return [str(item) for item in direct]
    if default is not None:
        return [str(item) for item in default]
    registry = kwargs.get("registry")
    if registry is None:
        return None
    for attribute in ("get_all_tool_names", "get_tool_names"):
        getter = getattr(registry, attribute, None)
        if callable(getter):
            try:
                return [str(item) for item in getter()]
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                # a broken registry must not gate discovery hard
                return None
    return None


def _os_name(kwargs: Mapping[str, Any], default: str | None = None) -> str:
    value = kwargs.get("os_name")
    if value is not None:
        return str(value)
    if default is not None:
        return str(default)
    return current_os()


def _model_skill(
    manager: SkillManager,
    raw_name: Any,
    kwargs: Mapping[str, Any],
    defaults: Mapping[str, Any] | None = None,
) -> tuple[SkillInfo | None, str | None]:
    """Resolve and gate one skill for the model-facing surface."""
    defaults = defaults or {}
    name = str(raw_name or "").strip()
    if not _SKILL_NAME_RE.fullmatch(name):
        return None, _error(
            f"invalid skill name {name!r}",
            code="invalid_skill_name",
        )
    skill = manager.get_skill(name)
    if skill is None:
        return None, _error(
            f"skill {name!r} is unknown or no longer available",
            code="skill_not_found",
        )
    if skill.disable_model_invocation:
        return None, _error(
            f"model invocation is disabled for skill ({name})",
            code="skill_not_model_invocable",
        )
    evaluation = manager.activation_evaluation(
        name,
        working_dir=_workspace(kwargs, defaults.get("working_dir")),
        available_tools=_available_tools(kwargs, defaults.get("available_tools")),
        os_name=_os_name(kwargs, defaults.get("os_name")),
    )
    if evaluation is not None and not evaluation.active:
        return None, _error(
            f"skill activation conditions are not satisfied ({name})",
            code="skill_conditions_unsatisfied",
            unsatisfied=[check.to_dict() for check in evaluation.unsatisfied],
        )
    return skill, None


def _dependency_blockers(manager: SkillManager, name: str) -> list[dict[str, Any]]:
    try:
        items = manager.preflight_dependencies(name)
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        # diagnostics must not mask the real load path
        return []
    return [item for item in items if item.get("state") != "satisfied"]


def _render_dependency_error(
    name: str,
    blockers: list[dict[str, Any]],
    exc: PermissionError,
) -> str:
    return _error(
        str(exc),
        code="skill_dependencies_blocked",
        skill=name,
        dependencies=blockers,
        guidance=(
            "Satisfy the missing dependency (connect the MCP server, install the "
            "Python package into the active environment, or expose the command on "
            "PATH) and retry. The skill loader never installs dependencies."
        ),
    )


def _resource_risk(
    guard: SkillResourceGuard,
    relative: str,
    *,
    resolved: Any | None = None,
) -> BundledScriptRisk | None:
    try:
        return detect_bundled_file_risk(guard, relative, resolved=resolved)
    except (SkillResourceDenied, OSError):
        return None


def skill_tool(
    manager: SkillManager,
    *,
    toolset: str = "skills",
    scan_risks: bool = True,
    working_dir: Path | str | None = None,
    available_tools: Sequence[str] | None = None,
    os_name: str | None = None,
) -> ToolSurfaceDefinition:
    """The lazy body loader: the DSH ``skill`` tool, Atlas-wired."""
    defaults = {
        "working_dir": working_dir,
        "available_tools": available_tools,
        "os_name": os_name,
    }

    async def load_skill(args: Mapping[str, Any], **kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return _error("skill arguments must be an object", code="invalid_arguments")
        skill, failure = _model_skill(manager, args.get("name"), kwargs, defaults)
        if failure is not None or skill is None:
            return failure or _error("skill lookup failed", code="skill_not_found")
        try:
            body = await manager.activate_for_model(
                skill.name,
                working_dir=_workspace(kwargs, defaults.get("working_dir")),
                available_tools=_available_tools(kwargs, defaults.get("available_tools")),
                os_name=_os_name(kwargs, defaults.get("os_name")),
            )
        except PermissionError as exc:
            blockers = _dependency_blockers(manager, skill.name)
            if blockers:
                return _render_dependency_error(skill.name, blockers, exc)
            return _error(str(exc), code="skill_activation_denied", skill=skill.name)
        except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError, AssertionError) as exc:
            # report, do not crash the turn
            return _error(
                f"skill load failed: {type(exc).__name__}: {exc}",
                code="skill_load_failed",
                skill=skill.name,
            )
        if body is None:
            return _error(
                f"skill {skill.name!r} could not be reloaded from disk",
                code="skill_not_found",
            )
        risks: list[BundledScriptRisk] = []
        if scan_risks:
            try:
                risks = scan_bundled_scripts(guard_for_skill(skill))
            except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError):
                # annotation is advisory, not load-bearing
                risks = []
        return render_skill_content(
            name=skill.name,
            body=body,
            provider=skill.source or "atlas",
            resource_base={"kind": "directory", "path": str(Path(skill.path).parent)},
            risks=risks,
        )

    return ToolSurfaceDefinition(
        name="skill",
        toolset=toolset,
        schema={
            "name": "skill",
            "description": (
                "Load the full instructions for one skill by exact name. Call this "
                "before acting on a task that names or clearly matches a skill in the "
                "session skill catalog. Returns a <skill_content> block containing "
                "the instruction body and the base directory for bundled resources."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact skill name from the available skills list.",
                    },
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        handler=load_skill,
        is_async=True,
        description="Load the full instructions for one skill.",
        emoji="🧩",
        max_result_size_chars=400_000,
    )


def skill_resource_tool(
    manager: SkillManager,
    *,
    approval_service: Any | None = None,
    toolset: str = "skills",
    session_id: str = "skills",
    default_max_bytes: int = _DEFAULT_MAX_RESOURCE_BYTES,
    working_dir: Path | str | None = None,
    available_tools: Sequence[str] | None = None,
    os_name: str | None = None,
) -> ToolSurfaceDefinition:
    """Read one bundled skill resource through the containment fence."""
    defaults = {
        "working_dir": working_dir,
        "available_tools": available_tools,
        "os_name": os_name,
    }

    async def read_resource(args: Mapping[str, Any], **kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return _error("skill resource arguments must be an object", code="invalid_arguments")
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return _error("resource path is required", code="invalid_resource_path")
        skill, failure = _model_skill(manager, args.get("name"), kwargs, defaults)
        if failure is not None or skill is None:
            return failure or _error("skill lookup failed", code="skill_not_found")
        try:
            guard = guard_for_skill(skill)
        except SkillResourceDenied as exc:
            return _json({"error": str(exc), **exc.as_payload()})
        try:
            resolved = guard.resolve(raw_path)
        except SkillResourceDenied as exc:
            return _json({
                "error": str(exc),
                "code": exc.code,
                "skill": skill.name,
                "path": raw_path,
                "reason": exc.reason,
                "blocked_path": exc.blocked_path,
                "requires_approval": False,
            })
        except (ValueError, OSError) as exc:
            return _error(
                f"resource path rejected: {exc}", code="invalid_resource_path",
                skill=skill.name, path=raw_path,
            )
        if not resolved.exists:
            return _error(
                f"resource does not exist: {resolved.relative_path}",
                code="skill_resource_not_found", skill=skill.name,
                path=resolved.relative_path,
            )
        if not resolved.is_file:
            return _error(
                f"resource is not a file: {resolved.relative_path}",
                code="skill_resource_not_file", skill=skill.name,
                path=resolved.relative_path,
            )

        risk = _resource_risk(guard, resolved.relative_path, resolved=resolved)
        approved = True
        if risk is not None:
            approval = await authorize_bundled_script(
                risk,
                approval_service=approval_service,
                session_id=str(kwargs.get("session_id") or session_id),
                tool_name="skill_resource",
                call_id=(
                    str(kwargs["call_id"]) if kwargs.get("call_id") is not None else None
                ),
                timeout=kwargs.get("approval_timeout"),
                path_prefix=str(Path(skill.path).parent),
            )
            approved = approval.approved
            if not approval.approved:
                return _json({
                    "skill": skill.name,
                    "path": resolved.relative_path,
                    "risk": risk.to_dict(),
                    "requires_approval": True,
                    "approved": False,
                    "outcome": approval.outcome,
                    "detail": approval.detail,
                })

        requested = args.get("max_bytes", default_max_bytes)
        try:
            max_bytes = int(requested)
        except (TypeError, ValueError):
            max_bytes = default_max_bytes
        max_bytes = max(1, min(max_bytes, _MAX_RESOURCE_ARG_BYTES))
        try:
            read = guard.read_text(resolved.relative_path, max_bytes=max_bytes)
        except SkillResourceBinary as exc:
            return _json({
                "skill": skill.name,
                "path": resolved.relative_path,
                "binary": True,
                "size": exc.size,
                "content": None,
                "risk": risk.to_dict() if risk is not None else None,
                "requires_approval": False,
                "approved": approved,
            })
        except FileNotFoundError:
            return _error(
                f"resource does not exist: {resolved.relative_path}",
                code="skill_resource_not_found", skill=skill.name,
                path=resolved.relative_path,
            )
        except IsADirectoryError:
            return _error(
                f"resource is not a file: {resolved.relative_path}",
                code="skill_resource_not_file", skill=skill.name,
                path=resolved.relative_path,
            )
        return _json({
            "skill": skill.name,
            "path": read.relative_path,
            "content": read.text,
            "size": read.size,
            "truncated": read.truncated,
            "binary": False,
            "risk": risk.to_dict() if risk is not None else None,
            "requires_approval": False,
            "approved": approved,
        })

    return ToolSurfaceDefinition(
        name="skill_resource",
        toolset=toolset,
        schema={
            "name": "skill_resource",
            "description": (
                "Read one bundled resource file of a skill (references, templates, "
                "scripts) by its path relative to the skill directory. Paths outside "
                "the skill directory are rejected. Reading an executable/script file "
                "requires an approval decision before its contents are returned."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact skill name from the available skills list.",
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Path relative to the skill directory, for example "
                            "'references/style.md' or 'scripts/build.py'."
                        ),
                    },
                    "max_bytes": {
                        "type": "integer",
                        "description": "Optional read cap; defaults to 512 KiB.",
                        "minimum": 1,
                        "maximum": _MAX_RESOURCE_ARG_BYTES,
                    },
                },
                "required": ["name", "path"],
                "additionalProperties": False,
            },
        },
        handler=read_resource,
        is_async=True,
        description="Read one bundled skill resource file.",
        emoji="📎",
        max_result_size_chars=600_000,
    )


def build_skill_tools(
    manager: SkillManager,
    *,
    approval_service: Any | None = None,
    toolset: str = "skills",
    session_id: str = "skills",
    include_resource_tool: bool = True,
    scan_risks: bool = True,
    working_dir: Path | str | None = None,
    available_tools: Sequence[str] | None = None,
    os_name: str | None = None,
) -> list[ToolSurfaceDefinition]:
    """Build the skill tool set without registering it.

    ``working_dir``/``available_tools``/``os_name`` are the default activation
    context.  Per-dispatch keyword arguments still override them, and the live
    ``registry`` keyword is consulted for tool names when no static set is
    supplied.  Wiring:
    ``for definition in build_skill_tools(manager): definition.register(registry)``.
    """
    tools = [skill_tool(
        manager, toolset=toolset, scan_risks=scan_risks,
        working_dir=working_dir, available_tools=available_tools, os_name=os_name,
    )]
    if include_resource_tool:
        tools.append(skill_resource_tool(
            manager, approval_service=approval_service, toolset=toolset,
            session_id=session_id, working_dir=working_dir,
            available_tools=available_tools, os_name=os_name,
        ))
    return tools


def build_skill_catalog(
    manager: SkillManager,
    *,
    working_dir: Path | str | None = None,
    available_tools: Sequence[str] | None = None,
    os_name: str | None = None,
    description_max_length: int = 500,
    incomplete: bool = False,
    update: bool = False,
) -> str:
    """Render the model-visible skill catalog for the current step context."""
    skills = manager.list_model_skills(
        working_dir=working_dir,
        available_tools=available_tools,
        os_name=os_name if os_name is not None else current_os(),
    )
    return render_skill_catalog(
        skills,
        description_max_length=description_max_length,
        incomplete=incomplete,
        update=update,
    )
