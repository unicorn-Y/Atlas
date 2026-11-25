"""HPACK-48: offline audit package — discovery, OSV refresh, report contract.

The OSV endpoint is a real local ``ThreadingHTTPServer`` (no mocked httpx
internals): the refresh path genuinely POSTs, the snapshot is genuinely written
to disk, and a failure genuinely leaves the previous file untouched. The report
contract test pins the exact key set the shipped CLI renders, and the U16 probe
re-runs the assertions of the repository's own ``scripts/u16_check.py`` now that
it imports this package.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from atlas.security.audit import check_advisories, refresh_advisories, run_startup_audit
from atlas.security.audit.dependencies import discover_dependencies
from atlas.security.audit.osv import OSVUnavailableError
from atlas.security.audit.report import audit

pytestmark = pytest.mark.unit

SECRET_SENTINEL = "U16_SECRET_SENTINEL"
LEGACY_REPORT_KEYS = {
    "schema_version",
    "generated_at",
    "advisory_source",
    "advisory_updated_at",
    "advisory_cache",
    "offline",
    "dependency_count",
    "indexed_dependency_count",
    "dependency_coverage",
    "findings",
}
LEGACY_SEVERITIES = {"error", "high", "medium", "unrated"}


class _OsvHandler(BaseHTTPRequestHandler):
    """Minimal OSV ``/v1/querybatch`` stand-in; records every request body."""

    server_version = "TestOSV/1.0"

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append(body)  # type: ignore[attr-defined]
        fail_status = self.server.fail_status  # type: ignore[attr-defined]
        if fail_status:
            self.send_response(fail_status)
            self.end_headers()
            return
        results = []
        for query in body.get("queries", []):
            package = query.get("package", {})
            if package.get("name") == "demo" and query.get("version") == "1.2.3":
                results.append(
                    {
                        "vulns": [
                            {
                                "id": "OSV-DEMO-1",
                                "aliases": ["GHSA-demo-1", "CVE-2099-1234"],
                                "summary": "demo vulnerability",
                            }
                        ]
                    }
                )
            else:
                results.append({})
        payload = json.dumps({"results": results}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args: Any) -> None:
        return


@pytest.fixture
def osv_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OsvHandler)
    server.requests = []  # type: ignore[attr-defined]
    server.fail_status = None  # type: ignore[attr-defined]
    server.base_url = f"http://127.0.0.1:{server.server_port}/v1/querybatch"  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "atlas-repo"
    (root / "core").mkdir(parents=True)
    (root / "frontend").mkdir()
    (root / "config").mkdir()
    (root / "data").mkdir()
    (root / "core" / "uv.lock").write_text(
        '[[package]]\nname = "demo"\nversion = "1.2.3"\n\n'
        '[[package]]\nname = "demo"\nversion = "1.2.3"\n\n'
        '[[package]]\nname = "other"\nversion = "=4.5.6"\n',
        encoding="utf-8",
    )
    (root / "frontend" / "package-lock.json").write_text(
        json.dumps(
            {
                "packages": {
                    "": {},
                    "node_modules/pkg": {"name": "pkg", "version": "2.0.0"},
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "config" / "atlas.toml").write_text(
        f'[models.gateway]\napi_key = "{SECRET_SENTINEL}"\n[server]\nhost = "0.0.0.0"\n',
        encoding="utf-8",
    )
    return root


def _write_snapshot(
    path: Path,
    results: dict[str, Any],
    *,
    source: str,
    updated_at: str,
    package_count: int | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": source,
                "updated_at": updated_at,
                "package_count": len(results) if package_count is None else package_count,
                "results": results,
            }
        ),
        encoding="utf-8",
    )
    return path


# --- dependency discovery ----------------------------------------------------
def test_discover_dependencies_reads_lockfiles_and_dedupes(repo):
    dependencies = discover_dependencies(repo)
    keys = {row.key for row in dependencies}
    assert keys == {"PyPI|demo|1.2.3", "PyPI|other|4.5.6", "npm|pkg|2.0.0"}
    by_name = {row.name: row for row in dependencies}
    assert by_name["demo"].lockfile == "core/uv.lock"
    assert by_name["other"].version == "4.5.6"  # leading "=" stripped
    assert by_name["pkg"].ecosystem == "npm"
    assert by_name["pkg"].lockfile == "frontend/package-lock.json"


def test_discover_dependencies_tolerates_missing_and_broken_locks(tmp_path):
    assert discover_dependencies(tmp_path) == ()
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "uv.lock").write_text("not toml [[[", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{not json", encoding="utf-8")
    assert discover_dependencies(tmp_path) == ()


# --- OSV refresh -------------------------------------------------------------
def test_refresh_posts_exact_versions_and_writes_atomic_snapshot(repo, osv_server, tmp_path):
    cache = tmp_path / "state" / "security-osv-cache.json"
    snapshot = refresh_advisories(repo, cache, base_url=osv_server.base_url, trust_env=False)

    assert snapshot["status"] == "updated"
    assert snapshot["package_count"] == 3
    assert snapshot["source"] == osv_server.base_url
    assert snapshot["updated_at"]

    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["schema_version"] == 1
    assert stored["source"] == osv_server.base_url
    assert stored["results"]["PyPI|demo|1.2.3"][0]["id"] == "OSV-DEMO-1"
    assert stored["results"]["npm|pkg|2.0.0"] == []
    assert not list(cache.parent.glob("*.tmp"))

    assert len(osv_server.requests) == 1
    queries = osv_server.requests[0]["queries"]
    assert len(queries) == 3
    for query in queries:
        assert set(query) == {"package", "version"}
        assert set(query["package"]) == {"ecosystem", "name"}
    assert {query["version"] for query in queries} == {"1.2.3", "4.5.6", "2.0.0"}
    serialized = json.dumps(osv_server.requests)
    assert SECRET_SENTINEL not in serialized
    assert "api_key" not in serialized


def test_refresh_network_failure_retains_previous_snapshot(repo, osv_server, tmp_path):
    cache = tmp_path / "security-osv-cache.json"
    first = refresh_advisories(repo, cache, base_url=osv_server.base_url, trust_env=False)
    before = cache.read_bytes()

    osv_server.fail_status = 503  # type: ignore[attr-defined]
    degraded = refresh_advisories(
        repo, cache, base_url=osv_server.base_url, trust_env=False, raise_on_error=False
    )
    assert degraded["status"] == "error"
    assert degraded["retained_snapshot"] is True
    assert degraded["package_count"] == first["package_count"]
    assert degraded["updated_at"] == first["updated_at"]
    assert "OSV" in degraded["error"]
    assert cache.read_bytes() == before  # the file was not touched

    with pytest.raises(OSVUnavailableError):
        refresh_advisories(repo, cache, base_url=osv_server.base_url, trust_env=False)

    report = audit(repo, cache)
    assert report["advisory_cache"] == "available"
    assert report["advisory_updated_at"] == first["updated_at"]
    assert report["dependency_coverage"] == "complete"


# --- report contract ---------------------------------------------------------
def test_audit_report_preserves_legacy_public_contract(repo, tmp_path):
    cache = _write_snapshot(
        tmp_path / "security-osv-cache.json",
        {
            "PyPI|demo|1.2.3": [{"id": "OSV-DEMO-1", "aliases": ["CVE-2099-1234"]}],
            "npm|pkg|2.0.0": [],
        },
        source="https://api.osv.dev/v1/querybatch",
        updated_at="2026-10-24T00:00:00+00:00",
    )
    report = audit(repo, cache)

    assert set(report) == LEGACY_REPORT_KEYS
    assert report["schema_version"] == 1
    assert report["offline"] is True
    assert report["dependency_count"] == 3
    assert report["indexed_dependency_count"] == 2
    assert report["dependency_coverage"] == "partial_or_missing"
    assert report["advisory_cache"] == "available"
    assert report["advisory_updated_at"] == "2026-10-24T00:00:00+00:00"
    assert report["advisory_source"] == "https://api.osv.dev/v1/querybatch"

    vuln_findings = [row for row in report["findings"] if "package" in row]
    assert len(vuln_findings) == 1
    finding = vuln_findings[0]
    assert finding["id"] == "CVE-2099-1234"
    assert finding["osv_id"] == "OSV-DEMO-1"
    assert finding["severity"] == "unrated"
    assert finding["version"] == "1.2.3"
    assert finding["ecosystem"] == "PyPI"
    assert finding["file"] == "core/uv.lock"
    assert {"evidence", "risk", "recommendation"} <= set(finding)

    ids = {row["id"] for row in report["findings"]}
    assert {"ATLAS-CONFIG-PLAINTEXT-SECRET", "ATLAS-CONFIG-NONLOOPBACK-BIND"} <= ids
    assert {row["severity"] for row in report["findings"]} <= LEGACY_SEVERITIES
    serialized = json.dumps(report, ensure_ascii=False)
    assert SECRET_SENTINEL not in serialized


def test_audit_without_snapshot_reports_missing_coverage(repo, tmp_path):
    cache = tmp_path / "does-not-exist.json"
    report = audit(repo, cache)
    assert report["advisory_cache"] == "missing"
    assert report["advisory_updated_at"] is None
    assert report["indexed_dependency_count"] == 0
    assert report["dependency_coverage"] == "partial_or_missing"
    assert report["advisory_source"] == "https://api.osv.dev/v1/querybatch"
    assert not cache.exists()


def test_audit_ignores_invalid_snapshot_schema(repo, tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"schema_version": 99, "results": {}}), encoding="utf-8")
    report = audit(repo, cache)
    assert report["advisory_cache"] == "invalid"
    assert report["indexed_dependency_count"] == 0
    assert report["advisory_updated_at"] is None


def test_u16_check_snapshot_contract_still_passes(tmp_path):
    """The shipped U16 probe, re-run against the migrated package."""
    root = tmp_path
    (root / "core").mkdir()
    (root / "frontend").mkdir()
    (root / "config").mkdir()
    (root / "data").mkdir()
    (root / "core" / "uv.lock").write_text(
        '[[package]]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    (root / "frontend" / "package-lock.json").write_text(
        json.dumps({"packages": {"": {}, "node_modules/pkg": {"name": "pkg", "version": "2.0.0"}}}),
        encoding="utf-8",
    )
    (root / "config" / "atlas.toml").write_text(
        f'[models.gateway]\napi_key = "{SECRET_SENTINEL}"\n[server]\nhost = "0.0.0.0"\n',
        encoding="utf-8",
    )
    cache = root / "osv.json"
    cache.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": "https://api.osv.dev/v1/querybatch",
                "updated_at": "2026-10-24T00:00:00+00:00",
                "results": {
                    "PyPI|demo|1.2.3": [{"id": "OSV-DEMO-1", "aliases": ["CVE-2099-1234"]}],
                    "npm|pkg|2.0.0": [],
                },
            }
        ),
        encoding="utf-8",
    )
    report = audit(root, cache)
    assert report["dependency_count"] == 2
    assert report["indexed_dependency_count"] == 2
    assert any(
        row["id"] == "CVE-2099-1234" and row["version"] == "1.2.3" and row["file"] == "core/uv.lock"
        for row in report["findings"]
    )
    assert any(row["id"] == "ATLAS-CONFIG-PLAINTEXT-SECRET" for row in report["findings"])
    assert SECRET_SENTINEL not in json.dumps(report)


# --- advisory freshness ------------------------------------------------------
def test_check_advisories_fresh_stale_missing_invalid_and_empty(tmp_path):
    cache = _write_snapshot(
        tmp_path / "fresh.json",
        {"PyPI|demo|1.2.3": []},
        source="local",
        updated_at="2026-11-24T00:00:00+00:00",
    )
    fresh_now = datetime.fromisoformat("2026-11-24T00:00:00+00:00").timestamp() + 3600
    fresh = check_advisories(cache, now=fresh_now)
    assert fresh.status == "fresh" and fresh.fresh is True
    assert fresh.findings == ()
    assert fresh.indexed_packages == 1 and fresh.declared_package_count == 1

    stale = check_advisories(cache, now=fresh_now + 10 * 86400)
    assert stale.status == "stale"
    assert [row["id"] for row in stale.findings] == ["ATLAS-OSV-SNAPSHOT-STALE"]
    assert {row["severity"] for row in stale.findings} <= LEGACY_SEVERITIES

    missing = check_advisories(tmp_path / "absent.json", now=fresh_now)
    assert missing.status == "missing"
    assert [row["id"] for row in missing.findings] == ["ATLAS-OSV-SNAPSHOT-MISSING"]

    broken = tmp_path / "broken.json"
    broken.write_text('{"schema_version": 7}', encoding="utf-8")
    invalid = check_advisories(broken, now=fresh_now)
    assert invalid.status == "invalid"
    assert [row["id"] for row in invalid.findings] == ["ATLAS-OSV-SNAPSHOT-INVALID"]

    empty = _write_snapshot(
        tmp_path / "empty.json",
        {},
        source="local",
        updated_at="2026-11-24T00:00:00+00:00",
        package_count=3,
    )
    empty_result = check_advisories(empty, now=fresh_now)
    assert [row["id"] for row in empty_result.findings] == ["ATLAS-OSV-SNAPSHOT-EMPTY"]
    assert empty_result.status == "empty"
    assert empty_result.as_dict()["status"] == "empty"


# --- startup audit -----------------------------------------------------------
def test_startup_audit_persists_report_and_never_leaks_secrets(repo, osv_server, tmp_path):
    data_root = tmp_path / "data-root"
    cache = tmp_path / "security-osv-cache.json"
    result = run_startup_audit(
        repo,
        cache,
        budget_seconds=10.0,
        data_root=data_root,
        refresh=True,
        osv_base_url=osv_server.base_url,
        trust_env=False,
    )

    assert result.status == "completed", result.summary
    assert result.duration_seconds >= 0.0
    assert result.summary["dependency_count"] == 3
    assert result.summary["advisory_refresh"] == "updated"
    assert result.summary["dependency_coverage"] == "complete"
    assert result.summary["finding_count"] == len(result.findings)
    assert any(row["id"] == "ATLAS-CONFIG-PLAINTEXT-SECRET" for row in result.findings)

    report_path = Path(result.report_path)
    assert report_path == data_root / "data" / "security-startup-audit.json"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["status"] == "completed"
    assert payload["summary"]["dependency_count"] == 3
    assert SECRET_SENTINEL not in json.dumps(payload, ensure_ascii=False)
    assert SECRET_SENTINEL not in json.dumps(result.as_dict(), ensure_ascii=False)


def test_startup_audit_returns_on_timeout_and_keeps_worker(repo, tmp_path):
    data_root = tmp_path / "data-root"
    release = threading.Event()

    def blocked_query(request: httpx.Request) -> httpx.Response:
        release.wait(timeout=30)  # holds the worker inside the refresh step
        return httpx.Response(200, json={"results": []})

    try:
        result = run_startup_audit(
            repo,
            tmp_path / "cache.json",
            budget_seconds=0.0,
            data_root=data_root,
            refresh=True,
            transport=httpx.MockTransport(blocked_query),
            trust_env=False,
        )
        assert result.status == "timeout"
        assert result.summary["timed_out"] is True
        assert result.summary["budget_seconds"] == 0.0
        assert result.findings == ()
        assert result.report_path == str(data_root / "data" / "security-startup-audit.json")
    finally:
        release.set()


def test_startup_audit_survives_unreachable_osv(repo, osv_server, tmp_path):
    data_root = tmp_path / "data-root"
    cache = _write_snapshot(
        tmp_path / "cache.json",
        {
            "PyPI|demo|1.2.3": [],
            "PyPI|other|4.5.6": [],
            "npm|pkg|2.0.0": [],
        },
        source="local",
        updated_at="2026-11-24T00:00:00+00:00",
    )
    osv_server.fail_status = 503  # type: ignore[attr-defined]
    result = run_startup_audit(
        repo,
        cache,
        budget_seconds=10.0,
        data_root=data_root,
        refresh=True,
        osv_base_url=osv_server.base_url,
        trust_env=False,
    )
    assert result.status == "completed"
    assert result.summary["advisory_refresh"] == "error"
    assert result.summary["advisory_cache"] == "available"
    assert result.summary["dependency_coverage"] == "complete"


# --- migration ---------------------------------------------------------------
def test_u16_check_import_path_is_migrated():
    core_dir = Path(__file__).resolve().parents[2]
    assert core_dir.name == "core"
    source = (core_dir / "scripts" / "u16_check.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    audit_imports = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert any(
        node.module == "atlas.security.audit" and any(alias.name == "audit" for alias in node.names)
        for node in audit_imports
    )
    assert not any(node.module == "atlas.security_audit" for node in audit_imports)

    assert importlib.util.find_spec("atlas.security.audit") is not None
    assert importlib.util.find_spec("atlas.security_audit") is None

    from atlas.security.audit import audit as migrated_audit

    assert callable(migrated_audit)
    assert migrated_audit.__module__ == "atlas.security.audit.report"
