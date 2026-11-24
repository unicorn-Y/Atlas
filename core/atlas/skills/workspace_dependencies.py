"""Workspace dependency preflight for Office/tool skill workflows.

DSH's ``tool-workspace-dependencies`` surfaces a bundled Python/Node/pnpm
payload.  Atlas does not ship that payload; skills use the operator's active
Python environment.  The useful half of the DSH surface is the *preflight*:
tell the model which interpreter it should run scripts with, which Office
libraries are importable, which commands exist, and what to do about each
missing prerequisite — without installing anything or mutating ``PATH``.

This module is a read-only probe.  ``load_workspace_dependencies`` is exposed as
a ToolRegistry-compatible definition and is not registered at import time.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import platform
import shutil
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.skills import SkillManager
from atlas.skills.tool_surface import ToolSurfaceDefinition

__all__ = [
    "OFFICE_PACKAGE_GROUPS",
    "PACKAGE_GROUPS",
    "build_workspace_dependency_tool",
    "preflight_workspace_dependencies",
    "probe_python_package",
    "workspace_dependency_tool",
]

#: Distribution name -> import name -> human purpose.  The versions are the
#: set DSH's bundled Office payload ships and the ones Atlas' own Office skills
#: expect to find in the active environment.
_OFFICE_PACKAGES: tuple[tuple[str, str, str], ...] = (
    ("python-docx", "docx", "Word .docx authoring and validation"),
    ("python-pptx", "pptx", "PowerPoint .pptx authoring and validation"),
    ("openpyxl", "openpyxl", "Excel .xlsx read/write"),
    ("XlsxWriter", "xlsxwriter", "Excel .xlsx authoring"),
    ("Pillow", "PIL", "image handling for Office documents"),
    ("lxml", "lxml", "OOXML XML parsing and validation"),
    ("pypdf", "pypdf", "PDF inspection and merging"),
    ("reportlab", "reportlab", "PDF generation"),
)

PACKAGE_GROUPS: dict[str, tuple[str, ...]] = {
    "office": tuple(item[0] for item in _OFFICE_PACKAGES),
    "docx": ("python-docx", "lxml", "Pillow"),
    "pptx": ("python-pptx", "lxml", "Pillow"),
    "xlsx": ("openpyxl", "XlsxWriter", "lxml"),
    "pdf": ("pypdf", "reportlab", "Pillow"),
}

OFFICE_PACKAGE_GROUPS = PACKAGE_GROUPS

_PACKAGE_META: dict[str, tuple[str, str]] = {
    distribution: (import_name, purpose)
    for distribution, import_name, purpose in _OFFICE_PACKAGES
}

_INSTALL_GUIDANCE = (
    "Ask the user to install {distribution} into the active Python environment "
    "(python -m pip install {distribution}), or point the skill workflow at an "
    "environment where it is already importable. Atlas does not install packages "
    "without an explicit approval."
)


@dataclass(frozen=True)
class PackageProbe:
    distribution: str
    import_name: str
    purpose: str
    state: str
    detected: str | None
    guidance: str

    @property
    def satisfied(self) -> bool:
        return self.state == "satisfied"

    def to_dict(self) -> dict[str, Any]:
        return {
            "distribution": self.distribution,
            "import_name": self.import_name,
            "purpose": self.purpose,
            "state": self.state,
            "detected": self.detected,
            "satisfied": self.satisfied,
            "guidance": self.guidance,
        }


def _distribution_name(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, Mapping):
        raw = value.get("distribution", value.get("name"))
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _import_name_for(distribution: str, override: object = None) -> str:
    if isinstance(override, str) and override.strip():
        return override.strip()
    if distribution in _PACKAGE_META:
        return _PACKAGE_META[distribution][0]
    return distribution.replace("-", "_")


def probe_python_package(distribution: str, *, import_name: str | None = None) -> PackageProbe:
    """Probe one distribution/import pair without importing its code."""
    if not isinstance(distribution, str) or not distribution.strip():
        raise ValueError("package distribution must be a non-empty string")
    distribution = distribution.strip()
    import_name = _import_name_for(distribution, import_name)
    purpose = _PACKAGE_META.get(distribution, ("", ""))[1]
    version: str | None = None
    try:
        version = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        version = None
    except (ImportError, ValueError):
        version = None
    if version is None:
        try:
            spec = importlib.util.find_spec(import_name)
        except (ImportError, ValueError, ModuleNotFoundError):
            spec = None
        if spec is not None:
            state = "satisfied"
            detected = f"importable as {import_name} (version unknown)"
        else:
            state = "missing"
            detected = None
    else:
        state = "satisfied"
        detected = version
    guidance = "" if state == "satisfied" else _INSTALL_GUIDANCE.format(
        distribution=distribution,
    )
    return PackageProbe(
        distribution=distribution,
        import_name=import_name,
        purpose=purpose,
        state=state,
        detected=detected,
        guidance=guidance,
    )


def _probe_command(command: str) -> dict[str, Any]:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command dependency must be a non-empty string")
    command = command.strip()
    path = shutil.which(command)
    satisfied = path is not None
    return {
        "name": command,
        "state": "satisfied" if satisfied else "missing",
        "detected": path,
        "satisfied": satisfied,
        "guidance": "" if satisfied else (
            f"Expose {command!r} on PATH or configure the tool that needs it; "
            "Atlas does not modify PATH or install command-line tools."
        ),
    }


def _dependency_guidance(item: Mapping[str, Any]) -> str:
    kind = str(item.get("kind", ""))
    name = str(item.get("name", ""))
    if kind == "mcp_servers":
        return (
            f"Connect or configure the MCP server {name!r} (configured but "
            "disconnected servers count as missing), then retry."
        )
    if kind == "python_packages":
        return _INSTALL_GUIDANCE.format(distribution=name)
    if kind == "commands":
        return (
            f"Expose {name!r} on PATH or point the workflow at an environment "
            "where the command exists; Atlas does not modify PATH."
        )
    if kind == "skills":
        return (
            f"Register and activate the required skill {name!r} before using "
            "the current skill."
        )
    return f"Provide the declared {kind or 'unknown'} dependency {name!r}."


def _skill_dependency_items(
    manager: SkillManager | Any,
    skill_name: str,
    errors: list[str],
) -> list[dict[str, Any]]:
    if manager is None:
        errors.append(
            f"skill dependency preflight for {skill_name!r} requires a live SkillManager"
        )
        return []
    skill = manager.get_skill(skill_name)
    if skill is None:
        errors.append(f"skill {skill_name!r} is not available")
        return []
    try:
        items = manager.preflight_dependencies(skill_name)
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError,
            RuntimeError) as exc:
        # probe returns diagnostics, never raises
        errors.append(f"skill dependency preflight failed: {type(exc).__name__}: {exc}")
        return []
    result: list[dict[str, Any]] = []
    for item in items:
        state = str(item.get("state", "unknown"))
        result.append({
            "kind": str(item.get("kind", "unknown")),
            "name": str(item.get("name", "")),
            "state": state,
            "satisfied": state == "satisfied",
            "detected": item.get("detected"),
            "source": item.get("source"),
            "blocking_reason": item.get("blocking_reason"),
            "guidance": "" if state == "satisfied" else _dependency_guidance(item),
        })
    return result


def preflight_workspace_dependencies(
    *,
    groups: str | Iterable[str] | None = None,
    packages: str | Iterable[str | Mapping[str, Any]] | None = None,
    commands: str | Iterable[str] | None = None,
    skill: str | None = None,
    manager: SkillManager | Any | None = None,
    python_executable: str | Path | None = None,
) -> dict[str, Any]:
    """Inspect Python packages, commands, and a skill's dependency contract.

    Returns a JSON-friendly report.  ``ready`` is true only when every probed
    prerequisite is satisfied and no probe-level error was recorded.  The
    function performs no installation, no ``PATH`` mutation, and no network
    access.
    """
    errors: list[str] = []
    if isinstance(groups, str):
        requested_groups: tuple[str, ...] = (groups,)
    elif groups is None:
        requested_groups = ()
    else:
        requested_groups = tuple(str(group) for group in groups)

    requested: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for group in requested_groups:
        if group not in PACKAGE_GROUPS:
            errors.append(
                f"unknown package group {group!r}; known groups: "
                + ", ".join(sorted(PACKAGE_GROUPS))
            )
            continue
        for distribution in PACKAGE_GROUPS[group]:
            if distribution not in seen:
                seen.add(distribution)
                requested.append((distribution, None))

    if isinstance(packages, str):
        package_values: tuple[object, ...] = (packages,)
    elif packages is None:
        package_values = ()
    else:
        package_values = tuple(packages)
    for value in package_values:
        distribution = _distribution_name(value)
        if distribution is None:
            errors.append(f"invalid package probe {value!r}")
            continue
        override = (
            value.get("import", value.get("import_name"))
            if isinstance(value, Mapping) else None
        )
        if distribution not in seen:
            seen.add(distribution)
            requested.append((distribution, override if isinstance(override, str) else None))

    package_probes: list[dict[str, Any]] = []
    for distribution, override in requested:
        try:
            package_probes.append(probe_python_package(
                distribution, import_name=override,
            ).to_dict())
        except ValueError as exc:
            errors.append(str(exc))

    if isinstance(commands, str):
        command_values: tuple[str, ...] = (commands,)
    elif commands is None:
        command_values = ()
    else:
        command_values = tuple(str(command) for command in commands)
    command_probes: list[dict[str, Any]] = []
    for command in command_values:
        try:
            command_probes.append(_probe_command(command))
        except ValueError as exc:
            errors.append(str(exc))

    skill_items: list[dict[str, Any]] = []
    if skill:
        skill_items = _skill_dependency_items(manager, skill, errors)

    missing = [
        *[probe for probe in package_probes if not probe["satisfied"]],
        *[probe for probe in command_probes if not probe["satisfied"]],
        *[item for item in skill_items if not item["satisfied"]],
    ]
    guidance: list[str] = []
    for item in missing:
        text = str(item.get("guidance") or "")
        if text and text not in guidance:
            guidance.append(text)
    for error in errors:
        if error not in guidance:
            guidance.append(error)

    executable = Path(python_executable or sys.executable)
    return {
        "ready": not missing and not errors,
        "python": {
            "executable": str(executable),
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
        },
        "groups": {
            group: list(PACKAGE_GROUPS.get(group, ()))
            for group in requested_groups
        },
        "packages": package_probes,
        "commands": command_probes,
        "skill_dependencies": skill_items,
        "missing": missing,
        "guidance": guidance,
        "errors": errors,
        "notes": [
            "This preflight is read-only: it does not install packages, change "
            "PATH, or modify the active environment.",
            "Use the reported Python executable for Office scripts; do not search "
            "for a different system Python unless the user or workspace asks for it.",
        ],
    }


def workspace_dependency_tool(
    manager: SkillManager | Any | None = None,
    *,
    toolset: str = "skills",
    python_executable: str | Path | None = None,
) -> ToolSurfaceDefinition:
    """The ``load_workspace_dependencies`` preflight tool definition."""

    def load_dependencies(args: Mapping[str, Any], **_kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return json.dumps(
                {"error": "arguments must be an object", "code": "invalid_arguments"},
                ensure_ascii=False,
            )
        report = preflight_workspace_dependencies(
            groups=args.get("groups"),
            packages=args.get("packages"),
            commands=args.get("commands"),
            skill=args.get("skill") if isinstance(args.get("skill"), str) else None,
            manager=manager,
            python_executable=python_executable,
        )
        return json.dumps(report, ensure_ascii=False)

    return ToolSurfaceDefinition(
        name="load_workspace_dependencies",
        toolset=toolset,
        schema={
            "name": "load_workspace_dependencies",
            "description": (
                "Check which Python executable and Office/tool prerequisites are "
                "available for the current workspace, and get guidance for each "
                "missing dependency. Pass an optional skill name to include that "
                "skill's declared dependency contract. Read-only: it never installs "
                "packages or changes PATH."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "groups": {
                        "type": "array",
                        "description": "Package groups to probe.",
                        "items": {
                            "type": "string",
                            "enum": sorted(PACKAGE_GROUPS),
                        },
                    },
                    "packages": {
                        "type": "array",
                        "description": (
                            "Extra Python distribution names to probe, for example "
                            "'python-docx'."
                        ),
                        "items": {"type": "string"},
                    },
                    "commands": {
                        "type": "array",
                        "description": "Command names to resolve on PATH.",
                        "items": {"type": "string"},
                    },
                    "skill": {
                        "type": "string",
                        "description": "Optional skill whose dependency contract to include.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        handler=load_dependencies,
        is_async=False,
        description="Preflight Office/tool dependencies for the workspace.",
        emoji="🧪",
        max_result_size_chars=200_000,
    )


def build_workspace_dependency_tool(
    manager: SkillManager | Any | None = None,
    *,
    toolset: str = "skills",
    python_executable: str | Path | None = None,
) -> ToolSurfaceDefinition:
    """Alias used by the composition root; mirrors ``build_skill_tools``."""
    return workspace_dependency_tool(
        manager, toolset=toolset, python_executable=python_executable,
    )
