"""Workspace dependency discovery and the controlled script-execution boundary.

This is Atlas' implementation of DSH's ``tool-workspace-dependencies`` surface,
split into the two halves that surface conflates:

1. **Discovery / preflight (read-only).**  ``discover_workspace_dependencies``
   walks a workspace for known manifests (``package.json``,
   ``pyproject.toml``, ``requirements*.txt``, ``uv.lock``, ``poetry.lock``,
   ``Pipfile``, ``setup.cfg``, ``setup.py`` metadata, ``Cargo.toml``,
   ``go.mod``, ``composer.json``, ``Gemfile``, ``Makefile``), parses each one
   defensively inside byte/depth/file caps, records a SHA-256 digest, and
   returns declared dependencies and scripts as structured data.  Nothing is
   imported, installed or executed — ``setup.py`` is explicitly recorded but
   never run.
2. **Execution (explicit authorization required).**  ``run_workspace_script``
   is the only function here that starts a process.  It refuses to run without
   a caller-supplied approval callback, builds an argv (never a shell string),
   rejects shell operators and inline-code flags, confines the working
   directory and every script-path argument to the workspace, scrubs
   credential-shaped environment variables, applies a bounded timeout and
   truncates captured output.

The previous implementation lived in :mod:`atlas.skills.workspace_dependencies`;
that module is now a thin re-export so there is exactly one copy of this logic.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from atlas.skills.tool_surface import ToolSurfaceDefinition

log = structlog.get_logger()

__all__ = [
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_SCRIPT_TIMEOUT_SECONDS",
    "MAX_MANIFEST_BYTES",
    "MAX_SCRIPT_TIMEOUT_SECONDS",
    "OFFICE_PACKAGE_GROUPS",
    "PACKAGE_GROUPS",
    "ManifestInfo",
    "PackageProbe",
    "ScriptEntry",
    "ScriptExecutionRequest",
    "ScriptExecutionResult",
    "WorkspaceDependenciesReport",
    "WorkspaceExecutionDeniedError",
    "WorkspaceExecutionError",
    "build_workspace_dependency_tool",
    "discover_workspace_dependencies",
    "preflight_workspace_dependencies",
    "probe_python_package",
    "run_workspace_script",
    "scrubbed_script_env",
    "workspace_dependency_run_tool",
    "workspace_dependency_tool",
]

# ---------------------------------------------------------------------------
# Package preflight (unchanged contract, single copy)
# ---------------------------------------------------------------------------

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
    manager: Any,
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


# ---------------------------------------------------------------------------
# Manifest discovery (read-only, bounded)
# ---------------------------------------------------------------------------

MAX_MANIFEST_BYTES = 1024 * 1024
_DEFAULT_MAX_DEPTH = 3
_DEFAULT_MAX_MANIFESTS = 64
_MAX_DEPENDENCIES = 500
_MAX_SCRIPTS = 200
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist",
    "build", "target", ".next", ".nuxt", ".idea", ".vscode",
})

_MANIFEST_KINDS: dict[str, str] = {
    "package.json": "npm",
    "pyproject.toml": "python",
    "uv.lock": "python",
    "poetry.lock": "python",
    "Pipfile": "python",
    "Pipfile.lock": "python",
    "setup.cfg": "python",
    "setup.py": "python",
    "Cargo.toml": "rust",
    "go.mod": "go",
    "composer.json": "php",
    "Gemfile": "ruby",
    "Makefile": "make",
}

#: Manifests whose script declarations this boundary can actually run.
_EXECUTABLE_SCRIPT_KINDS = frozenset({"npm"})

_REQUIREMENTS_NAME = re.compile(r"^(?:-r|--requirement|-c|--constraint)\b")
_REQUIREMENT_SPEC = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?")
_GEM_DECL = re.compile(r"""^\s*gem\s+['"]([^'"]+)['"]""")
_MAKE_TARGET = re.compile(r"^([A-Za-z0-9_./-]+)\s*:(?!=)")
_SHELL_OPERATOR = re.compile(r"[;&|<>`\r\n]|\$\(")
_SHELLS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "cmd", "cmd.exe", "command.com",
    "powershell", "powershell.exe", "pwsh", "pwsh.exe",
})
_INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "--execute"})
_SECRET_ENV = re.compile(
    r"(?:^|_)(?:API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|"
    r"PRIVATE_?KEY|SESSION|AUTH|COOKIE|DSN)(?:_|$)",
    re.IGNORECASE,
)
_SECRET_ENV_PREFIXES = (
    "AWS_", "AZURE_", "GOOGLE_APPLICATION_", "OPENAI_", "ANTHROPIC_",
    "DEEPSEEK_", "OPENROUTER_", "HF_", "GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN",
)
_ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP",
    "TMPDIR", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL",
    "LC_CTYPE", "TZ", "COMSPEC", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
)

DEFAULT_SCRIPT_TIMEOUT_SECONDS = 30.0
MAX_SCRIPT_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024


class WorkspaceExecutionError(ValueError):
    """The requested script cannot run under this boundary."""

    def __init__(self, message: str, *, code: str = "execution_refused") -> None:
        super().__init__(message)
        self.code = code


class WorkspaceExecutionDeniedError(PermissionError):
    """No explicit authorization was granted for the requested execution."""


@dataclass(frozen=True)
class ManifestInfo:
    kind: str
    path: str
    digest: str
    size: int
    name: str = ""
    version: str = ""
    package_manager: str = ""
    dependencies: tuple[dict[str, str], ...] = ()
    scripts: tuple[dict[str, str], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "path": self.path, "digest": self.digest,
            "size": self.size, "name": self.name, "version": self.version,
            "package_manager": self.package_manager,
            "dependencies": [dict(item) for item in self.dependencies],
            "scripts": [dict(item) for item in self.scripts],
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ScriptEntry:
    name: str
    command: str
    manifest_kind: str
    manifest_path: str
    runnable: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "command": self.command,
            "manifest_kind": self.manifest_kind, "manifest_path": self.manifest_path,
            "runnable": self.runnable, "reason": self.reason,
        }


@dataclass(frozen=True)
class WorkspaceDependenciesReport:
    workspace: str
    manifests: tuple[ManifestInfo, ...] = ()
    scripts: tuple[ScriptEntry, ...] = ()
    package_managers: tuple[str, ...] = ()
    errors: tuple[dict[str, str], ...] = ()
    truncated: bool = False
    python: Mapping[str, str] = field(default_factory=dict)
    limits: Mapping[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "manifests": [item.to_dict() for item in self.manifests],
            "scripts": [item.to_dict() for item in self.scripts],
            "package_managers": list(self.package_managers),
            "errors": [dict(item) for item in self.errors],
            "truncated": self.truncated,
            "python": dict(self.python),
            "limits": dict(self.limits),
            "notes": [
                "Discovery is read-only: nothing is installed, imported or executed.",
                "Scripts are listed for review only; running one requires the "
                "controlled execution boundary with an explicit approval.",
            ],
        }


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _bounded_text(raw: bytes) -> str:
    return raw.decode("utf-8-sig", errors="replace")


def _load_toml(text: str) -> dict[str, Any]:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 fallback
        import tomli as tomllib  # type: ignore[no-redef]
    parsed = tomllib.loads(text)
    return parsed if isinstance(parsed, dict) else {}


def _dep(name: str, spec: str = "", group: str = "runtime") -> dict[str, str]:
    return {"name": name.strip(), "spec": spec.strip(), "group": group}


def _parse_package_json(text: str) -> dict[str, Any]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("package.json must be a JSON object")
    deps: list[dict[str, str]] = []
    for group, key in (("runtime", "dependencies"), ("dev", "devDependencies"),
                       ("peer", "peerDependencies"), ("optional", "optionalDependencies")):
        values = data.get(key)
        if isinstance(values, Mapping):
            for name, spec in list(values.items())[:_MAX_DEPENDENCIES]:
                deps.append(_dep(str(name), str(spec), group))
    scripts = data.get("scripts")
    scripts = scripts if isinstance(scripts, Mapping) else {}
    package_manager = data.get("packageManager")
    workspaces = data.get("workspaces")
    if isinstance(workspaces, Mapping):
        workspaces = workspaces.get("packages")
    return {
        "name": str(data.get("name") or ""),
        "version": str(data.get("version") or ""),
        "package_manager": str(package_manager or "")[:64],
        "dependencies": deps[:_MAX_DEPENDENCIES],
        "scripts": [
            {"name": str(name)[:200], "command": str(command)[:2000]}
            for name, command in list(scripts.items())[:_MAX_SCRIPTS]
        ],
        "metadata": {
            "private": bool(data.get("private", False)),
            "workspaces": [str(item)[:200] for item in workspaces[:50]]
            if isinstance(workspaces, list) else [],
        },
    }


def _parse_pyproject(text: str) -> dict[str, Any]:
    data = _load_toml(text)
    project = data.get("project") if isinstance(data.get("project"), Mapping) else {}
    poetry = (
        data.get("tool", {}).get("poetry", {})
        if isinstance(data.get("tool"), Mapping) else {}
    )
    poetry = poetry if isinstance(poetry, Mapping) else {}
    deps: list[dict[str, str]] = []
    for spec in project.get("dependencies") or []:
        if isinstance(spec, str):
            match = _REQUIREMENT_SPEC.match(spec.strip())
            if match:
                deps.append(_dep(match.group(1), spec))
    optional = project.get("optional-dependencies")
    if isinstance(optional, Mapping):
        for group, specs in optional.items():
            for spec in specs if isinstance(specs, list) else []:
                if isinstance(spec, str):
                    match = _REQUIREMENT_SPEC.match(spec.strip())
                    if match:
                        deps.append(_dep(match.group(1), spec, str(group)[:100]))
    poetry_deps = poetry.get("dependencies")
    if isinstance(poetry_deps, Mapping):
        for name, spec in list(poetry_deps.items())[:_MAX_DEPENDENCIES]:
            if str(name).lower() == "python":
                continue
            deps.append(_dep(str(name), str(spec), "poetry"))
    scripts = project.get("scripts") if isinstance(project.get("scripts"), Mapping) else {}
    return {
        "name": str(project.get("name") or poetry.get("name") or ""),
        "version": str(project.get("version") or poetry.get("version") or ""),
        "dependencies": deps[:_MAX_DEPENDENCIES],
        "scripts": [
            {"name": str(name)[:200], "command": str(target)[:2000]}
            for name, target in list(scripts.items())[:_MAX_SCRIPTS]
        ],
        "metadata": {
            "requires_python": str(project.get("requires-python") or ""),
            "build_backend": str(
                (data.get("build-system") or {}).get("build-backend") or ""
            ) if isinstance(data.get("build-system"), Mapping) else "",
        },
    }


def _parse_requirements(text: str) -> dict[str, Any]:
    deps: list[dict[str, str]] = []
    for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or _REQUIREMENTS_NAME.match(entry):
            continue
        if entry.startswith(("-", "git+", "http://", "https://", "file:")):
            continue
        match = _REQUIREMENT_SPEC.match(entry)
        if match:
            deps.append(_dep(match.group(1), entry))
    return {"dependencies": deps[:_MAX_DEPENDENCIES], "scripts": []}


def _parse_toml_lock(text: str, *, names_key: str) -> dict[str, Any]:
    data = _load_toml(text)
    packages = data.get(names_key)
    deps: list[dict[str, str]] = []
    if isinstance(packages, list):
        for item in packages[:_MAX_DEPENDENCIES]:
            if isinstance(item, Mapping) and item.get("name"):
                deps.append(_dep(str(item["name"]), str(item.get("version") or ""), "locked"))
    elif isinstance(packages, Mapping):
        for name, spec in list(packages.items())[:_MAX_DEPENDENCIES]:
            value = spec if isinstance(spec, str) else str(
                spec.get("version", "") if isinstance(spec, Mapping) else ""
            )
            deps.append(_dep(str(name), value, "locked"))
    return {"dependencies": deps[:_MAX_DEPENDENCIES], "scripts": []}


def _parse_setup_cfg(text: str) -> dict[str, Any]:
    import configparser

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise ValueError(f"invalid setup.cfg: {exc}") from exc
    name = parser.get("metadata", "name", fallback="")
    version = parser.get("metadata", "version", fallback="")
    raw = parser.get("options", "install_requires", fallback="")
    deps: list[dict[str, str]] = []
    for line in raw.splitlines():
        entry = line.strip()
        if not entry:
            continue
        match = _REQUIREMENT_SPEC.match(entry)
        if match:
            deps.append(_dep(match.group(1), entry))
    return {
        "name": name, "version": version,
        "dependencies": deps[:_MAX_DEPENDENCIES], "scripts": [],
        "metadata": {"note": "setup.cfg parsed as data; setup.py is never executed"},
    }


def _parse_go_mod(text: str) -> dict[str, Any]:
    module = ""
    deps: list[dict[str, str]] = []
    in_require = False
    for line in text.splitlines():
        entry = line.strip()
        if entry.startswith("module "):
            module = entry.split(None, 1)[1].strip().strip('"')
        elif entry.startswith("require ("):
            in_require = True
        elif in_require and entry == ")":
            in_require = False
        elif in_require and entry and not entry.startswith("//"):
            parts = entry.split()
            if parts:
                deps.append(_dep(parts[0], parts[1] if len(parts) > 1 else "", "module"))
        elif entry.startswith("require ") and not entry.startswith("require ("):
            parts = entry.split()
            if len(parts) >= 2:
                deps.append(_dep(parts[1], parts[2] if len(parts) > 2 else "", "module"))
    return {"name": module, "dependencies": deps[:_MAX_DEPENDENCIES], "scripts": []}


def _parse_cargo(text: str) -> dict[str, Any]:
    data = _load_toml(text)
    package = data.get("package") if isinstance(data.get("package"), Mapping) else {}
    deps: list[dict[str, str]] = []
    for group in ("dependencies", "dev-dependencies", "build-dependencies"):
        values = data.get(group)
        if isinstance(values, Mapping):
            for name, spec in list(values.items())[:_MAX_DEPENDENCIES]:
                deps.append(_dep(str(name), str(spec), group))
    return {
        "name": str(package.get("name") or ""),
        "version": str(package.get("version") or ""),
        "dependencies": deps[:_MAX_DEPENDENCIES], "scripts": [],
    }


def _parse_composer(text: str) -> dict[str, Any]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("composer.json must be a JSON object")
    deps: list[dict[str, str]] = []
    for group in ("require", "require-dev"):
        values = data.get(group)
        if isinstance(values, Mapping):
            for name, spec in list(values.items())[:_MAX_DEPENDENCIES]:
                deps.append(_dep(str(name), str(spec), group))
    scripts = data.get("scripts") if isinstance(data.get("scripts"), Mapping) else {}
    return {
        "name": str(data.get("name") or ""),
        "dependencies": deps[:_MAX_DEPENDENCIES],
        "scripts": [
            {"name": str(name)[:200], "command": str(value)[:2000]}
            for name, value in list(scripts.items())[:_MAX_SCRIPTS]
        ],
    }


def _parse_gemfile(text: str) -> dict[str, Any]:
    deps = [
        _dep(match.group(1), "", "gem")
        for match in map(_GEM_DECL.match, text.splitlines()) if match
    ]
    return {"dependencies": deps[:_MAX_DEPENDENCIES], "scripts": []}


def _parse_makefile(text: str) -> dict[str, Any]:
    targets: list[dict[str, str]] = []
    for line in text.splitlines():
        match = _MAKE_TARGET.match(line)
        if match and not match.group(1).startswith("."):
            targets.append({"name": match.group(1)[:200], "command": f"make {match.group(1)}"})
    return {"dependencies": [], "scripts": targets[:_MAX_SCRIPTS]}


def _parse_manifest(kind: str, filename: str, text: str) -> dict[str, Any]:
    if kind == "npm":
        return _parse_package_json(text)
    if filename == "pyproject.toml":
        return _parse_pyproject(text)
    if filename.startswith("requirements") and filename.endswith(".txt"):
        return _parse_requirements(text)
    if filename == "uv.lock":
        return _parse_toml_lock(text, names_key="package")
    if filename == "poetry.lock":
        return _parse_toml_lock(text, names_key="package")
    if filename in {"Pipfile", "Pipfile.lock"}:
        return _parse_toml_lock(text, names_key="packages" if filename == "Pipfile" else "default")
    if filename == "setup.cfg":
        return _parse_setup_cfg(text)
    if filename == "setup.py":
        return {"dependencies": [], "scripts": [],
                "metadata": {"note": "setup.py is code; recorded but never executed"}}
    if filename == "go.mod":
        return _parse_go_mod(text)
    if filename == "Cargo.toml":
        return _parse_cargo(text)
    if filename == "composer.json":
        return _parse_composer(text)
    if filename == "Gemfile":
        return _parse_gemfile(text)
    if filename == "Makefile":
        return _parse_makefile(text)
    return {"dependencies": [], "scripts": []}


def _manifest_filename(path: Path) -> str | None:
    name = path.name
    if name in _MANIFEST_KINDS:
        return name
    if name.startswith("requirements") and name.endswith(".txt"):
        return name
    if name.startswith("requirements-") and name.endswith(".in"):
        return name
    return None


def _kind_for(filename: str) -> str:
    if filename.startswith("requirements"):
        return "python"
    return _MANIFEST_KINDS.get(filename, "python")


def _walk_manifests(
    root: Path, *, max_depth: int, max_manifests: int,
) -> tuple[list[Path], bool]:
    found: list[Path] = []
    truncated = False
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        if depth > max_depth:
            truncated = True
            continue
        try:
            entries = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name not in _SKIP_DIRS:
                        subdirs.append(entry)
                    continue
                if not entry.is_file():
                    continue
            except OSError:
                continue
            if _manifest_filename(entry) is not None:
                if len(found) >= max_manifests:
                    truncated = True
                    break
                found.append(entry)
        for subdir in reversed(subdirs):
            stack.append((subdir, depth + 1))
    return found, truncated


def _script_reason(entry: ScriptEntry) -> tuple[bool, str]:
    """Whether this declared script may be offered to the execution boundary."""
    if entry.manifest_kind not in _EXECUTABLE_SCRIPT_KINDS:
        return False, (
            f"{entry.manifest_kind} scripts are not executed by this boundary; "
            "review them with the manifest's own runner"
        )
    if not entry.command.strip():
        return False, "script has an empty command"
    if _SHELL_OPERATOR.search(entry.command):
        return False, "shell operators are not permitted (no shell interpolation)"
    tokens = _split_script(entry.command)
    if not tokens:
        return False, "script command is empty after parsing"
    head = Path(tokens[0].strip("'\"")).name.lower()
    if head in _SHELLS:
        return False, "script invokes a shell interpreter"
    if any(token in _INLINE_CODE_FLAGS for token in tokens[1:]):
        return False, "inline code flags (-c/-e) are not permitted"
    return True, ""


def _split_script(command: str) -> list[str]:
    """Split a declared script into argv with the runtime's Windows-safe splitter."""
    from atlas.runtime.hooks import _split_command

    return _split_command(command)


