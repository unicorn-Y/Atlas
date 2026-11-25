"""OSV query batching and the offline advisory snapshot format.

The snapshot is the audit's only input: Atlas never queries OSV while producing a
report, so an air-gapped or rate-limited host still gets the same answer from the
last successful refresh. Refresh writes a *complete* new snapshot by temp file +
``os.replace`` — a network failure never truncates the previous snapshot, which is
what makes "keep the old advisories, degrade coverage" possible.

The batch endpoint is configurable (``base_url``) so tests and on-premise mirrors
can point at a local server; the default is the public OSV API. Only ecosystem,
package name and exact version are ever sent.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from atlas.atomic_io import atomic_write_text
from atlas.security.audit.dependencies import LockedDependency

#: Public OSV batch endpoint (one POST carries up to :data:`OSV_BATCH_MAX` queries).
DEFAULT_OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
#: OSV's documented hard cap per batch request.
OSV_BATCH_MAX = 1000
#: Snapshot format written by this module and by every Atlas release since the
#: original offline audit; a different value means "cannot be trusted as-is".
SNAPSHOT_SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SECONDS = 30.0

__all__ = [
    "DEFAULT_OSV_BATCH_URL",
    "DEFAULT_TIMEOUT_SECONDS",
    "OSV_BATCH_MAX",
    "SNAPSHOT_SCHEMA_VERSION",
    "OSVUnavailableError",
    "SnapshotState",
    "build_snapshot",
    "load_snapshot",
    "query_batch",
    "write_snapshot",
]


class OSVUnavailableError(RuntimeError):
    """OSV could not be reached, or answered with something unusable.

    Raised instead of letting ``httpx`` exception types leak: the CLI maps any
    exception to a command error, and the startup path checks for this type to
    report "advisory refresh failed, old snapshot kept".
    """


@dataclass(frozen=True)
class SnapshotState:
    """What the on-disk snapshot says, and whether it can be trusted."""

    path: str
    status: str  # "missing" | "available" | "invalid"
    data: dict[str, Any]
    results: dict[str, list[dict[str, Any]]]
    updated_at: str | None
    package_count: int

    @property
    def available(self) -> bool:
        return self.status == "available"

    @property
    def source(self) -> str | None:
        value = self.data.get("source")
        return value if isinstance(value, str) and value else None


def _results_of(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The ``results`` mapping, filtered to index entries that are vuln lists."""
    raw = data.get("results")
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, list[dict[str, Any]]] = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, list):
            cleaned[key] = [row for row in value if isinstance(row, dict)]
    return cleaned


def load_snapshot(cache_path: Path) -> SnapshotState:
    """Read ``cache_path``; never raises, and never rewrites it.

    Status is ``missing`` when the file is absent, ``invalid`` when it is
    unreadable, not a JSON object, or not schema version 1 (a future schema is
    not silently reinterpreted), and ``available`` otherwise. An available
    snapshot with a malformed ``results`` field still reports ``available`` —
    that matches the original audit, which only checked the schema version —
    but exposes an empty index so callers see the coverage gap.
    """
    path = Path(cache_path)
    if not path.is_file():
        return SnapshotState(str(path), "missing", {}, {}, None, 0)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return SnapshotState(str(path), "invalid", {}, {}, None, 0)
    if not isinstance(data, dict) or data.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        return SnapshotState(str(path), "invalid", {}, {}, None, 0)
    updated_at = data.get("updated_at")
    package_count = data.get("package_count")
    return SnapshotState(
        path=str(path),
        status="available",
        data=data,
        results=_results_of(data),
        updated_at=updated_at if isinstance(updated_at, str) and updated_at else None,
        package_count=package_count if isinstance(package_count, int) else 0,
    )


def build_snapshot(
    packages: Sequence[LockedDependency],
    results: dict[str, list[dict[str, Any]]],
    *,
    source: str = DEFAULT_OSV_BATCH_URL,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Assemble the snapshot document written by a successful refresh."""
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "source": source,
        "updated_at": updated_at or datetime.now(UTC).isoformat(),
        "package_count": len(packages),
        "results": results,
    }


def write_snapshot(cache_path: Path, snapshot: dict[str, Any]) -> Path:
    """Atomically replace ``cache_path`` with ``snapshot``; return the path.

    Temp file in the destination directory, fsync, ``os.replace``: a crash midway
    leaves the previous snapshot intact, and no ``.tmp`` file survives success.
    """
    path = Path(cache_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(snapshot, ensure_ascii=False, indent=2), create_parents=True)
    return path


def _query_objects(packages: Iterable[LockedDependency]) -> list[dict[str, Any]]:
    return [
        {"package": {"ecosystem": row.ecosystem, "name": row.name}, "version": row.version}
        for row in packages
    ]


def query_batch(
    packages: Sequence[LockedDependency],
    *,
    base_url: str = DEFAULT_OSV_BATCH_URL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
    trust_env: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """POST exact-version queries to OSV in batches; return snapshot-shaped results.

    ``transport`` is an explicit seam for tests that want to assert on the HTTP
    exchange without a socket; the default transport talks to ``base_url``.
    ``trust_env=False`` skips proxy environment variables — needed when the
    endpoint is a loopback mirror (a configured ``http_proxy`` would otherwise
    intercept it) and honest about what the audit is talking to.
    Raises :class:`OSVUnavailableError` on any transport, status or decoding failure —
    a *partial* result set is never returned, because a half-written index would
    silently under-report vulnerabilities.
    """
    if not packages:
        return {}
    results: dict[str, list[dict[str, Any]]] = {}
    try:
        with httpx.Client(
            timeout=timeout, follow_redirects=False, transport=transport, trust_env=trust_env
        ) as client:
            for offset in range(0, len(packages), OSV_BATCH_MAX):
                batch = list(packages[offset : offset + OSV_BATCH_MAX])
                try:
                    response = client.post(base_url, json={"queries": _query_objects(batch)})
                    response.raise_for_status()
                    payload = response.json()
                except (httpx.HTTPError, json.JSONDecodeError, ValueError) as exc:
                    raise OSVUnavailableError(
                        f"OSV batch query failed for {len(batch)} package(s): {type(exc).__name__}"
                    ) from exc
                rows = payload.get("results") if isinstance(payload, dict) else None
                if not isinstance(rows, list):
                    raise OSVUnavailableError("OSV response has no results list")
                for package, row in zip(batch, rows, strict=False):
                    vulns = row.get("vulns") if isinstance(row, dict) else None
                    results[package.key] = (
                        [item for item in vulns if isinstance(item, dict)]
                        if isinstance(vulns, list)
                        else []
                    )
    except httpx.HTTPError as exc:
        raise OSVUnavailableError(f"OSV client failure: {type(exc).__name__}") from exc
    return results
