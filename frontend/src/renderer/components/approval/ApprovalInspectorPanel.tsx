import { localizeTable, t } from '../../services/i18n';
/** Inspector 审批审计：历史决策流水 + 当前生效的会话级细粒度授权。 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { RefreshCw, ShieldCheck, ShieldOff } from 'lucide-react';
import { api } from '../../services/api';
import { cn } from '../../ui/cn';

/** 一条审计记录（后端 JSONL 已脱敏）。 */
export interface ApprovalAuditRecord {
  readonly event?: string;
  readonly request_id?: string;
  readonly session_id?: string;
  readonly tool?: string;
  readonly call_id?: string | null;
  readonly risk?: string;
  readonly operation?: string;
  readonly outcome?: string;
  readonly decision?: string;
  readonly actor?: string;
  readonly source?: string;
  readonly reason?: string | null;
  readonly decision_reason?: string | null;
  readonly arguments?: Record<string, unknown> | null;
  readonly age_ms?: number;
  readonly ts?: number;
  readonly created_at?: number;
}

interface ApprovalHistory { readonly path?: string; readonly items?: ApprovalAuditRecord[] }
interface ApprovalGrantRow {
  readonly session_id?: string;
  readonly tool?: string;
  readonly path_prefix?: string | null;
  readonly risk?: string;
  readonly created_at?: number;
  readonly request_id?: string;
}
interface GrantsResponse { readonly grants?: ApprovalGrantRow[] }

const EVENT_LABEL: Record<string, string> = localizeTable({
  requested: '请求审批',
  decided: '已决策',
  cancelled: '已取消',
  grant_created: '记录会话授权',
  policy_denied: '策略自动拒绝',
});
const OUTCOME_LABEL: Record<string, string> = localizeTable({
  'allowed-once': '允许一次',
  rejected: '拒绝',
  cancelled: '取消',
  unavailable: '不可用',
});
const RISK_LABEL: Record<string, string> = localizeTable({ low: '低', medium: '中', high: '高', critical: '严重' });
const RISK_CLASS: Record<string, string> = {
  low: 'bg-ok-soft text-ok',
  medium: 'bg-sunken text-fg-2',
  high: 'bg-warn-soft text-warn',
  critical: 'bg-danger-soft text-danger',
};

function riskBadge(risk?: string) {
  const key = String(risk || '').toLowerCase();
  if (!key) return null;
  return <span data-risk={key} className={cn('shrink-0 rounded-md px-1.5 py-0.5 text-[10.5px] font-medium', RISK_CLASS[key] ?? 'bg-sunken text-fg-3')}>{t(`
 ${RISK_LABEL[key] ?? key}风险
 `)}</span>;
}

function timeOf(seconds?: number): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return '';
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
}

function durationOf(record: ApprovalAuditRecord): string {
  if (typeof record.age_ms !== 'number' || !Number.isFinite(record.age_ms)) return '';
  return record.age_ms < 1000 ? `${record.age_ms} ms` : `${(record.age_ms / 1000).toFixed(1)} s`;
}

function argumentText(argumentsValue?: Record<string, unknown> | null): string {
  if (!argumentsValue || typeof argumentsValue !== 'object') return '';
  const entries = Object.entries(argumentsValue).filter(([, value]) => value !== undefined && value !== null && value !== '');
  if (entries.length === 0) return '';
  try { return JSON.stringify(Object.fromEntries(entries)); } catch { return ''; }
}

/**
 * 「审批审计」Inspector 面板。
 *
 * 数据全部来自后端只读审计面：`/api/approvals/history` 是已脱敏的 JSONL
 * 流水，`/api/approvals/grants` 是服务进程内的会话授权。一键撤销调用带查询
 * 参数的 `DELETE /api/approvals/grants`，成功后重新拉取两张表。
 */