def discover_workspace_dependencies(
    workspace: str | Path,
    *,
    max_depth: int = _DEFAULT_MAX_DEPTH,
    max_manifests: int = _DEFAULT_MAX_MANIFESTS,
) -> WorkspaceDependenciesReport:
    """Identify a workspace's manifests and declared scripts without running them."""
    root = Path(workspace).expanduser()
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"workspace does not exist: {workspace}") from exc
    if not root.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    max_depth = max(0, min(int(max_depth), 8))
    max_manifests = max(1, min(int(max_manifests), 500))
    paths, truncated = _walk_manifests(
        root, max_depth=max_depth, max_manifests=max_manifests,
    )
    manifests: list[ManifestInfo] = []
    scripts: list[ScriptEntry] = []
    errors: list[dict[str, str]] = []
    package_managers: set[str] = set()
    for path in paths:
        filename = _manifest_filename(path) or path.name
        kind = _kind_for(filename)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors.append({
                "path": _relative(path, root), "kind": kind,
                "code": "unreadable_manifest", "error": str(exc),
            })
            continue
        if len(raw) > MAX_MANIFEST_BYTES:
            errors.append({
                "path": _relative(path, root), "kind": kind,
                "code": "manifest_too_large",
                "error": f"manifest exceeds {MAX_MANIFEST_BYTES} bytes",
            })
            continue
        digest = hashlib.sha256(raw).hexdigest()
        try:
            parsed = _parse_manifest(kind, filename, _bounded_text(raw))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            errors.append({
                "path": _relative(path, root), "kind": kind,
                "code": "invalid_manifest",
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        declared_scripts = tuple(
            dict(item) for item in parsed.get("scripts", [])
            if isinstance(item, Mapping) and item.get("name")
        )
        info = ManifestInfo(
            kind=kind, path=_relative(path, root), digest=digest, size=len(raw),
            name=str(parsed.get("name") or ""),
            version=str(parsed.get("version") or ""),
            package_manager=str(parsed.get("package_manager") or ""),
            dependencies=tuple(
                dict(item) for item in parsed.get("dependencies", [])
                if isinstance(item, Mapping)
            ),
            scripts=declared_scripts,
            metadata=dict(parsed.get("metadata") or {}),
        )
        manifests.append(info)
        package_managers.add(kind)
        for item in declared_scripts:
            entry = ScriptEntry(
                name=str(item["name"]), command=str(item.get("command") or ""),
                manifest_kind=kind, manifest_path=info.path,
                runnable=False,
            )
            runnable, reason = _script_reason(entry)
            scripts.append(ScriptEntry(
                name=entry.name, command=entry.command, manifest_kind=kind,
                manifest_path=info.path, runnable=runnable, reason=reason,
            ))
    return WorkspaceDependenciesReport(
        workspace=str(root),
        manifests=tuple(manifests),
        scripts=tuple(scripts),
        package_managers=tuple(sorted(package_managers)),
        errors=tuple(errors),
        truncated=truncated,
        python={
            "executable": sys.executable,
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
        },
        limits={
            "max_depth": max_depth, "max_manifests": max_manifests,
            "max_manifest_bytes": MAX_MANIFEST_BYTES,
        },
    )


# ---------------------------------------------------------------------------
# Controlled execution boundary
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScriptExecutionRequest:
    """Everything an approval decision is made about, before any process starts."""

    workspace: str
    script: str
    command: str
    argv: tuple[str, ...]
    manifest_kind: str
    manifest_path: str
    actor: str = ""
    reason: str = ""
    timeout_seconds: float = DEFAULT_SCRIPT_TIMEOUT_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace, "script": self.script,
            "command": self.command, "argv": list(self.argv),
            "manifest_kind": self.manifest_kind, "manifest_path": self.manifest_path,
            "actor": self.actor, "reason": self.reason,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True)
class ScriptExecutionResult:
    workspace: str
    script: str
    argv: tuple[str, ...]
    ok: bool
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    duration_ms: int
    authorization: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace, "script": self.script,
            "argv": list(self.argv), "ok": self.ok, "exit_code": self.exit_code,
            "stdout": self.stdout, "stderr": self.stderr,
            "timed_out": self.timed_out,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
            "duration_ms": self.duration_ms,
            "authorization": dict(self.authorization),
        }


