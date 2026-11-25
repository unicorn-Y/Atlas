"""Compatibility shim: the workspace-dependency surface moved to ``atlas.tools``.

PACK-41 consolidated the DSH ``tool-workspace-dependencies`` implementation
into :mod:`atlas.tools.workspace_dependencies` (read-only manifest discovery and
preflight, plus the explicitly approved script-execution boundary).  This module
used to own a second copy of that logic; it now only re-exports, so existing
imports (``atlas.w6_extension_tools``, tests, skill workflows) keep working
against the single implementation.
"""

from __future__ import annotations

from atlas.tools.workspace_dependencies import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_SCRIPT_TIMEOUT_SECONDS,
    MAX_MANIFEST_BYTES,
    MAX_SCRIPT_TIMEOUT_SECONDS,
    OFFICE_PACKAGE_GROUPS,
    PACKAGE_GROUPS,
    ManifestInfo,
    PackageProbe,
    ScriptEntry,
    ScriptExecutionRequest,
    ScriptExecutionResult,
    WorkspaceDependenciesReport,
    WorkspaceExecutionDeniedError,
    WorkspaceExecutionError,
    build_workspace_dependency_tool,
    discover_workspace_dependencies,
    preflight_workspace_dependencies,
    probe_python_package,
    run_workspace_script,
    scrubbed_script_env,
    workspace_dependency_run_tool,
    workspace_dependency_tool,
)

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
