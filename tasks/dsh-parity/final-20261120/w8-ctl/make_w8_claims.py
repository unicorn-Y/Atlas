#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build ``W8-claims.tsv`` from ledger rows Wave 8 verifiably implements.

Every (package, declaration-name) pair must resolve to exactly one DSH row in
the full table. The rescore script rejects unknown ids, out-of-scope packages,
duplicate names that cannot be disambiguated, and claims without evidence.

Evidence is always a production file plus a test or a real Electron receipt.
Rows that only have a component name without an exercised production path are
deliberately left out: the Wave 8 close-out must not promote on vibes.
"""

from __future__ import annotations

import argparse
import csv
import io
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
LEDGER = HERE.parent
FULL = LEDGER / "Atlas-DSH-双向全量对照表-20261120.tsv"
OUT = HERE / "W8-claims.tsv"

GUI = "frontend/e2e/w8-gui-smoke.mjs + w8-master/gui-smoke.json (real Electron)"
PRIM = "frontend/src/renderer/components/primitives"
SLOTS = "frontend/src/renderer/shell/slots"
INTER = "frontend/src/renderer/components/interaction"
MSG = "frontend/src/renderer/components/message-actions"


def prim(name: str, test: str | None = None) -> str:
    test = test or f"{name}.test.tsx"
    return f"{PRIM}/{name}.tsx + {PRIM}/{test}"


# (package, declaration-name, conclusion, evidence)
CLAIMS: list[tuple[str, str, str, str]] = [
    # ---- W8-1 ui-primitives: exact DSH exports we implement --------------
    ("packages/client/ui-primitives", "Checkbox", "已吸收", prim("Checkbox")),
    ("packages/client/ui-primitives", "HoverCard", "已吸收", prim("HoverCard")),
    ("packages/client/ui-primitives", "InlineEditor", "已吸收", prim("InlineEditor")),
    ("packages/client/ui-primitives", "Menu", "已吸收", prim("Menu", "primitives.test.tsx")),
    ("packages/client/ui-primitives", "PathLabel", "已吸收", prim("PathLabel")),
    ("packages/client/ui-primitives", "Pill", "已吸收", prim("Pill")),
    ("packages/client/ui-primitives", "SegmentedControl", "已吸收", prim("SegmentedControl")),
    ("packages/client/ui-primitives", "SegmentedTabs", "已吸收", prim("SegmentedTabs")),
    ("packages/client/ui-primitives", "ShortcutKeys", "已吸收", prim("ShortcutKeys")),
    ("packages/client/ui-primitives", "StateDot", "已吸收", prim("StateDot")),
    ("packages/client/ui-primitives", "Switch", "已吸收", prim("Switch")),
    ("packages/client/ui-primitives", "Tag", "已吸收", prim("Tag")),
    ("packages/client/ui-primitives", "Toast", "已吸收", prim("Toast")),
    ("packages/client/ui-primitives", "Tooltip", "已吸收", prim("Tooltip", "a11y.test.tsx")),
    ("packages/client/ui-primitives", "focusWithoutRing", "已吸收",
     f"{PRIM}/focusRing.ts + {PRIM}/focusRing.test.ts"),
    ("packages/client/ui-primitives", "isMobileDevice", "已吸收",
     f"{PRIM}/focusRing.ts + {PRIM}/focusRing.test.ts"),
    ("packages/client/ui-primitives", "fileSizeText", "已吸收",
     f"{PRIM}/clipboard.ts + {PRIM}/clipboard.test.tsx"),
    # ---- W8-1 message feedback ------------------------------------------
    ("packages/client/ui-message-feedback", "FeedbackDialog", "已吸收",
     f"{MSG}/FeedbackDialog.tsx + {MSG}/FeedbackDialog.test.tsx + " + GUI),
    # ---- W8-1 slot ownership / boundaries --------------------------------
    ("packages/client/ui-renderer", "SlotErrorBoundary", "已吸收",
     f"{SLOTS}/SlotErrorBoundary.tsx + {SLOTS}/SlotErrorBoundary.test.tsx + " + GUI),
    ("packages/client/ui-renderer", "SlotOutlet", "已吸收",
     f"{SLOTS}/SlotOutlet.tsx + {SLOTS}/SlotOutlet.test.tsx"),
    ("packages/client/ui-renderer", "SlotRegistry", "已吸收",
     f"{SLOTS}/ownership.ts + {SLOTS}/ownership.test.ts"),
    # ---- W8-1 pending question domain ------------------------------------
    ("packages/client/ui-user-questions", "PendingQuestion", "已吸收",
     f"{INTER}/pendingQuestion.ts + {INTER}/pendingQuestion.test.ts + {INTER}/PendingQuestionCard.test.tsx"),
    # ---- W8-2 MCP OAuth / resources / manager ----------------------------
    ("packages/mcp/mcp-client", "assertOAuthUrl", "已吸收",
     "core/atlas/mcp/oauth_flow.py::validate_oauth_url + core/tests/test_w8_mcp_hardening.py"),
    ("packages/mcp/mcp-client", "McpOAuthCredentials", "已吸收",
     "core/atlas/mcp/oauth.py::OAuthCredentialManager + core/tests/test_w8_mcp_hardening.py"),
    ("packages/mcp/mcp-client", "McpOAuthAuthorization", "已吸收",
     "core/atlas/mcp/oauth_flow.py::OAuthAuthorizationFlow + core/tests/test_w8_mcp_hardening.py"),
    ("packages/mcp/mcp-client", "McpOAuthAuthorization.start", "已吸收",
     "core/atlas/mcp/oauth_flow.py::authorize_mcp_server + core/tests/test_w8_mcp_hardening.py"),
    ("packages/mcp/mcp-client", "syncTools", "已吸收",
     "core/atlas/mcp/manager.py::refresh_tools + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-manager", "McpServerManager", "已吸收",
     "core/atlas/mcp/manager.py::McpManager + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-manager", "McpServerManager.list", "已吸收",
     "core/atlas/mcp/manager.py::list_servers + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-manager", "McpServerManager.register", "已吸收",
     "core/atlas/mcp/manager.py::register_all + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-manager", "McpServerManager.restart", "已吸收",
     "core/atlas/mcp/manager.py::restart_server + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-manager", "McpServerManager.stop", "已吸收",
     "core/atlas/mcp/manager.py::stop_all + core/tests/test_w6_mcp_manager.py"),
    ("packages/mcp/mcp-resources", "registerResourceTools", "已吸收",
     "core/atlas/mcp/startup.py::McpResourceEventBridge + core/tests/test_w8_mcp_hardening.py"),
    ("packages/mcp/mcp-account", "ServerAccount", "已吸收",
     "core/atlas/mcp/account.py::McpAccountBinding + core/tests/test_w6_mcp_manager.py"),
    # ---- W8-3 schedule unification ---------------------------------------
    ("packages/schedule/schedule", "ScheduleService", "已吸收",
     "core/atlas/automation/schedule_engine.py::ScheduleEngine + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "ScheduleService.create", "已吸收",
     "core/atlas/api/schedules_router.py::ScheduleFacade.create + core/tests/test_w7_schedules_facade.py"),
    ("packages/schedule/schedule", "ScheduleService.list", "已吸收",
     "core/atlas/api/schedules_router.py::ScheduleFacade.merged_list + core/tests/test_w7_schedules_facade.py"),
    ("packages/schedule/schedule", "ScheduleService.view", "已吸收",
     "core/atlas/api/schedules_router.py::ScheduleFacade.get + core/tests/test_w7_schedules_facade.py"),
    ("packages/schedule/schedule", "ScheduleService.history", "已吸收",
     "core/atlas/automation/schedule_engine.py::ScheduleEngine.history + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "ScheduleService.run", "已吸收",
     "core/atlas/api/schedules_router.py::ScheduleFacade.run_now + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "ScheduleRuntime.runNow", "已吸收",
     "core/atlas/api/schedules_router.py::ScheduleFacade.run_now + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "ScheduleRuntime.deliverDue", "已吸收",
     "core/atlas/automation/schedule_engine.py::ScheduleEngine.tick + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "ScheduleInputError", "已吸收",
     "core/atlas/automation/schedule_engine.py::ScheduleValidationError + core/tests/test_w8_schedule_unification.py"),
    ("packages/schedule/schedule", "resolveEveryOccurrence", "已吸收",
     "core/atlas/automation/schedule_engine.py::IntervalRule + core/tests/test_w6_schedule_backend.py"),
    # ---- W8-3 jobs unification -------------------------------------------
    ("packages/jobs/jobs", "JobRegistry", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.start", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.start + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.list", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.list + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.get", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.get + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.read", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.read + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.kill", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.cancel + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.wait", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.wait + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs", "JobRegistry.remove", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine.remove + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs-local", "LocalJobRegistry", "已吸收",
     "core/atlas/jobs/engine.py::JobEngine + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs-local", "OutputRing", "已吸收",
     "core/atlas/jobs/engine.py::BoundedOutput + core/tests/test_w8_schedule_unification.py"),
    ("packages/jobs/jobs-local", "isTerminal", "已吸收",
     "core/atlas/jobs/engine.py::_record_is_terminal + core/tests/test_w8_schedule_unification.py"),
    # ---- W7 approvals reclaimed under the Wave 8 package set -------------
    ("packages/client/ui-approval", "ApprovalCard", "已吸收",
     "frontend/src/renderer/components/approval/ApprovalCard.tsx + ApprovalCard.test.tsx + " + GUI),
    ("packages/client/ui-approval", "ApprovalWarning", "已吸收",
     "frontend/src/renderer/components/approval/ApprovalWarning.tsx + ApprovalWarning.test.tsx + " + GUI),
    ("packages/client/ui-approval", "ApprovalPanel", "已吸收",
     "frontend/src/renderer/components/approval/ApprovalPanel.tsx + ApprovalPanel.test.tsx"),
    ("packages/client/ui-approval", "PendingApproval", "已吸收",
     "frontend/src/renderer/components/approval/pendingApproval.ts + pendingApproval.test.ts + " + GUI),
    ("packages/client/ui-approval", "settlePendingComposer", "已吸收",
     "frontend/src/renderer/components/approval/pendingApproval.ts + pendingApproval.test.ts"),
    # ---- W8-4 stream resilience / desktop / global theme / shortcuts -----
    ("packages/llm/llm", "resolveRetryPolicy", "已吸收",
     "core/atlas/models/stream_resilience.py::StreamResiliencePolicy + core/tests/test_w8_stream_resilience.py"),
    ("packages/llm/llm", "resolveBackoff", "已吸收",
     "core/atlas/models/stream_resilience.py::StreamResilienceManager backoff + core/tests/test_w8_stream_resilience.py::test_retry_uses_exponential_backoff_and_jitter"),
    ("packages/llm/llm", "LlmRuntime.stream", "已吸收",
     "core/atlas/models/router.py::ModelRouter.stream + core/tests/test_w8_stream_resilience.py::test_router_stream_retries_tls_eof_then_succeeds"),
    ("packages/llm/llm", "LlmAdapter.stream", "已吸收",
     "core/atlas/models/router.py::ModelRouter.stream + core/tests/test_w8_stream_resilience.py::test_router_stream_falls_back_to_non_stream_once"),
    ("apps/desktop/src", "createWindow", "已吸收",
     "frontend/src/main/electron.ts::createWindow + frontend/src/main/electron.multiWindow.test.ts + " + GUI),
    ("apps/desktop/src", "installDesktopShortcuts", "已吸收",
     "frontend/src/renderer/hooks/useShortcuts.ts + useShortcuts.test.tsx + " + GUI),
    ("packages/client/ui-theme", "ThemeRuntime.setTheme", "已吸收",
     "frontend/src/renderer/theme/tokens.ts::globalThemeVariables/appThemeIds + tokens.test.ts + " + GUI),
    ("packages/client/ui-theme", "ThemeRuntime.buildSnapshot", "已吸收",
     "frontend/src/renderer/theme/tokens.ts::globalThemeVariables + tokens.test.ts"),
]


def read_tsv(path: pathlib.Path) -> list[dict[str, str]]:
    with io.open(path, encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter="\t")]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--check", action="store_true", help="validate without writing")
    args = parser.parse_args()

    rows = read_tsv(FULL)
    index: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        if row["侧"] != "DSH" or row["层级"] != "产品运行面":
            continue
        if row["类别"] not in ("行为", "数据/配置"):
            continue
        index.setdefault((row["包/模块"], row["名称"]), []).append(row["ID"])

    out: list[dict[str, str]] = []
    bad: list[str] = []
    for package, name, conclusion, evidence in CLAIMS:
        ids = index.get((package, name), [])
        if len(ids) != 1:
            bad.append(f"{package} :: {name} -> {len(ids)} ids")
            continue
        out.append({
            "ID": ids[0],
            "结论": conclusion,
            "证据": evidence,
            "包": package,
            "名称": name,
        })

    for item in bad:
        print("REJECT", item, file=sys.stderr)
    print(f"claims={len(out)} rejected={len(bad)}")
    if bad:
        return 2
    if args.check:
        return 0
    pathlib.Path(args.out).write_text(
        "ID\t结论\t证据\t包\t名称\n"
        + "\n".join(
            f"{row['ID']}\t{row['结论']}\t{row['证据']}\t{row['包']}\t{row['名称']}"
            for row in out
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"written: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())