def scrubbed_script_env(workspace: str | Path) -> dict[str, str]:
    """A minimal environment with credential-shaped and foreign vars removed.

    Only an allowlist of process/toolchain keys is inherited, and any inherited
    key that looks like a credential (``*_TOKEN``, ``*_SECRET``, provider API
    keys, …) is dropped even when allowlisted.  ``<workspace>/node_modules/.bin``
    joins ``PATH`` so a declared script resolves its local tool without a shell.
    """
    env: dict[str, str] = {}
    for key in _ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    for key in list(env):
        if _SECRET_ENV.search(key) or key.upper().startswith(_SECRET_ENV_PREFIXES):
            env.pop(key, None)
    root = Path(workspace).expanduser().resolve()
    local_bin = root / "node_modules" / ".bin"
    path = env.get("PATH", "")
    env["PATH"] = f"{local_bin}{os.pathsep}{path}" if path else str(local_bin)
    env["ATLAS_WORKSPACE"] = str(root)
    return env


def _resolve_script(
    report: WorkspaceDependenciesReport, script: str,
) -> tuple[ScriptEntry, list[str]]:
    entry = next((item for item in report.scripts if item.name == script), None)
    if entry is None:
        raise WorkspaceExecutionError(
            f"workspace does not declare script {script!r}", code="script_not_found",
        )
    if not entry.runnable:
        raise WorkspaceExecutionError(
            f"script {script!r} is not runnable under the controlled boundary: "
            f"{entry.reason}",
            code="script_not_runnable",
        )
    argv = _split_script(entry.command)
    if not argv:
        raise WorkspaceExecutionError(
            f"script {script!r} has an empty command", code="script_not_runnable",
        )
    return entry, argv


