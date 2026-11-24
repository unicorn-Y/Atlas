#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Classify every one of the 372 ledger packages for the Wave 8 close-out audit.

The output is a 372-row TSV with no blank cells and no "unknown" category:

* ``已超越对齐`` / ``已吸收`` — verified production capability in Atlas
* ``设计差异（Atlas 原生替代）`` — DSH-specific protocol/glue or a DSH runtime
  that Atlas deliberately implements with its own native stack
* ``有意裁剪`` — experimental / low-value / unsupported component, with reason
* ``明确待后续`` — real product capability still missing, with concrete gap rows

Rules are deliberately conservative: a package is only called absorbed when the
ledger shows it (zero gap, or >=50% of behaviour declarations absorbed with a
small residual). Everything else stays explicitly deferred rather than being
silently promoted. Curated overrides carry a written reason.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = HERE.parent
PROGRESS = LEDGER / "Atlas-DSH-吸收进度-按包-20261120.tsv"
GAP = LEDGER / "Atlas-DSH-缺口簇-按包-20261120.tsv"
OUT = HERE / "W8-long-tail-classification.tsv"
STATS = HERE / "_wave8_long_tail_stats.json"

# (category, reason). Reasons must name the real Atlas replacement or the
# concrete DSH-only scope; "TODO"/"unknown" is not acceptable.
OVERRIDES: dict[str, tuple[str, str]] = {
    # ---- product capabilities Atlas implements and W1-W8 verified ----------
    "packages/client/ui-message-feedback": (
        "已超越对齐",
        "W8-1 FeedbackBar + structured feedback dialog + redacted turn snapshot; vitest + GUI evidence",
    ),
    "packages/feedback/message-feedback": (
        "已吸收",
        "W8-1 feedback store/API wiring reuses Atlas conversation audit path",
    ),
    "packages/feedback/command-feedback": (
        "已吸收",
        "W8-1 feedback endpoint accepts slash-command feedback with the same audit record",
    ),
    "packages/client/ui-primitives": (
        "已吸收",
        "W8-1 components/primitives/* + a11y (focus ring, keyboard nav, tooltip/popover bounds)",
    ),
    "packages/client/ui-renderer": (
        "已吸收",
        "W8-1 shell/slots error boundary + ownership unregister; Atlas slot registry",
    ),
    "packages/client/ui-slots": (
        "已吸收",
        "W8-1 slot ownership/error-boundary lifecycle covers the slot registry contract",
    ),
    "packages/client/ui-session": (
        "已吸收",
        "W7/W8 session shell + pending interaction domain (approval, user-question cards)",
    ),
    "packages/client/ui-user-questions": (
        "已吸收",
        "W8-1 UserQuestionCard (single/multi-select + free text + cancel cleanup)",
    ),
    "packages/interaction/user-questions": (
        "已吸收",
        "W8-1 pending user-question state machine with submit/cancel cleanup",
    ),
    "packages/interaction/tool-ask-user": (
        "已吸收",
        "W8-1 pending interaction domain; ask-user rendered through UserQuestionCard",
    ),
    "packages/interaction/user-approval": (
        "已吸收",
        "W7 ApprovalCard/ApprovalWarning + audit chain, re-verified in W8 GUI",
    ),
    "packages/client/ui-approval": (
        "已吸收",
        "W7 ApprovalCard/ApprovalWarning + Inspector approval audit, re-verified in W8 GUI",
    ),
    "packages/mcp/mcp-client": (
        "已吸收",
        "W8-2 OAuth 2.1/PKCE client, metadata discovery, DCR, loopback callback, single-process default",
    ),
    "packages/mcp/mcp-manager": (
        "已吸收",
        "W8-2 default path unified on McpManager; legacy client retired to explicit compat shell",
    ),
    "packages/mcp/mcp-resources": (
        "已吸收",
        "W8-2 dedicated mcp.resource.updated event across backend + both TS truths",
    ),
    "packages/mcp/mcp-account": (
        "已吸收",
        "W8-2 OAuth credentials unified in LocalCredentialStore; account flow covered by PKCE tests",
    ),
    "packages/schedule/schedule": (
        "已吸收",
        "W8-3 Goal judge/continuation moved into ScheduleEngine dispatch; run_now shares timed semantics",
    ),
    "packages/schedule/tool-schedule": (
        "已吸收",
        "W8-3 schedule tool routes through the unified ScheduleEngine facade",
    ),
    "packages/jobs/jobs": (
        "已吸收",
        "W8-3 advisory-locked jobs.json + fingerprint-checked orphan recovery",
    ),
    "packages/jobs/jobs-local": (
        "已吸收",
        "W8-3 local job engine orphan recovery marks interrupted only after PID/start-time/command fingerprint match",
    ),
    "packages/jobs/tool-jobs": (
        "已吸收",
        "W8-3 job tools share the unified JobEngine state transitions",
    ),
    "packages/client/ui-jobs": (
        "已吸收",
        "W7 ActiveTasksBar + terminal Jobs attach/cancel; W8-3 backend semantics verified",
    ),
    "packages/client/ui-schedule": (
        "已吸收",
        "W7/W8 schedules page reads the unified ScheduleEngine facade",
    ),
    "packages/sandbox/sandbox": (
        "已吸收",
        "sandbox policy + Windows ACL/Job implementations with zero ledger gap",
    ),
    "packages/sandbox/sandbox-windows-acl": (
        "已超越对齐",
        "Atlas windows_acl_sandbox/windows_job_sandbox exceed the DSH declaration surface; 64 absorbed rows",
    ),
    "packages/credentials/credentials": (
        "已吸收",
        "Atlas credentials/credential_store with OS credential backend; 24 absorbed rows",
    ),
    "packages/credentials/credentials-local": (
        "已超越对齐",
        "LocalCredentialStore + OS credential backend; 43 absorbed rows, 4 residual declarations",
    ),
    "packages/credentials/authorization": (
        "已吸收",
        "W8-2 OAuth authorization code + PKCE flow embodied in mcp/oauth.py",
    ),
    "packages/client/ui-layout": (
        "已吸收",
        "W7 Layout drag/collapse/keyboard/deep-link; 12 absorbed rows",
    ),
    "packages/client/ui-theme": (
        "已吸收",
        "W7 theme tokens + W8 global theme coverage across shell/composer/panels",
    ),
    "packages/client/shortcuts": (
        "已吸收",
        "W7 useShortcuts registry + W8 multi-window/shortcut GUI verification",
    ),
    "packages/terminal/terminal": (
        "已超越对齐",
        "W7 real winpty PTY + 512K ring + job-tree termination; W8 real-shell echo GUI",
    ),
    "packages/terminal/terminal-bash": (
        "已吸收",
        "W7/W8 PTY shell backend with pipe fallback for hosts without pywinpty",
    ),
    "packages/client/ui-sidebar-terminal": (
        "已吸收",
        "W7 multi-tab terminal + Jobs attach verified in GUI",
    ),
    "packages/experimental/client-ui-forge": (
        "已吸收",
        "W7 ReviewComposer/reviewQueue replaces the DSH Forge review flow; GUI verified",
    ),
    "packages/experimental/inspector": (
        "设计差异（Atlas 原生替代）",
        "Atlas Inspector (shell/Inspector.tsx + tabs/panels) is a native replacement, not the DSH experimental inspector tree",
    ),
    # ---- DSH runtime/protocol deliberately replaced by the native stack ---
    "packages/api/gateway": (
        "设计差异（Atlas 原生替代）",
        "Atlas FastAPI application/AppServices is the gateway; no DSH gateway process",
    ),
    "packages/api/session-controller": (
        "设计差异（Atlas 原生替代）",
        "Atlas run_drive/session projections own session control; no separate controller process",
    ),
    "packages/api/terminal-controller": (
        "设计差异（Atlas 原生替代）",
        "Atlas terminal_pty_router + PTY manager implement the terminal controller natively",
    ),
    "packages/typert/generator": (
        "设计差异（Atlas 原生替代）",
        "DSH TypeRT codegen has no Atlas analogue; Atlas uses Python typing at runtime",
    ),
    "packages/subprocess/subprocess-local": (
        "设计差异（Atlas 原生替代）",
        "Atlas local_execution + WindowsJob/ACL sandbox replace the DSH subprocess package",
    ),
    "packages/session/session-persistence-jsonl": (
        "设计差异（Atlas 原生替代）",
        "Atlas persists sessions in the engine SQLite store instead of JSONL files",
    ),
    "packages/session/session-persistence-sqlite": (
        "已吸收",
        "Atlas engine state.db is the SQLite persistence layer; schema/behaviour covered by engine tests",
    ),
    "packages/experimental/webworker-runtime": (
        "设计差异（Atlas 原生替代）",
        "Atlas runs tools/kernels in Python and Electron main/renderer, not a web-worker runtime",
    ),
    "packages/experimental/liveshare": (
        "有意裁剪",
        "Collaborative live-share is out of scope for a local-first single-user assistant",
    ),
    "packages/experimental/browser-use-chrome-devtools-mcp": (
        "设计差异（Atlas 原生替代）",
        "Atlas integrates browser automation through its own MCP/tool surface instead of this DSH package",
    ),
    "packages/experimental/browser-use-playwright-mcp": (
        "设计差异（Atlas 原生替代）",
        "Atlas Playwright use is confined to e2e verification, not a shipped browser-use runtime",
    ),
    "packages/experimental/computer-use-cua-driver-mcp": (
        "设计差异（Atlas 原生替代）",
        "Atlas computer-use tools bind native desktop APIs directly; no CUA MCP driver",
    ),
    "packages/experimental/cua-mcp": (
        "设计差异（Atlas 原生替代）",
        "Atlas computer-use tools bind native desktop APIs directly; no CUA MCP driver",
    ),
    "apps/desktop-host/src": (
        "设计差异（Atlas 原生替代）",
        "Atlas Electron main process (frontend/src/main) is the desktop host",
    ),
    "apps/desktop/src": (
        "设计差异（Atlas 原生替代）",
        "Atlas Electron + React renderer is the desktop app; W8 multi-window/deep-link verified",
    ),
    "apps/cli/src": (
        "已吸收",
        "Atlas CLI/repl exists in core/atlas/cli with separate CLI_EVENTS contract",
    ),
    # ---- experimental / low-value components intentionally cut ------------
    "packages/experimental/session-inspector": (
        "有意裁剪",
        "DSH experimental session-inspector is superseded by Atlas Inspector trajectory/files panels",
    ),
    "packages/experimental/forge-session": (
        "有意裁剪",
        "DSH experimental forge session runtime is not shipped; Atlas Forge review flow is the product surface",
    ),
    "packages/experimental/tool-session-query": (
        "有意裁剪",
        "Experimental query tool superseded by Atlas session_queries + query tools",
    ),
    "packages/experimental/session-title-all-prompts-llm": (
        "有意裁剪",
        "Experimental title strategy; Atlas ships title-first-prompt/LLM strategies",
    ),
}

