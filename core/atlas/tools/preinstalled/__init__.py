"""Managed preinstalled runtime tools.

The package owns the catalog of downloadable tools, the on-disk installation
manager under ``ATLAS_DATA_DIR/tools/preinstalled/<name>/<version>`` and the
PATH injection helpers used by agent subprocesses.
"""

from __future__ import annotations

from atlas.tools.preinstalled.catalog import (
    CatalogError,
    PreinstalledToolSpec,
    default_catalog,
    validate_catalog,
)
from atlas.tools.preinstalled.env import (
    agent_environment,
    agent_path_injection,
    agent_path_value,
    installed_path_entries,
)
from atlas.tools.preinstalled.manager import (
    ArchiveSecurityError,
    ChecksumMismatchError,
    DownloadError,
    PreinstalledToolError,
    PreinstalledToolsManager,
    ToolBusyError,
    ToolNotFoundError,
    UnsupportedToolError,
)

__all__ = [
    "ArchiveSecurityError",
    "CatalogError",
    "ChecksumMismatchError",
    "DownloadError",
    "PreinstalledToolError",
    "PreinstalledToolSpec",
    "PreinstalledToolsManager",
    "ToolBusyError",
    "ToolNotFoundError",
    "UnsupportedToolError",
    "agent_environment",
    "agent_path_injection",
    "agent_path_value",
    "default_catalog",
    "installed_path_entries",
    "validate_catalog",
]
