"""Bounded startup security audit: run it, cap it, persist it, never block boot.

Startup is the worst place to run an audit and the best place to *surface* one:
the process must be answering requests in seconds, while the posture facts (stale
advisories, a plaintext key in config, a world-bound server) are exactly what an
operator needs to see first. The resolution is a budget: the audit runs on a
daemon thread, the caller waits at most ``budget_seconds``, and a run that
overruns is reported as ``timeout`` while the thread finishes and writes its
result to disk on its own. Nothing here raises into the startup path — a broken
audit must never be a broken boot.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from atlas.atomic_io import atomic_write_text
from atlas.security.audit.advisories import AdvisoryCheck, check_advisories
from atlas.security.audit.osv import DEFAULT_OSV_BATCH_URL
from atlas.security.audit.report import audit, refresh_advisories

#: Default wall-clock allowance for the startup audit thread.
DEFAULT_BUDGET_SECONDS = 5.0
#: Report location under ``DATA_ROOT`` (beside the OSV snapshot and user settings).
REPORT_RELATIVE = ("data", "security-startup-audit.json")

__all__ = [
    "DEFAULT_BUDGET_SECONDS",
    "REPORT_RELATIVE",
    "StartupAuditResult",
    "run_startup_audit",
]


@dataclass(frozen=True)
class StartupAuditResult:
    """Outcome of one startup audit invocation.

    ``status`` is ``completed`` (findings and summary are populated), ``timeout``
    (the budget elapsed; the worker keeps running and still writes the report) or
    ``error`` (the worker failed; ``summary["error"]`` names the failure class).
    """

    status: str
    findings: tuple[dict[str, Any], ...]
    summary: dict[str, Any]
    report_path: str | None
    duration_seconds: float

    @property
    def ok(self) -> bool:
        """True when the audit produced a complete result within the budget."""
        return self.status == "completed"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "findings": [dict(item) for item in self.findings],
            "summary": dict(self.summary),
            "report_path": self.report_path,
            "duration_seconds": self.duration_seconds,
        }


def _severity_counts(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for finding in findings:
        severity = str(finding.get("severity") or "unrated")
        counts[severity] = counts.get(severity, 0) + 1
    return counts


def _default_data_root() -> Path:
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT)


def _report_payload(
    *,
    status: str,
    findings: list[dict[str, Any]],
    summary: dict[str, Any],
    root: Path,
    cache_path: Path,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "status": status,
        "root": str(root),
        "osv_cache": str(cache_path),
        "summary": summary,
        "findings": findings,
    }


def _build_summary(
    report: dict[str, Any],
    advisory: AdvisoryCheck,
    findings: list[dict[str, Any]],
    *,
    refresh_status: str | None,
) -> dict[str, Any]:
    return {
        "dependency_count": report["dependency_count"],
        "indexed_dependency_count": report["indexed_dependency_count"],
        "dependency_coverage": report["dependency_coverage"],
        "advisory_cache": report["advisory_cache"],
        "advisory_updated_at": report["advisory_updated_at"],
        "advisory_status": advisory.status,
        "advisory_age_seconds": advisory.age_seconds,
        "indexed_packages": advisory.indexed_packages,
        "advisory_refresh": refresh_status,
        "finding_count": len(findings),
        "severity_counts": _severity_counts(findings),
    }


def run_startup_audit(
    root: Path,
    cache_path: Path,
    *,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    data_root: Path | None = None,
    refresh: bool = False,
    osv_base_url: str = DEFAULT_OSV_BATCH_URL,
    transport: httpx.BaseTransport | None = None,
    trust_env: bool = True,
    clock: Callable[[], float] = time.monotonic,
) -> StartupAuditResult:
    """Run the audit on a worker thread, waiting no longer than ``budget_seconds``.

    ``refresh=True`` asks the worker to update the OSV snapshot first; a refresh
    failure is recorded in ``summary["advisory_refresh"]`` and the audit continues
    against the retained snapshot. The report is written atomically to
    ``<data_root>/data/security-startup-audit.json`` (``DATA_ROOT`` by default)
    even when the caller already returned on timeout.
    """
    root, cache_path = Path(root), Path(cache_path)
    base = Path(data_root) if data_root is not None else _default_data_root()
    report_path = base.joinpath(*REPORT_RELATIVE)
    budget = max(0.0, float(budget_seconds))
    started = clock()
    finished = threading.Event()
    outcome: dict[str, Any] = {
        "status": "error",
        "findings": (),
        "summary": {"error": "worker-did-not-run"},
    }

    def _worker() -> None:
        status = "completed"
        findings: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        try:
            report = audit(root, cache_path)
            advisory = check_advisories(cache_path)
            refresh_status: str | None = None
            if refresh:
                refreshed = refresh_advisories(
                    root,
                    cache_path,
                    base_url=osv_base_url,
                    transport=transport,
                    trust_env=trust_env,
                    raise_on_error=False,
                )
                refresh_status = str(refreshed.get("status") or "error")
                if refresh_status == "updated":
                    report = audit(root, cache_path)
                    advisory = check_advisories(cache_path)
            findings = [*report["findings"], *advisory.findings]
            summary = _build_summary(report, advisory, findings, refresh_status=refresh_status)
        except Exception as exc:  # noqa: BLE001 - the startup path must never receive this
            status = "error"
            findings = []
            summary = {"error": f"{type(exc).__name__}: {exc}"}
        payload = _report_payload(
            status=status, findings=findings, summary=summary, root=root, cache_path=cache_path
        )
        written: str | None = str(report_path)
        try:
            atomic_write_text(
                report_path,
                json.dumps(payload, ensure_ascii=False, indent=2),
                create_parents=True,
            )
        except OSError as exc:
            written = None
            summary["report_write_error"] = type(exc).__name__
        outcome.update(
            status=status, findings=tuple(findings), summary=summary, report_path=written
        )
        finished.set()

    worker = threading.Thread(target=_worker, name="atlas-startup-security-audit", daemon=True)
    try:
        worker.start()
    except RuntimeError as exc:
        return StartupAuditResult(
            "error",
            (),
            {"error": f"worker-start-failed: {type(exc).__name__}"},
            None,
            max(0.0, clock() - started),
        )
    if not finished.wait(timeout=budget):
        return StartupAuditResult(
            "timeout",
            (),
            {
                "timed_out": True,
                "budget_seconds": budget,
                "report_path": str(report_path),
                "note": "worker continues in the background and still writes the report",
            },
            str(report_path),
            max(0.0, clock() - started),
        )
    return StartupAuditResult(
        str(outcome["status"]),
        tuple(outcome["findings"]),
        dict(outcome["summary"]),
        outcome.get("report_path"),
        max(0.0, clock() - started),
    )
