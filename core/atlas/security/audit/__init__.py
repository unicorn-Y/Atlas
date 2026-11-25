"""Atlas security audit: offline dependency/config audit plus the guards around it.

Public surface (all lazy — importing this package pulls no HTTP client):

* :func:`audit` / :func:`refresh_advisories` — the offline report and the OSV
  snapshot refresh, shape-compatible with the retired
  ``atlas.security_audit`` module;
* :func:`run_startup_audit` — bounded startup audit that persists its result
  under ``DATA_ROOT``;
* :func:`check_advisories` — snapshot freshness/coverage findings;
* :func:`scan_url` / :func:`scan_redirect_chain` — SSRF policy with real DNS and
  per-hop redirect validation;
* :func:`check_self_repo_write` — the "don't write your own source tree" guard;
* :func:`check_spill_path` — containment/link/size/permission checks for spill
  files.

Decision objects (``UrlDecision``, ``WriteDecision``, ``SpillDecision``,
``StartupAuditResult``, ``AdvisoryCheck``) are exported alongside the functions
that return them.
"""

from __future__ import annotations

from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "audit": "atlas.security.audit.report",
    "refresh_advisories": "atlas.security.audit.report",
    "run_startup_audit": "atlas.security.audit.startup",
    "StartupAuditResult": "atlas.security.audit.startup",
    "check_advisories": "atlas.security.audit.advisories",
    "AdvisoryCheck": "atlas.security.audit.advisories",
    "scan_url": "atlas.security.audit.url_safety",
    "scan_redirect_chain": "atlas.security.audit.url_safety",
    "is_safe_url": "atlas.security.audit.url_safety",
    "UrlDecision": "atlas.security.audit.url_safety",
    "RedirectChainDecision": "atlas.security.audit.url_safety",
    "check_self_repo_write": "atlas.security.audit.self_repo_guard",
    "WriteDecision": "atlas.security.audit.self_repo_guard",
    "check_spill_path": "atlas.security.audit.spill_safety",
    "SpillDecision": "atlas.security.audit.spill_safety",
    "discover_dependencies": "atlas.security.audit.dependencies",
    "LockedDependency": "atlas.security.audit.dependencies",
}

__all__ = sorted(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(module_name), name)


def __dir__() -> list[str]:
    return __all__
