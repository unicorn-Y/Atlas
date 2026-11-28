import { localizeTable, t } from '../../services/i18n';
import { useState } from 'react';
import { AlertTriangle, Check, FolderLock, RotateCcw, ShieldAlert } from 'lucide-react';
import { cn } from '../../ui/cn';
import type { Step } from '../timeline';

/**
 * Structured sandbox diagnosis parsed from a failed tool result.
 *
 * Contract source (backend, read-only dependency):
 * `core/atlas/agent/tool_node.py` embeds `sandbox_diagnosis` in the tool-result
 * payload, and `core/atlas/safety/sandbox_escalation.py` defines its fields:
 * `category`, `blocked_path`, `can_escalate`, `suggested_fix`, `detail`,
 * `mode`, `escalation_target`.
 */
export interface SandboxDiagnosis {
  category: string;
  blockedPath: string | null;
  canEscalate: boolean;
  escalationTarget: string | null;
  detail: string;
  suggestedFix: string;
  mode: string | null;
}

const CATEGORY_LABEL: Record<string, string> = localizeTable({
  policy_denial: '沙箱策略拒绝',
  runner_spawn_failure: '沙箱运行器启动失败',
  acl_prep_failure: '沙箱权限准备失败',
  sandbox_unavailable: '沙箱不可用',
  sandbox_failure: '沙箱执行失败',
});

/** Known categories are the backend's `SANDBOX_DENIAL_CATEGORIES`; unknown values still render. */
export function categoryLabel(category: string): string {
  return CATEGORY_LABEL[category] ?? category;
}

function record(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}

function parseJson(value: string): unknown {
  const trimmed = value.trim();
  if (!trimmed.startsWith('{') && !trimmed.startsWith('[')) return null;
  try { return JSON.parse(trimmed) as unknown; } catch { return null; }
}

