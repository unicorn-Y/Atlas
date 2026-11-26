"""Unified Skills Hub engine: discovery, dedupe, audit, install and provenance."""

from __future__ import annotations

from atlas.skills.hub.install import HubInstaller
from atlas.skills.hub.models import (
    HubBundle,
    HubError,
    HubInstallRefused,
    HubNotFound,
    HubSkill,
    HubSourceError,
    SearchResult,
)
from atlas.skills.hub.search import HubSearchEngine, canonical_skill_name
from atlas.skills.hub.sources import (
    DirectorySource,
    GitHubSource,
    HubSource,
    LocalIndexSource,
    StaticIndexSource,
    stdlib_http_get,
)

__all__ = [
    "DirectorySource",
    "GitHubSource",
    "HubBundle",
    "HubError",
    "HubInstallRefused",
    "HubInstaller",
    "HubNotFound",
    "HubSearchEngine",
    "HubSkill",
    "HubSource",
    "HubSourceError",
    "LocalIndexSource",
    "SearchResult",
    "StaticIndexSource",
    "canonical_skill_name",
    "stdlib_http_get",
]
