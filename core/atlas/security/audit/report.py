"""On-demand audit report and advisory refresh — the package's compatibility surface.

``audit()`` is offline by contract: it reads lock files, local configuration and
the last OSV snapshot, and produces the exact report shape the shipped CLI
renders (``atlas security audit``) and gates its exit status on. Keeping that
shape byte-for-byte identical is why this module exists separately from the
newer advisory/startup helpers: evolution happens around it, not inside it.

``refresh_advisories()`` is the only network path. It writes a complete new
snapshot atomically, and with ``raise_on_error=False`` it degrades instead —
reporting the failure while leaving the previous snapshot and its coverage
untouched, which is the behaviour the startup audit needs.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from atlas.security.audit.config_scan import scan_config
from atlas.security.audit.dependencies import discover_dependencies, package_key
from atlas.security.audit.osv import (
    DEFAULT_OSV_BATCH_URL,
    DEFAULT_TIMEOUT_SECONDS,
    OSVUnavailableError,
    build_snapshot,
    load_snapshot,
    query_batch,
    write_snapshot,
)

__all__ = ["audit", "refresh_advisories"]

_VULN_RECOMMENDATION = "查看 OSV 公告的受影响范围和严重度，再升级到首个修复版本并重新生成锁文件。"


def _vulnerability_finding(
    dependency_name: str,
    version: str,
    ecosystem: str,
    lockfile: str,
    vuln: dict[str, Any],
) -> dict[str, Any]:
    """One report finding for a lock file hit, identified by CVE when OSV names one."""
    aliases = vuln.get("aliases")
    alias_rows = aliases if isinstance(aliases, list) else []
    identifier = (
        next((str(item) for item in alias_rows if str(item).startswith("CVE-")), None)
        or vuln.get("id")
        or "OSV-UNKNOWN"
    )
    return {
        "id": identifier,
        "osv_id": vuln.get("id"),
        "severity": "unrated",
        "package": dependency_name,
        "version": version,
        "ecosystem": ecosystem,
        "file": lockfile,
        "evidence": f"锁定版本 {version} 命中 OSV {vuln.get('id')}",
        "risk": "OSV advisory match; CVSS severity is not included by querybatch",
        "recommendation": _VULN_RECOMMENDATION,
    }


def audit(root: Path, cache_path: Path) -> dict[str, Any]:
    """Offline dependency + configuration audit.

    Returns the ten keys the shipped CLI consumes: ``schema_version``,
    ``generated_at``, ``advisory_source``, ``advisory_updated_at``,
    ``advisory_cache``, ``offline``, ``dependency_count``,
    ``indexed_dependency_count``, ``dependency_coverage`` and ``findings``.
    Coverage is ``complete`` only when every discovered lock entry is present in
    the snapshot — a missing or partial snapshot is reported, never hidden.
    """
    root, cache_path = Path(root), Path(cache_path)
    packages = discover_dependencies(root)
    findings = scan_config(root)
    snapshot = load_snapshot(cache_path)
    indexed = snapshot.results
    exact_indexed = 0
    for dependency in packages:
        key = package_key(dependency.ecosystem, dependency.name, dependency.version)
        if key not in indexed:
            continue
        exact_indexed += 1
        for vuln in indexed[key]:
            findings.append(
                _vulnerability_finding(
                    dependency.name,
                    dependency.version,
                    dependency.ecosystem,
                    dependency.lockfile,
                    vuln,
                )
            )
    coverage = "complete" if exact_indexed == len(packages) else "partial_or_missing"
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "advisory_source": snapshot.source or DEFAULT_OSV_BATCH_URL,
        "advisory_updated_at": snapshot.updated_at,
        "advisory_cache": snapshot.status,
        "offline": True,
        "dependency_count": len(packages),
        "indexed_dependency_count": exact_indexed,
        "dependency_coverage": coverage,
        "findings": findings,
    }


def refresh_advisories(
    root: Path,
    cache_path: Path,
    *,
    base_url: str = DEFAULT_OSV_BATCH_URL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
    trust_env: bool = True,
    raise_on_error: bool = True,
) -> dict[str, Any]:
    """Fetch exact-version advisories from OSV and replace the offline snapshot.

    On success the returned mapping carries the snapshot fields plus
    ``status: "updated"``. With ``raise_on_error=False`` a network failure returns
    ``status: "error"``, the failure class, the retained snapshot's counts and
    ``retained_snapshot`` — and the file on disk is left exactly as it was.
    """
    cache_path = Path(cache_path)
    packages = discover_dependencies(root)
    try:
        results = query_batch(
            packages, base_url=base_url, timeout=timeout, transport=transport, trust_env=trust_env
        )
    except OSVUnavailableError as exc:
        if raise_on_error:
            raise
        previous = load_snapshot(cache_path)
        return {
            "schema_version": 1,
            "status": "error",
            "error": str(exc),
            "source": previous.source or base_url,
            "updated_at": previous.updated_at,
            "package_count": previous.package_count,
            "dependency_count": len(packages),
            "retained_snapshot": previous.available,
        }
    snapshot = build_snapshot(packages, results, source=base_url)
    write_snapshot(cache_path, snapshot)
    return {**snapshot, "status": "updated"}
