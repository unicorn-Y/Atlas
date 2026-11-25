"""Freshness and coverage checks for the local OSV snapshot.

An offline audit is only as good as the snapshot behind it, and a snapshot has no
expiry of its own — an eighteen-month-old file looks exactly like yesterday's.
This module turns "how old is the advisory data, and does it cover the lock
files" into explicit findings, so the answer appears in the startup summary and
in the report instead of being inferred from a timestamp by whoever reads it.

Advisory age is *reported*, never enforced by refusing to audit: a stale
snapshot still beats no vulnerability data at all.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.security.audit.osv import load_snapshot

#: Seven days: advisories move on a weekly cadence, and a snapshot older than that
#: can comfortably miss a published fix.
DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

__all__ = ["DEFAULT_MAX_AGE_SECONDS", "AdvisoryCheck", "check_advisories"]


@dataclass(frozen=True)
class AdvisoryCheck:
    """Verdict on the snapshot at ``cache_path``.

    ``status`` is ``fresh``, ``stale``, ``missing``, ``invalid`` or ``empty``;
    ``findings`` is ready to concatenate into an audit report (same shape as the
    report's other findings).
    """

    status: str
    cache_path: str
    updated_at: str | None
    age_seconds: float | None
    indexed_packages: int
    declared_package_count: int
    max_age_seconds: float
    findings: tuple[dict[str, Any], ...]

    @property
    def fresh(self) -> bool:
        return self.status == "fresh"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cache_path": self.cache_path,
            "updated_at": self.updated_at,
            "age_seconds": self.age_seconds,
            "indexed_packages": self.indexed_packages,
            "declared_package_count": self.declared_package_count,
            "max_age_seconds": self.max_age_seconds,
            "findings": list(self.findings),
        }


def _finding(
    identifier: str, cache_path: Path, evidence: str, recommendation: str
) -> dict[str, Any]:
    return {
        "id": identifier,
        "severity": "medium",
        "file": str(cache_path),
        "evidence": evidence,
        "recommendation": recommendation,
    }


def _age_seconds(updated_at: str | None, now: float) -> float | None:
    """Age of an ISO-8601 timestamp in seconds, or ``None`` when unparseable."""
    if not updated_at:
        return None
    try:
        parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, now - parsed.timestamp())


def check_advisories(
    cache_path: Path,
    *,
    now: float | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
) -> AdvisoryCheck:
    """Judge the snapshot's freshness and coverage; never raises.

    ``now`` is epoch seconds, injectable so a test can age a snapshot without
    touching the clock. Unparseable timestamps count as stale — freshness that
    cannot be proven is not freshness.
    """
    cache_path = Path(cache_path)
    moment = time.time() if now is None else float(now)
    max_age = max(0.0, float(max_age_seconds))
    snapshot = load_snapshot(cache_path)
    if snapshot.status == "missing":
        finding = _finding(
            "ATLAS-OSV-SNAPSHOT-MISSING",
            cache_path,
            "本机没有 OSV 快照，依赖漏洞只能依赖部分覆盖。",
            "运行 atlas security refresh-db 生成离线 OSV 快照。",
        )
        return AdvisoryCheck("missing", str(cache_path), None, None, 0, 0, max_age, (finding,))
    if snapshot.status == "invalid":
        finding = _finding(
            "ATLAS-OSV-SNAPSHOT-INVALID",
            cache_path,
            "OSV 快照无法解析或 schema 版本不受支持。",
            "删除该文件后重新运行 atlas security refresh-db。",
        )
        return AdvisoryCheck("invalid", str(cache_path), None, None, 0, 0, max_age, (finding,))
    age = _age_seconds(snapshot.updated_at, moment)
    findings: list[dict[str, Any]] = []
    if age is None:
        findings.append(
            _finding(
                "ATLAS-OSV-SNAPSHOT-NO-TIMESTAMP",
                cache_path,
                "OSV 快照缺少可解析的 updated_at，无法证明数据新鲜度。",
                "重新运行 atlas security refresh-db 写入带时间戳的快照。",
            )
        )
        status = "stale"
    elif age > max_age:
        findings.append(
            _finding(
                "ATLAS-OSV-SNAPSHOT-STALE",
                cache_path,
                f"OSV 快照已过期 {age / 86400:.1f} 天（上限 {max_age / 86400:.1f} 天）。",
                "运行 atlas security refresh-db 更新本机漏洞快照。",
            )
        )
        status = "stale"
    else:
        status = "fresh"
    if snapshot.package_count > 0 and not snapshot.results:
        findings.append(
            _finding(
                "ATLAS-OSV-SNAPSHOT-EMPTY",
                cache_path,
                f"快照声明覆盖 {snapshot.package_count} 个锁定包，但索引为空。",
                "重新运行 atlas security refresh-db；若持续为空请检查锁文件是否可读。",
            )
        )
        if status == "fresh":
            status = "empty"
    return AdvisoryCheck(
        status,
        str(cache_path),
        snapshot.updated_at,
        age,
        len(snapshot.results),
        snapshot.package_count,
        max_age,
        tuple(findings),
    )