def run_workspace_script(
    workspace: str | Path,
    script: str,
    *,
    approval: Callable[[ScriptExecutionRequest], bool | Mapping[str, Any]] | None = None,
    actor: str = "",
    reason: str = "",
    timeout_seconds: float = DEFAULT_SCRIPT_TIMEOUT_SECONDS,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    report: WorkspaceDependenciesReport | None = None,
) -> ScriptExecutionResult:
    """Run one declared package script **only** after an explicit approval.

    ``approval`` is mandatory in effect: ``None`` denies.  It receives the full
    request (argv, workspace, manifest, actor, reason) before any process is
    created and must return ``True`` or a mapping with ``allowed: true``.
    """
    if not isinstance(script, str) or not script.strip():
        raise WorkspaceExecutionError("script name must be a non-empty string")
    current = report or discover_workspace_dependencies(workspace)
    root = Path(current.workspace)
    entry, argv = _resolve_script(current, script.strip())

    timeout_seconds = float(timeout_seconds)
    if not 0.1 <= timeout_seconds <= MAX_SCRIPT_TIMEOUT_SECONDS:
        raise WorkspaceExecutionError(
            f"timeout must be between 0.1 and {MAX_SCRIPT_TIMEOUT_SECONDS} seconds",
            code="invalid_timeout",
        )
    max_output_bytes = int(max_output_bytes)
    if not 1 <= max_output_bytes <= MAX_OUTPUT_BYTES:
        raise WorkspaceExecutionError(
            f"max_output_bytes must be between 1 and {MAX_OUTPUT_BYTES}",
            code="invalid_output_cap",
        )
    # Confinement is re-checked here even though discovery already did it: the
    # request is the last point before CreateProcess.
    from atlas.hooks.discovery import hook_escape_reason

    escape = hook_escape_reason(entry.command, root)
    if escape is not None:
        raise WorkspaceExecutionError(escape, code="script_path_escapes_workspace")

    request = ScriptExecutionRequest(
        workspace=str(root), script=entry.name, command=entry.command,
        argv=tuple(argv), manifest_kind=entry.manifest_kind,
        manifest_path=entry.manifest_path, actor=str(actor or ""),
        reason=str(reason or ""), timeout_seconds=timeout_seconds,
    )
    if approval is None:
        raise WorkspaceExecutionDeniedError(
            "workspace script execution requires an explicit approval callback"
        )
    decision = approval(request)
    approval_id = ""
    if isinstance(decision, Mapping):
        approval_id = str(decision.get("approval_id") or "")
        allowed = decision.get("allowed") is True
    else:
        allowed = decision is True
    if not allowed:
        raise WorkspaceExecutionDeniedError(
            f"script {entry.name!r} was not approved for {root}"
        )

    env = scrubbed_script_env(root)
    executable = shutil.which(argv[0], path=env.get("PATH"))
    if executable is None:
        raise WorkspaceExecutionError(
            f"script executable not found on the confined PATH: {argv[0]!r}",
            code="executable_not_found",
        )
    argv = [executable, *argv[1:]]
    started = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(
            argv,
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        exit_code = completed.returncode
        stdout_raw, stderr_raw = completed.stdout, completed.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = None
        stdout_raw = exc.stdout or b""
        stderr_raw = exc.stderr or b""
    except OSError as exc:
        raise WorkspaceExecutionError(
            f"failed to start script {entry.name!r}: {type(exc).__name__}: {exc}",
            code="execution_failed",
        ) from exc
    duration_ms = int((time.monotonic() - started) * 1000)
    stdout, stdout_truncated = _cap(stdout_raw, max_output_bytes)
    stderr, stderr_truncated = _cap(stderr_raw, max_output_bytes)
    log.info(
        "workspace.script_executed", workspace=str(root), script=entry.name,
        exit_code=exit_code, timed_out=timed_out, duration_ms=duration_ms,
    )
    return ScriptExecutionResult(
        workspace=str(root), script=entry.name, argv=tuple(argv),
        ok=(exit_code == 0 and not timed_out),
        exit_code=exit_code, stdout=stdout, stderr=stderr, timed_out=timed_out,
        stdout_truncated=stdout_truncated, stderr_truncated=stderr_truncated,
        duration_ms=duration_ms,
        authorization={
            "approved": True, "actor": request.actor, "reason": request.reason,
            "approval_id": approval_id, "timeout_seconds": timeout_seconds,
            "max_output_bytes": max_output_bytes,
        },
    )


def _cap(raw: bytes, limit: int) -> tuple[str, bool]:
    data = raw or b""
    truncated = len(data) > limit
    if truncated:
        data = data[:limit]
    return data.decode("utf-8", errors="replace"), truncated


# ---------------------------------------------------------------------------
# Preflight composition + tool definitions
# ---------------------------------------------------------------------------

def preflight_workspace_dependencies(
    *,
    groups: str | Iterable[str] | None = None,
    packages: str | Iterable[str | Mapping[str, Any]] | None = None,
    commands: str | Iterable[str] | None = None,
    skill: str | None = None,
    manager: Any | None = None,
    python_executable: str | Path | None = None,
    workspace: str | Path | None = None,
    max_depth: int = _DEFAULT_MAX_DEPTH,
) -> dict[str, Any]:
    """Inspect Python packages, commands, a skill's contract, and a workspace.

    Returns a JSON-friendly report.  ``ready`` is true only when every probed
    prerequisite is satisfied and no probe-level error was recorded.  The
    function performs no installation, no ``PATH`` mutation, no network access
    and no script execution.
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

    workspace_report: dict[str, Any] | None = None
    if workspace:
        try:
            workspace_report = discover_workspace_dependencies(
                workspace, max_depth=max_depth,
            ).to_dict()
        except (OSError, ValueError) as exc:
            errors.append(f"workspace discovery failed: {exc}")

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
        "workspace_dependencies": workspace_report,
        "missing": missing,
        "guidance": guidance,
        "errors": errors,
        "notes": [
            "This preflight is read-only: it does not install packages, change "
            "PATH, or modify the active environment.",
            "Use the reported Python executable for Office scripts; do not search "
            "for a different system Python unless the user or workspace asks for it.",
            "Declared scripts are listed for review only and are never executed here.",
        ],
    }


def workspace_dependency_tool(
    manager: Any | None = None,
    *,
    toolset: str = "skills",
    python_executable: str | Path | None = None,
) -> ToolSurfaceDefinition:
    """The ``load_workspace_dependencies`` discovery/preflight tool definition."""

    def load_dependencies(args: Mapping[str, Any], **_kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return json.dumps(
                {"error": "arguments must be an object", "code": "invalid_arguments"},
                ensure_ascii=False,
            )
        workspace = args.get("workspace")
        report = preflight_workspace_dependencies(
            groups=args.get("groups"),
            packages=args.get("packages"),
            commands=args.get("commands"),
            skill=args.get("skill") if isinstance(args.get("skill"), str) else None,
            manager=manager,
            python_executable=python_executable,
            workspace=workspace if isinstance(workspace, str) and workspace.strip() else None,
            max_depth=(
                args.get("max_depth")
                if isinstance(args.get("max_depth"), int) else _DEFAULT_MAX_DEPTH
            ),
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
                "skill's declared dependency contract, and an optional workspace "
                "path to discover manifests (package.json, pyproject.toml, "
                "requirements, lock files, Cargo.toml, go.mod, …) and declared "
                "scripts. Declared scripts are reported for review only; running "
                "one requires the separate, explicitly approved execution "
                "boundary. Read-only: it never installs packages, changes PATH, "
                "or executes a script."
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
                    "workspace": {
                        "type": "string",
                        "description": (
                            "Optional workspace directory whose manifests and "
                            "declared scripts should be discovered (read-only)."
                        ),
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Manifest scan depth under the workspace (0-8).",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        handler=load_dependencies,
        is_async=False,
        description="Preflight Office/tool dependencies and discover workspace manifests.",
        emoji="🧪",
        max_result_size_chars=200_000,
    )


def workspace_dependency_run_tool(
    authorize: Callable[[ScriptExecutionRequest], bool | Mapping[str, Any]],
    *,
    toolset: str = "skills",
    actor: str = "agent",
) -> ToolSurfaceDefinition:
    """The ``run_workspace_script`` tool, gated by a mandatory approval callback.

    Build this only where the composition root can supply a real approval
    decision (an approval service, a user prompt, a policy engine).  The
    callback is invoked before any process exists; returning anything but
    ``True``/``{"allowed": true}`` denies.
    """
    if not callable(authorize):
        raise ValueError("run_workspace_script requires an approval callback")

    def run_script(args: Mapping[str, Any], **_kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return json.dumps(
                {"error": "arguments must be an object", "code": "invalid_arguments"},
                ensure_ascii=False,
            )
        workspace = args.get("workspace")
        script = args.get("script")
        if not isinstance(workspace, str) or not workspace.strip():
            return json.dumps(
                {"error": "workspace is required", "code": "invalid_arguments"},
                ensure_ascii=False,
            )
        if not isinstance(script, str) or not script.strip():
            return json.dumps(
                {"error": "script is required", "code": "invalid_arguments"},
                ensure_ascii=False,
            )
        try:
            result = run_workspace_script(
                workspace, script,
                approval=authorize, actor=actor,
                reason=str(args.get("reason") or ""),
                timeout_seconds=(
                    float(args["timeout_seconds"])
                    if isinstance(args.get("timeout_seconds"), (int, float))
                    else DEFAULT_SCRIPT_TIMEOUT_SECONDS
                ),
            )
        except WorkspaceExecutionDeniedError as exc:
            return json.dumps(
                {"error": str(exc), "code": "execution_denied"}, ensure_ascii=False,
            )
        except WorkspaceExecutionError as exc:
            return json.dumps(
                {"error": str(exc), "code": exc.code}, ensure_ascii=False,
            )
        return json.dumps(result.to_dict(), ensure_ascii=False)

    return ToolSurfaceDefinition(
        name="run_workspace_script",
        toolset=toolset,
        schema={
            "name": "run_workspace_script",
            "description": (
                "Run one package.json script inside a workspace through Atlas' "
                "controlled execution boundary. Requires explicit approval for "
                "every call; runs argv without a shell, confines the working "
                "directory and script paths to the workspace, scrubs credential "
                "environment variables, enforces a timeout and caps output."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "workspace": {
                        "type": "string",
                        "description": "Workspace directory that declares the script.",
                    },
                    "script": {
                        "type": "string",
                        "description": "Script name from the workspace package.json.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why the script should run.",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "description": "Bounded timeout in seconds (0.1-300).",
                    },
                },
                "required": ["workspace", "script"],
                "additionalProperties": False,
            },
        },
        handler=run_script,
        is_async=False,
        description="Run one approved workspace script under the controlled boundary.",
        emoji="🛡️",
        max_result_size_chars=200_000,
    )


def build_workspace_dependency_tool(
    manager: Any | None = None,
    *,
    toolset: str = "skills",
    python_executable: str | Path | None = None,
) -> ToolSurfaceDefinition:
    """Alias used by the composition root; mirrors ``build_skill_tools``."""
    return workspace_dependency_tool(
        manager, toolset=toolset, python_executable=python_executable,
    )