export function ApprovalInspectorPanel({ apiBaseUrl, connected = true }: {
  readonly apiBaseUrl: string;
  readonly connected?: boolean;
}) {
  const [history, setHistory] = useState<ApprovalHistory | null>(null);
  const [grants, setGrants] = useState<ApprovalGrantRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [revoking, setRevoking] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    if (!connected) { setHistory(null); setGrants([]); setError(''); return; }
    let stale = false;
    setLoading(true);
    setError('');
    Promise.all([
      api<ApprovalHistory>(apiBaseUrl, '/api/approvals/history?limit=100'),
      api<GrantsResponse>(apiBaseUrl, '/api/approvals/grants'),
    ]).then(([historyResult, grantsResult]) => {
      if (stale) return;
      setHistory(historyResult);
      setGrants(Array.isArray(grantsResult.grants) ? grantsResult.grants : []);
    }).catch((exc: unknown) => {
      if (!stale) setError(exc instanceof Error ? exc.message : String(exc));
    }).finally(() => { if (!stale) setLoading(false); });
    return () => { stale = true; };
  }, [apiBaseUrl, connected, refresh]);

  const items = useMemo(() => (Array.isArray(history?.items) ? history.items : []).slice(0, 100), [history]);
  const revoke = useCallback(async (grant: ApprovalGrantRow) => {
    const key = `${grant.session_id ?? ''}|${grant.tool ?? ''}|${grant.path_prefix ?? ''}`;
    setRevoking(key);
    setNotice('');
    setError('');
    const query = new URLSearchParams({
      session_id: String(grant.session_id ?? ''),
      tool: String(grant.tool ?? ''),
    });
    if (grant.path_prefix) query.set('path_prefix', grant.path_prefix);
    try {
      await api<{ revoked?: boolean }>(
        apiBaseUrl, `/api/approvals/grants?${query.toString()}`, { method: 'DELETE' },
      );
      setNotice(t(`已撤销 ${grant.tool ?? ''} 的会话授权。`));
      setRefresh((value) => value + 1);
    } catch (exc: unknown) {
      const message = exc instanceof Error ? exc.message : String(exc);
      setError(message.includes('HTTP 404')
        ? t(`撤销失败：这条授权已不存在（可能已在别处撤销）。${message}`)
        : t(`撤销失败：${message}`));
    } finally {
      setRevoking('');
    }
  }, [apiBaseUrl]);

  if (!connected) {
    return <p className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-3" data-approval-inspector="">{t(`后端没有连接，审批审计不可用。`)}</p>;
  }

  return <section aria-label={t("审批审计")} data-approval-inspector="" className="grid gap-4 text-[13px]">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <p className="m-0 text-[12px] text-fg-3">
        {loading ? t("正在读取审批流水…") : t(`${items.length} 条审计记录 · ${grants.length} 条生效授权`)}
      </p>
      <button type="button" onClick={() => setRefresh((value) => value + 1)} disabled={loading}
        className="inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[12px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50">
        <RefreshCw size={13} />{t("刷新")}
      </button>
    </header>

    {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">{error}</p>}
    {notice && <p role="status" className="m-0 rounded-lg bg-ok-soft px-3 py-2 text-[12px] text-ok">{notice}</p>}

    <section aria-label={t("当前生效的会话授权")}>
      <h3 className="m-0 mb-2 flex items-center gap-1.5 text-[12.5px] font-semibold text-fg-2">
        <ShieldCheck size={13} />{t("生效中的细粒度授权")}
      </h3>
      {grants.length === 0
        ? <p className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-3" data-approval-grants-empty="">
            {t("没有常驻授权。每次审批都只对当次调用生效。")}
          </p>
        : <ul className="m-0 grid list-none gap-2 p-0">
          {grants.map((grant) => {
            const key = `${grant.session_id ?? ''}|${grant.tool ?? ''}|${grant.path_prefix ?? ''}`;
            return <li key={key} data-approval-grant={key}
              className="rounded-xl card-surface p-3">
              <div className="flex flex-wrap items-center gap-2">
                <code className="min-w-0 truncate font-mono text-[12px] text-fg">{grant.tool || t("未知工具")}</code>
                {riskBadge(grant.risk)}
                <span className="text-[11.5px] text-fg-3">{timeOf(grant.created_at)}</span>
                <button type="button" onClick={() => void revoke(grant)} disabled={revoking === key}
                  aria-label={t(`撤销 ${grant.tool ?? ''} 的会话授权`)}
                  className="ml-auto inline-flex h-7 shrink-0 items-center gap-1 rounded-lg px-2 text-[12px] text-fg-3 hover:bg-hover hover:text-danger disabled:opacity-50">
                  <ShieldOff size={13} />{revoking === key ? t("撤销中…") : t("撤销")}
                </button>
              </div>
              <p className="m-0 mt-1 break-all text-[11.5px] text-fg-3">{t(`
 会话 ${grant.session_id || '—'} · 范围 ${grant.path_prefix || t("整个工具")}
 `)}</p>
            </li>;
          })}
        </ul>}
    </section>

    <section aria-label={t("审批历史流水")}>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold text-fg-2">{t(`审批历史`)}</h3>
      {!history && loading
        ? <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-3">{t(`正在读取审批流水…`)}</p>
        : items.length === 0
          ? <p className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12.5px] text-fg-3" data-approval-history-empty="">
              {t("还没有审批记录。工具需要授权、或插件安装脚本待批时，这里会出现。")}
            </p>
          : <ol className="m-0 grid list-none gap-2 p-0">
            {items.map((record, index) => {
              const argumentsText = argumentText(record.arguments);
              const outcome = record.outcome ? OUTCOME_LABEL[record.outcome] ?? record.outcome : '';
              const decision = record.decision ? (record.decision === 'allow_session' ? t("允许本会话") : record.decision === 'allow' ? t("允许一次") : t("拒绝")) : '';
              const when = timeOf(record.ts ?? record.created_at);
              const duration = durationOf(record);
              return <li key={`${record.request_id ?? 'record'}-${index}`} data-approval-record={record.event ?? 'unknown'}
                className="rounded-xl card-surface p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <b className="text-[12.5px] font-medium text-fg">{EVENT_LABEL[record.event ?? ''] ?? record.event ?? t("记录")}</b>
                  {riskBadge(record.risk)}
                  <code className="min-w-0 truncate font-mono text-[11.5px] text-fg-2">{record.tool || record.operation || '—'}</code>
                  {outcome && <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-2" data-outcome={record.outcome}>{outcome}</span>}
                  {when && <time className="text-[11.5px] text-fg-3">{when}</time>}
                  {duration && <span className="text-[11.5px] text-fg-3">{t(`耗时 ${duration}`)}</span>}
                </div>
                <p className="m-0 mt-1 break-all text-[11.5px] text-fg-3">{t(`
 决策人 ${record.actor || '—'}${decision ? ` · ${decision}` : ''}${record.source ? t(` · 来源 ${record.source}`) : ''}
 ${record.session_id ? t(` · 会话 ${record.session_id}`) : ''}
 `)}</p>
                {(record.reason || record.decision_reason) && <p className="m-0 mt-1 break-words text-[12px] leading-[1.6] text-fg-2">
                  {record.decision_reason || record.reason}
                </p>}
                {argumentsText && <pre className="m-0 mt-1.5 max-h-32 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-sunken p-2 font-mono text-[11px] leading-[1.5] text-fg-2">{argumentsText}</pre>}
              </li>;
            })}
          </ol>}
    </section>
    {history?.path && <p className="m-0 break-all font-mono text-[10.5px] text-fg-3">{t(`审计落盘：${history.path}`)}</p>}
  </section>;
}

export default ApprovalInspectorPanel;