function stringValue(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function diagnosisFrom(inner: Record<string, unknown>, outer: Record<string, unknown>): SandboxDiagnosis | null {
  const category = stringValue(inner.category) || stringValue(outer.category);
  if (!category) return null;
  const blockedPath = stringValue(inner.blocked_path) || stringValue(outer.blocked_path) || null;
  return {
    category,
    blockedPath,
    canEscalate: inner.can_escalate === true || outer.can_escalate === true,
    escalationTarget: stringValue(inner.escalation_target) || stringValue(outer.escalation_target) || null,
    detail: stringValue(inner.detail) || stringValue(outer.error) || stringValue(outer.detail) || stringValue(outer.message),
    suggestedFix: stringValue(inner.suggested_fix),
    mode: stringValue(inner.mode) || stringValue(outer.sandbox_permissions) || null,
  };
}

function findDiagnosis(value: unknown, depth = 0): SandboxDiagnosis | null {
  if (depth > 6 || value === null || value === undefined) return null;
  if (typeof value === 'string') return findDiagnosis(parseJson(value), depth + 1);
  if (Array.isArray(value)) {
    for (const part of value) { const found = findDiagnosis(part, depth + 1); if (found) return found; }
    return null;
  }
  const item = record(value);
  if (!item) return null;
  const nested = record(item.sandbox_diagnosis);
  if (nested) return diagnosisFrom(nested, item);
  // Some tool layers flatten the diagnosis onto the result instead of nesting it.
  if (item.sandbox_denied === true || item.sandbox_denied === 'true') {
    return diagnosisFrom({ category: 'policy_denial', ...item }, item);
  }
  for (const key of ['data', 'result', 'error', 'response', 'content', 'payload']) {
    const found = findDiagnosis(item[key], depth + 1);
    if (found) return found;
  }
  if (Array.isArray(item.content)) {
    for (const part of item.content) { const found = findDiagnosis(part, depth + 1); if (found) return found; }
  }
  return null;
}

/** Parse `sandbox_diagnosis` from raw tool result text (or a plain failure reason). */
export function parseToolDiagnosis(result?: string, failureReason?: string): SandboxDiagnosis | null {
  const fromResult = findDiagnosis(result ?? '');
  if (fromResult) return fromResult;
  const fromReason = findDiagnosis(failureReason ?? '');
  if (fromReason) return fromReason;
  // Tool layers that only left a human-readable refusal still get a readable card,
  // but a generic sandbox failure must not be mislabelled as a policy denial.
  const fallback = `${result ?? ''} ${failureReason ?? ''}`;
  if ((result ?? '').includes('sandbox_denied') || /sandbox|沙箱/i.test(fallback)) {
    return {
      category: /policy|denied|blocked|策略|拒绝/i.test(fallback) ? 'policy_denial' : 'sandbox_failure',
      blockedPath: null,
      canEscalate: false,
      escalationTarget: null,
      detail: (failureReason ?? '').slice(0, 500),
      suggestedFix: '',
      mode: null,
    };
  }
  return null;
}

/**
 * A host may listen for this event to open an approval flow for a sandbox
 * escalation. There is no HTTP "request escalation" route today: `/api/approvals`
 * only lists and decides requests the backend already created, so the desktop
 * shell (not this component) owns creating that request. Detail contract:
 * ```
 * {
 *   kind: 'sandbox-escalation',
 *   category: string, blockedPath: string | null, mode: string | null,
 *   escalationTarget: string | null, toolName: string, toolCallId: string,
 *   runId: string, reason: string
 * }
 * ```
 * The event is a normal bubbling `CustomEvent` on `window`.
 */
export const REQUEST_APPROVAL_EVENT = 'atlas:request-approval';

export interface SandboxEscalationRequest {
  kind: 'sandbox-escalation';
  category: string;
  blockedPath: string | null;
  mode: string | null;
  escalationTarget: string | null;
  toolName: string;
  toolCallId: string;
  runId: string;
  reason: string;
}

export function requestSandboxEscalation(detail: SandboxEscalationRequest): boolean {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return false;
  return window.dispatchEvent(new CustomEvent(REQUEST_APPROVAL_EVENT, { detail }));
}

export default function ToolFailureDiagnosis({ step, runId = '' }: { step: Step; runId?: string }) {
  const [requested, setRequested] = useState(false);
  const diagnosis = parseToolDiagnosis(step.result, step.failureReason);
  if (!diagnosis) return null;
  const canRequest = diagnosis.canEscalate && Boolean(diagnosis.escalationTarget);
  const request = () => {
    const sent = requestSandboxEscalation({
      kind: 'sandbox-escalation',
      category: diagnosis.category,
      blockedPath: diagnosis.blockedPath,
      mode: diagnosis.mode,
      escalationTarget: diagnosis.escalationTarget,
      toolName: step.toolName,
      toolCallId: step.id,
      runId,
      reason: `工具 ${step.toolName} 被沙箱拦截（${diagnosis.category}），申请以 ${diagnosis.escalationTarget ?? '更宽'} 模式重试一次。`,
    });
    setRequested(sent);
  };
  return <section aria-label={t("工具失败诊断")} data-tool-diagnosis={diagnosis.category}
    className="my-2 overflow-hidden rounded-xl border border-danger/25 bg-danger-soft/40 text-[12.5px]">
    <div className="flex items-start gap-2.5 px-3 py-2.5">
      <ShieldAlert size={15} className="mt-0.5 shrink-0 text-danger" />
      <div className="min-w-0 flex-1">
        <p className="m-0 flex flex-wrap items-center gap-x-2 gap-y-1 font-medium text-heading">
          <span>{t(`工具被沙箱拦截 · ${categoryLabel(diagnosis.category)}`)}</span>
          <span className="rounded bg-danger/10 px-1.5 py-0.5 font-mono text-[10.5px] font-normal text-danger">{diagnosis.category}</span>
        </p>
        {diagnosis.blockedPath && <p className="m-0 mt-1.5 flex min-w-0 items-start gap-1.5 text-fg-2">
          <FolderLock size={12} className="mt-0.5 shrink-0 text-fg-3" />
          <span className="min-w-0 break-all">{t("被拦截路径：")}<code className="rounded bg-code px-1 py-0.5 font-mono text-[11.5px] text-fg">{diagnosis.blockedPath}</code></span>
        </p>}
        {diagnosis.detail && <p className="m-0 mt-1 break-words leading-relaxed text-fg-2">{diagnosis.detail}</p>}
        {diagnosis.suggestedFix && <p className="m-0 mt-1 break-words text-[11.5px] leading-relaxed text-fg-3">{t(`建议：${diagnosis.suggestedFix}`)}</p>}
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {canRequest ? <>
            <button type="button" onClick={request} disabled={requested}
              className="inline-flex items-center gap-1.5 rounded-lg bg-danger px-2.5 py-1 text-[12px] font-medium text-white hover:brightness-110 disabled:opacity-60">
              {requested ? <Check size={13} /> : <RotateCcw size={13} />}{requested ? t("已发出授权申请") : t("申请授权重试")}
            </button>
            <span className="text-[11px] text-fg-3">{t(`升级目标：${diagnosis.escalationTarget}`)}</span>
          </> : <span className="inline-flex items-center gap-1.5 text-[11px] text-fg-3">
            <AlertTriangle size={12} />{diagnosis.canEscalate ? t("没有更宽的模式可升级，请按建议修复。") : t("这个失败不能靠升级权限重试，请按建议修复。")}
          </span>}
          {diagnosis.mode && <span className={cn('rounded bg-sunken px-1.5 py-0.5 font-mono text-[10.5px] text-fg-3')}>{t(`当前模式 ${diagnosis.mode}`)}</span>}
        </div>
        {requested && <p role="status" className="m-0 mt-1 text-[11px] text-fg-3">{t(`已发送 ${REQUEST_APPROVAL_EVENT} 事件，等待审批服务接入后弹出确认。`)}</p>}
      </div>
    </div>
  </section>;
}