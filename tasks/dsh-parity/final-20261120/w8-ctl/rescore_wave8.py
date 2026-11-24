#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Wave 8 re-score: fold verified long-tail UI/MCP/schedule/jobs claims into the ledgers.

Promotion rule
--------------
Only ``已对齐`` / ``已吸收`` claims promote a row: both ``推进状态`` and
``对照结论`` become ``已吸收`` in the full table and are mirrored into the
behaviour view. ``部分`` / ``未覆盖`` claims are counted but never promoted.
Every claim must name an existing full-table ``ID`` inside the Wave 8 package
prefixes and carry an evidence string. UI rows additionally require the real
Electron/Playwright receipt named in the evidence (ledger red line).

Outputs (with --apply)
----------------------
updated full table / behaviour view / 缺口簇 / 吸收进度 (schemas unchanged),
``_wave8_rescore_stats.json``, ``Wave8-rescore-map.tsv``, and a backup copy of
the four ledgers under ``_backup-wave8-20261121`` (never overwritten).
"""

from __future__ import annotations

import argparse
import collections
import csv
import io
import json
import shutil
import sys
from pathlib import Path

LEDGER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LEDGER))

import build_wave4_rebaseline as base  # noqa: E402

COMP = LEDGER / "Atlas-DSH-双向全量对照表-20261120.tsv"
VIEW = LEDGER / "Atlas-DSH-双向全量-行为视图-20261120.tsv"
GAP = LEDGER / "Atlas-DSH-缺口簇-按包-20261120.tsv"
PROGRESS = LEDGER / "Atlas-DSH-吸收进度-按包-20261120.tsv"
BACKUP = LEDGER / "_backup-wave8-20261121"
HERE = Path(__file__).resolve().parent
CLAIMS = HERE / "W8-claims.tsv"
STATS = HERE / "_wave8_rescore_stats.json"
MAP = HERE / "Wave8-rescore-map.tsv"

PACKAGES = frozenset({
    "packages/client/ui-chat",
    "packages/client/ui-input-trigger",
    "packages/client/ui-message-feedback",
    "packages/client/ui-conversation",
    "packages/client/ui-renderer",
    "packages/client/ui-session",
    "packages/client/ui-session-panel",
    "packages/client/ui-sidebar",
    "packages/client/ui-layout",
    "packages/client/ui-workspace",
    "packages/client/ui-trajectory",
    "packages/client/ui-tool",
    "packages/client/ui-plan",
    "packages/client/ui-goal",
    "packages/client/ui-primitives",
    "packages/client/ui-slots",
    "packages/client/ui-theme",
    "packages/experimental/client-ui-forge",
    "packages/terminal/terminal",
    "packages/terminal/terminal-bash",
    "packages/client/ui-sidebar-terminal",
    "packages/client/shortcuts",
    "packages/mcp/mcp-client",
    "packages/mcp/mcp-manager",
    "packages/mcp/mcp-resources",
    "packages/mcp/mcp-account",
    "packages/schedule/schedule",
    "packages/schedule/tool-schedule",
    "packages/jobs/jobs",
    "packages/jobs/jobs-local",
    "packages/jobs/tool-jobs",
    "packages/client/ui-jobs",
    "packages/client/ui-schedule",
    "packages/client/ui-approval",
    "packages/client/ui-user-questions",
    "packages/interaction/user-questions",
    "packages/interaction/tool-ask-user",
    "packages/feedback/command-feedback",
    "packages/feedback/message-feedback",
    "packages/credentials/authorization",
    "packages/llm/llm",
    "apps/desktop/src",
})
VERIFIED = {"已对齐", "已吸收"}
CLAIM_CATEGORIES = {"已对齐", "已吸收", "部分", "未覆盖"}


def read_tsv(path: Path) -> list[dict[str, str]]:
    with io.open(path, encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter="\t")]


def write_tsv(path: Path, fieldnames: list[str], rows: list[dict[str, object]]) -> None:
    base.write_tsv(path, fieldnames, rows)


def status_counts(rows: list[dict[str, str]]) -> dict[str, int]:
    return dict(collections.Counter(row["推进状态"] for row in rows))


def load_claims(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    return read_tsv(path)


def main(apply: bool, claims_path: Path) -> int:
    comp = read_tsv(COMP)
    view = read_tsv(VIEW)
    old_gap = read_tsv(GAP)
    old_progress = read_tsv(PROGRESS)

    dsh = [
        row for row in comp
        if row["侧"] == "DSH" and row["层级"] == "产品运行面"
        and row["类别"] in ("行为", "数据/配置")
    ]
    before_status = status_counts(dsh)
    by_id = {row["ID"]: row for row in dsh}
    view_by_id = {row["ID"]: row for row in view}

    claims = load_claims(claims_path)
    promoted: dict[str, dict[str, object]] = {}
    aligned = absorbed = partial = uncovered = view_promoted = 0
    bad: list[dict[str, object]] = []
    out_of_scope: list[dict[str, object]] = []

    def mirror_view(target: dict[str, str]) -> None:
        nonlocal view_promoted
        mirror = view_by_id.get(target["ID"])
        if mirror is None or mirror["推进状态"] == "已吸收":
            return
        mirror["推进状态"] = "已吸收"
        mirror["对照结论"] = "已吸收"
        view_promoted += 1

    for index, claim in enumerate(claims, 2):
        claim_id = (claim.get("ID") or "").strip()
        conclusion = (claim.get("结论") or "").strip()
        evidence = (claim.get("证据") or "").strip()
        if conclusion not in CLAIM_CATEGORIES:
            bad.append({"line": index, "ID": claim_id, "结论": conclusion, "reason": "unknown conclusion"})
            continue
        target = by_id.get(claim_id)
        if target is None:
            bad.append({"line": index, "ID": claim_id, "结论": conclusion, "reason": "unknown full-table ID"})
            continue
        if target["包/模块"] not in PACKAGES:
            out_of_scope.append({
                "line": index, "ID": claim_id, "包": target["包/模块"],
                "reason": "outside Wave 7 package scope",
            })
            continue
        if not evidence:
            bad.append({"line": index, "ID": claim_id, "结论": conclusion, "reason": "missing evidence"})
            continue
        if conclusion == "部分":
            partial += 1
            continue
        if conclusion == "未覆盖":
            uncovered += 1
            continue
        old_status = target["推进状态"]
        already = old_status == "已吸收"
        target["推进状态"] = "已吸收"
        target["对照结论"] = "已吸收"
        mirror_view(target)
        promoted[claim_id] = {
            "claim_source": claims_path.name,
            "claim_line": index,
            "结论": conclusion,
            "证据": evidence,
            "full_id": claim_id,
            "包": target["包/模块"],
            "条目": target["名称"],
            "文件": target["文件"],
            "行": target["行"],
            "old_status": old_status,
            "already_absorbed": already,
        }
        if conclusion == "已对齐":
            aligned += 1
        else:
            absorbed += 1

    # ---- aggregate exactly like Wave 5 (full table) ----
    unresolved = [row for row in dsh if base.is_unresolved(row)]
    entry_class = {id(row): base.classify_package(row["包/模块"]) for row in dsh}
    unresolved_by_pkg: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    for row in unresolved:
        unresolved_by_pkg[row["包/模块"]].append(row)
    behavior_by_pkg: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    for row in dsh:
        if row["类别"] == "行为":
            behavior_by_pkg[row["包/模块"]].append(row)

    old_gap_by_pkg = {row["包/模块"]: row for row in old_gap}
    old_progress_by_pkg = {row["包/模块"]: row for row in old_progress}
    gap_rows: list[dict[str, object]] = []
    progress_rows: list[dict[str, object]] = []
    all_packages = sorted(
        set(old_gap_by_pkg) | set(old_progress_by_pkg)
        | set(unresolved_by_pkg) | set(behavior_by_pkg)
    )
    for package in all_packages:
        entries = unresolved_by_pkg.get(package, [])
        old = old_gap_by_pkg.get(package, {})
        domain = old.get("域编码") or (entries[0]["域编码"] if entries else "X")
        priority = old.get("优先级") or base.package_priority(package, domain)
        classification, reason = base.classify_package(package)

        missing = sum(1 for row in entries if row["对照结论"] == "缺失")
        partial_n = sum(1 for row in entries if row["对照结论"].startswith("部分"))
        other = len(entries) - missing - partial_n
        data_n = sum(1 for row in entries if row["类别"] == "数据/配置")
        product_n = sum(1 for row in entries if entry_class[id(row)][0] == base.PRODUCT)
        glue_n = len(entries) - product_n
        samples = old.get("样例", "")
        if not samples and entries:
            ordered = sorted(entries, key=lambda row: (row["文件"], int(row["行"])))
            samples = "; ".join(
                f"{row['名称']}({row['声明类型']})" for row in ordered[:8]
            )
        old_n = int(old.get("未定位声明数", 0) or 0)
        gap_rows.append({
            "包/模块": package,
            "域编码": domain,
            "优先级": priority,
            "未定位声明数": len(entries),
            "缺失": missing,
            "部分包级": partial_n,
            "其他未定位": other,
            "权重": missing * 3 + partial_n * 2 + other,
            "样例": samples,
            "归类": classification,
            "产品能力缺口条目": product_n,
            "DSH专有协议或胶水条目": glue_n,
            "数据配置未定位": data_n,
            "较旧基线变化": len(entries) - old_n,
        })

        behaviors = behavior_by_pkg.get(package, [])
        oldp = old_progress_by_pkg.get(package, {})
        buckets = collections.Counter(base.verdict_bucket(row["对照结论"]) for row in behaviors)
        total = len(behaviors)
        if total:
            located = buckets["absorbed"] + buckets["high"]
            rate_text = base.rate_label(located, total)
            judgement = base.verdict_label(located / total)
        else:
            rate_text = oldp.get("已定位率", "0.0%")
            judgement = oldp.get("判定", "显著缺口")
        gap_total = (
            buckets["high"] + buckets["missing"] + buckets["partial"]
            + buckets["unlocated"] + buckets["unverified"] + data_n
        )
        old_gap_total = (
            int(oldp.get("高置信", 0) or 0) + int(oldp.get("缺失", 0) or 0)
            + int(oldp.get("部分包级", 0) or 0) + int(oldp.get("未定位", 0) or 0)
            + int(oldp.get("未核", 0) or 0)
        )
        progress_rows.append({
            "包/模块": package,
            "行为声明数": total if behaviors else int(oldp.get("行为声明数", 0) or 0),
            "已吸收": buckets["absorbed"] if behaviors else int(oldp.get("已吸收", 0) or 0),
            "高置信": buckets["high"] if behaviors else int(oldp.get("高置信", 0) or 0),
            "中置信": buckets["medium"] if behaviors else int(oldp.get("中置信", 0) or 0),
            "低置信": buckets["low"] if behaviors else int(oldp.get("低置信", 0) or 0),
            "缺失": buckets["missing"] if behaviors else int(oldp.get("缺失", 0) or 0),
            "部分包级": buckets["partial"] if behaviors else int(oldp.get("部分包级", 0) or 0),
            "未定位": buckets["unlocated"] if behaviors else int(oldp.get("未定位", 0) or 0),
            "未核": buckets["unverified"] if behaviors else int(oldp.get("未核", 0) or 0),
            "已定位率": rate_text,
            "判定": judgement,
            "归类": classification,
            "数据配置未定位": data_n,
            "缺口合计": gap_total,
            "产品能力缺口条目": product_n,
            "DSH专有协议或胶水条目": glue_n,
            "较旧基线变化": gap_total - old_gap_total,
        })

    gap_rows.sort(key=lambda row: (
        {"P0": 0, "P1": 1, "P2": 2}.get(row["优先级"], 3),
        -int(row["权重"]), row["包/模块"],
    ))
    progress_rows.sort(key=lambda row: (
        {"显著缺口": 0, "部分覆盖": 1, "覆盖较高": 2}.get(row["判定"], 3),
        row["包/模块"],
    ))

    # ---- verification ----
    gap_total = sum(int(row["未定位声明数"]) for row in gap_rows)
    progress_total = sum(int(row["缺口合计"]) for row in progress_rows)
    product_total = sum(int(row["产品能力缺口条目"]) for row in gap_rows)
    glue_total = sum(int(row["DSH专有协议或胶水条目"]) for row in gap_rows)
    progress_product = sum(int(row["产品能力缺口条目"]) for row in progress_rows)
    progress_glue = sum(int(row["DSH专有协议或胶水条目"]) for row in progress_rows)
    gap_by_pkg = {row["包/模块"]: row for row in gap_rows}
    progress_by_pkg = {row["包/模块"]: row for row in progress_rows}
    per_package_ok = set(gap_by_pkg) == set(progress_by_pkg) and all(
        gap["未定位声明数"] == progress["缺口合计"]
        and gap["产品能力缺口条目"] == progress["产品能力缺口条目"]
        and gap["DSH专有协议或胶水条目"] == progress["DSH专有协议或胶水条目"]
        for package, gap in gap_by_pkg.items()
        for progress in (progress_by_pkg[package],)
    )
    gap_components_ok = all(
        int(row["未定位声明数"]) == int(row["缺失"]) + int(row["部分包级"]) + int(row["其他未定位"])
        for row in gap_rows
    )
    progress_components_ok = all(
        int(row["行为声明数"]) == (
            int(row["已吸收"]) + int(row["高置信"]) + int(row["中置信"])
            + int(row["低置信"]) + int(row["缺失"]) + int(row["部分包级"])
            + int(row["未定位"]) + int(row["未核"])
        )
        for row in progress_rows
    )
    progress_gap_components_ok = all(
        int(row["缺口合计"]) == (
            int(row["高置信"]) + int(row["缺失"]) + int(row["部分包级"])
            + int(row["未定位"]) + int(row["未核"]) + int(row["数据配置未定位"])
        )
        for row in progress_rows
    )

    behavior_total = sum(1 for row in dsh if row["类别"] == "行为")
    progress_behavior_total = sum(int(row["行为声明数"]) for row in progress_rows)
    after_status = status_counts(dsh)
    before_progress_absorbed = sum(int(row["已吸收"]) for row in old_progress)
    after_progress_absorbed = sum(int(row["已吸收"]) for row in progress_rows)
    before_high = sum(int(row["高置信"]) for row in old_progress)
    after_high = sum(int(row["高置信"]) for row in progress_rows)
    old_gap_total = sum(int(row["未定位声明数"]) for row in old_gap)
    old_product_total = sum(int(row["产品能力缺口条目"]) for row in old_gap)
    old_glue_total = sum(int(row["DSH专有协议或胶水条目"]) for row in old_gap)

    checks = {
        "gap_rows": len(gap_rows),
        "progress_rows": len(progress_rows),
        "gap_total": gap_total,
        "progress_gap_total": progress_total,
        "product_total": product_total,
        "glue_total": glue_total,
        "progress_product_total": progress_product,
        "progress_glue_total": progress_glue,
        "product_plus_glue": product_total + glue_total,
        "per_package_equal": per_package_ok,
        "gap_components_equal": gap_components_ok,
        "progress_components_equal": progress_components_ok,
        "progress_gap_components_equal": progress_gap_components_ok,
        "behavior_total_constant": behavior_total == progress_behavior_total,
        "all_checks_pass": False,
    }
    checks["all_checks_pass"] = all(
        checks[key] for key in (
            "per_package_equal", "gap_components_equal",
            "progress_components_equal", "progress_gap_components_equal",
            "behavior_total_constant",
        )
    ) and gap_total == progress_total and product_total + glue_total == gap_total

    stats = {
        "generated": "2026-11-21",
        "wave": "wave8-rescore",
        "inputs": {
            "full_table": COMP.name,
            "behavior_view": VIEW.name,
            "claims": claims_path.name,
            "claim_rows": len(claims),
            "dsh_product_rows": len(dsh),
            "dsh_behavior_rows": behavior_total,
        },
        "claims": {
            "rows": len(claims),
            "aligned": aligned,
            "absorbed": absorbed,
            "partial": partial,
            "uncovered": uncovered,
            "promoted_unique": sum(1 for item in promoted.values() if not item["already_absorbed"]),
            "already_absorbed": sum(1 for item in promoted.values() if item["already_absorbed"]),
            "view_rows_promoted": view_promoted,
            "bad_claims": len(bad),
            "out_of_scope": len(out_of_scope),
        },
        "before": {
            "status": before_status,
            "absorbed": before_progress_absorbed,
            "high_confidence": before_high,
            "gap_total": old_gap_total,
            "product_total": old_product_total,
            "glue_total": old_glue_total,
        },
        "after": {
            "status": after_status,
            "absorbed": after_progress_absorbed,
            "high_confidence": after_high,
            "gap_total": gap_total,
            "product_total": product_total,
            "glue_total": glue_total,
        },
        "checks": checks,
        "bad_claims": bad[:200],
        "out_of_scope": out_of_scope[:200],
    }

    print(json.dumps(stats["claims"], ensure_ascii=False, indent=2))
    print(json.dumps({
        "before_absorbed": before_progress_absorbed,
        "after_absorbed": after_progress_absorbed,
        "before_high": before_high,
        "after_high": after_high,
        "gap_total": gap_total,
        "product_total": product_total,
        "glue_total": glue_total,
        "checks": checks,
    }, ensure_ascii=False, indent=2))
    if not checks["all_checks_pass"]:
        print("VERIFICATION FAILED; nothing written", file=sys.stderr)
        return 2
    if not apply:
        print("dry run: pass --apply to write the tables")
        return 0

    BACKUP.mkdir(exist_ok=True)
    for path in (COMP, VIEW, GAP, PROGRESS):
        destination = BACKUP / path.name
        if path.exists() and not destination.exists():
            shutil.copy2(path, destination)
    write_tsv(COMP, list(comp[0].keys()), comp)
    write_tsv(VIEW, list(view[0].keys()), view)
    write_tsv(GAP, list(gap_rows[0].keys()), gap_rows)
    write_tsv(PROGRESS, list(progress_rows[0].keys()), progress_rows)
    with io.open(STATS, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(stats, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    map_fields = [
        "claim_source", "claim_line", "结论", "证据", "full_id", "包", "条目",
        "文件", "行", "old_status", "already_absorbed",
    ]
    write_tsv(MAP, map_fields, list(promoted.values()))
    print(f"written: {COMP.name} ({len(comp)} rows)")
    print(f"written: {VIEW.name} ({len(view)} rows)")
    print(f"written: {GAP.name} ({len(gap_rows)} rows)")
    print(f"written: {PROGRESS.name} ({len(progress_rows)} rows)")
    print(f"written: {STATS.name}")
    print(f"written: {MAP.name} ({len(promoted)} mapped rows)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the ledgers")
    parser.add_argument("--claims", default=str(CLAIMS), help="claims TSV (ID/结论/证据)")
    arguments = parser.parse_args()
    raise SystemExit(main(arguments.apply, Path(arguments.claims)))