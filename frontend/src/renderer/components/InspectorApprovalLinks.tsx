import { t } from '../services/i18n';
import { useEffect, useState } from 'react';
import { ExternalLink, MessageSquareText } from 'lucide-react';
import { api } from '../services/api';
import { emitAtlasNavigate, navigationTargetFromArguments } from '../shell/panels/trajectory';

/** The subset of a redacted audit record this strip reads. */
export interface ApprovalAuditLike {
  event?: string;
  request_id?: string;
  session_id?: string;
  tool?: string;
  arguments?: Record<string, unknown> | null;
  outcome?: string;
  ts?: number;
  created_at?: number;
}

export interface ApprovalNavigationTarget {
  id: string;
  tool: string;
  path?: string;
  line?: number;
  conversationId?: string;
  outcome?: string;
}

/**
 * Project audit rows to the places the shell can navigate to. Rows without a
 * file argument and without a session id are dropped rather than inventing a
 * target; the file path itself comes from the already-redacted `arguments`.
 */
export function approvalNavigationTargets(items: readonly ApprovalAuditLike[]): ApprovalNavigationTarget[] {
  const seen = new Set<string>();
  const targets: ApprovalNavigationTarget[] = [];
  for (const item of items) {
    if (item.event && item.event !== 'decided' && item.event !== 'requested' && item.event !== 'policy_denied') continue;
    const file = navigationTargetFromArguments(item.arguments);
    const conversationId = typeof item.session_id === 'string' && item.session_id ? item.session_id : undefined;
    if (!file && !conversationId) continue;
    const id = item.request_id ?? `${item.tool ?? 'approval'}:${item.ts ?? item.created_at ?? targets.length}`;
    if (seen.has(id)) continue;
    seen.add(id);
    targets.push({
      id,
      tool: item.tool || '工具',
      path: file?.path,
      line: file?.line,
      conversationId,
      outcome: item.outcome,
    });
  }
  return targets;
}

/**
 * A thin navigation strip above the ApprovalInspectorPanel: recent approval
 * rows whose tool call named a file/session become one-click jumps. It does
 * not replace the audit table or duplicate its decisions.
 */
export default function InspectorApprovalLinks({ apiBaseUrl, connected }: { apiBaseUrl: string; connected: boolean }) {
  const [targets, setTargets] = useState<ApprovalNavigationTarget[]>([]);
  useEffect(() => {
    if (!connected) { setTargets([]); return; }
    let stale = false;
    api<{ items?: ApprovalAuditLike[] }>(apiBaseUrl, '/api/approvals/history?limit=20')
      .then((result) => { if (!stale) setTargets(approvalNavigationTargets(Array.isArray(result.items) ? result.items : [])); })
      .catch(() => { if (!stale) setTargets([]); });
    return () => { stale = true; };
  }, [apiBaseUrl, connected]);
  if (!targets.length) return null;
  return <section aria-label={t("审批记录定位")} data-approval-links className="grid gap-1.5">
    <h3 className="inspector-panel-title m-0">{t(`审批记录定位`)}</h3>
    <p className="m-0 text-[11.5px] text-fg-3">{t(`点击可直接打开右侧文件预览，或回到发起审批的会话。`)}</p>
    <ul className="m-0 grid list-none gap-1 p-0">
      {targets.slice(0, 8).map((target) => <li key={target.id} className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg bg-sunken px-2.5 py-2 text-[12px] hover:bg-hover">
        <b className="max-w-[12rem] shrink-0 truncate font-medium text-fg-2" title={target.tool}>{target.tool}</b>
        {target.path && <code className="min-w-0 flex-1 truncate font-mono text-[11px] tabular-nums text-fg-3" title={`${target.path}${target.line ? `:${target.line}` : ''}`} translate="no">{target.path}{target.line ? `:${target.line}` : ''}</code>}
        {target.outcome && <span className="shrink-0 whitespace-nowrap text-[11.5px] text-fg-3">{target.outcome}</span>}
        {target.path && <button type="button" onClick={() => { emitAtlasNavigate({ target: 'file', path: target.path, line: target.line }); }}
          className="pressable inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-brand hover:bg-hover"><ExternalLink size={11} aria-hidden="true" />{t("打开文件")}</button>}
        {target.conversationId && <button type="button" onClick={() => { emitAtlasNavigate({ target: 'chat-turn', conversationId: target.conversationId }); }}
          className="pressable inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-brand hover:bg-hover"><MessageSquareText size={11} aria-hidden="true" />{t("回到会话")}</button>}
      </li>)}
    </ul>
  </section>;
}