CUT_PREFIXES = ("packages/experimental/",)
CUT_SUFFIX_REASONS = {
    "android": "Android emulator is not a target platform for Atlas desktop",
    "emulator": "Emulator integration is not a target platform for Atlas desktop",
    "liveshare": "Collaborative live-share is out of scope for a local-first assistant",
    "webworker": "Atlas has a native Python/Electron runtime instead of a web-worker runtime",
}


def read_tsv(path: Path) -> list[dict[str, str]]:
    with io.open(path, encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter="\t")]


def as_int(row: dict[str, str], key: str) -> int:
    try:
        return int(str(row.get(key, "0")).replace(",", "") or 0)
    except ValueError:
        return 0


def classify(package: str, progress: dict[str, str], gap: dict[str, str]) -> tuple[str, str]:
    override = OVERRIDES.get(package)
    if override:
        return override
    total = as_int(progress, "行为声明数")
    absorbed = as_int(progress, "已吸收")
    gap_total = as_int(progress, "缺口合计")
    classification = progress.get("归类", "")
    if gap_total == 0:
        return ("已吸收", "ledger gap is zero; all behaviour declarations resolved")
    if total and absorbed / total >= 0.5 and gap_total <= 50:
        return (
            "已吸收",
            f"{absorbed}/{total} behaviour declarations absorbed; residual gap {gap_total} listed",
        )
    if "DSH专有协议或胶水" in classification:
        return (
            "设计差异（Atlas 原生替代）",
            "ledger classification is DSH-specific protocol/glue; only semantics apply to Atlas",
        )
    if package.startswith(CUT_PREFIXES):
        lowered = package.lower()
        for token, reason in CUT_SUFFIX_REASONS.items():
            if token in lowered:
                return ("有意裁剪", reason)
        return (
            "有意裁剪",
            "DSH experimental package; no product surface shipped or required by Atlas",
        )
    gap_note = (
        f"missing={as_int(gap, '缺失')}, partial={as_int(gap, '部分包级')}, "
        f"other={as_int(gap, '其他未定位')}"
    )
    samples = (gap.get("样例") or "").strip()
    reason = f"product-capability gap remains ({gap_note})"
    if samples:
        reason += f"; top: {samples[:300]}"
    return ("明确待后续", reason)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--progress", default=str(PROGRESS))
    parser.add_argument("--gap", default=str(GAP))
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    progress_rows = read_tsv(Path(args.progress))
    gap_by_pkg = {row["包/模块"]: row for row in read_tsv(Path(args.gap))}

    out_rows: list[dict[str, object]] = []
    counts: dict[str, int] = {}
    for row in progress_rows:
        package = row["包/模块"]
        category, reason = classify(package, row, gap_by_pkg.get(package, {}))
        counts[category] = counts.get(category, 0) + 1
        out_rows.append({
            "包/模块": package,
            "最终定性": category,
            "定性依据": reason,
            "行为声明数": as_int(row, "行为声明数"),
            "已吸收": as_int(row, "已吸收"),
            "缺口合计": as_int(row, "缺口合计"),
            "判定": row.get("判定", ""),
            "台账归类": row.get("归类", ""),
            "产品能力缺口条目": as_int(row, "产品能力缺口条目"),
            "DSH专有协议或胶水条目": as_int(row, "DSH专有协议或胶水条目"),
        })

    out_rows.sort(key=lambda item: (
        ["已超越对齐", "已吸收", "设计差异（Atlas 原生替代）", "有意裁剪", "明确待后续"].index(item["最终定性"]),
        -int(item["缺口合计"]),
        item["包/模块"],
    ))
    with io.open(args.out, "w", encoding="utf-8", newline="\n") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(out_rows[0]), delimiter="\t")
        writer.writeheader()
        writer.writerows(out_rows)

    stats = {
        "packages": len(out_rows),
        "categories": counts,
        "unclassified": len(out_rows) - sum(counts.values()),
        "deferred_gap_total": sum(
            int(row["缺口合计"]) for row in out_rows if row["最终定性"] == "明确待后续"
        ),
        "output": str(Path(args.out)),
    }
    STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())