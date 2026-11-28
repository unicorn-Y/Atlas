import { t } from '../../services/i18n';
import { useCallback, useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { Button } from '../../ui/Button';
import { Tag } from '../primitives/Tag';
import { FEEDBACK_REASONS, fetchFeedbackAudit, type FeedbackAuditSummary } from './feedbackClient';

/**
 * Inspector half of the feedback audit: aggregate counts plus the newest
 * mutations from `/api/feedback/audit`. The ledger never contains note text,
 * so this view can show `note_present` without leaking what was written.
 */
export function FeedbackAuditPanel({ apiBaseUrl, connected, refreshKey }: {
  apiBaseUrl: string;
  connected: boolean;
  /** External refresh trigger (conversation/run change). */
  refreshKey?: string;
}) {
  const [audit, setAudit] = useState<FeedbackAuditSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(() => {
    if (!connected) return;
    setLoading(true);
    setError(null);
    void fetchFeedbackAudit(apiBaseUrl, 20).then((result) => {
      if (result.ok) setAudit(result.audit);
      else setError(result.message);
    }).finally(() => setLoading(false));
  }, [apiBaseUrl, connected]);

  useEffect(() => { load(); }, [load, refreshKey]);

  if (!connected) return <p className="m-0 text-[12px] text-fg-3" role="status">{t(`后端没有连接，反馈审计暂不可用。`)}</p>;

  return <section aria-label={t("反馈审计")} className="grid gap-2.5">
    <div className="flex items-center gap-2">
      <h4 className="m-0 flex-1 text-[12.5px] font-medium text-fg">{t(`反馈审计`)}</h4>
      {audit && <span className="text-[11.5px] text-fg-3">{t(`${audit.total_items} 条记录 · ${audit.total_events} 次变更`)}</span>}
      <Button size="sm" variant="ghost" disabled={loading} onClick={load} aria-label={t("刷新反馈审计")}>
        <RefreshCw aria-hidden className={loading ? 'animate-spin' : ''} />{t("刷新")}
      </Button>
    </div>
    {error && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{error}</p>}
    {!error && !audit && <p className="m-0 text-[12px] text-fg-3" role="status">{t(`正在读取反馈审计…`)}</p>}
    {audit && audit.total_items === 0 && <p className="m-0 text-[12px] text-fg-3">{t(`还没有反馈记录。消息操作区的点赞/点踩会出现在这里。`)}</p>}
    {audit && audit.total_items > 0 && <>
      <div className="flex flex-wrap items-center gap-1.5">
        <Tag tone="success">{t(`点赞 ${audit.positive}`)}</Tag>
        <Tag tone="danger">{t(`点踩 ${audit.negative}`)}</Tag>
        {audit.trajectory_linked > 0 && <Tag tone="info">{t(`带轨迹摘要 ${audit.trajectory_linked}`)}</Tag>}
        {FEEDBACK_REASONS.filter((reason) => (audit.by_reason[reason.id] ?? 0) > 0)
          .map((reason) => <Tag key={reason.id} tone="neutral">{reason.label} {audit.by_reason[reason.id]}</Tag>)}
      </div>
      <ul className="m-0 grid list-none gap-1.5 p-0" aria-label={t("最近的反馈变更")}>
        {audit.items.map((row) => <li key={row.id} className="grid gap-0.5 rounded-lg bg-sunken px-2.5 py-2 text-[11.5px] text-fg-2">
          <span className="flex flex-wrap items-center gap-1.5">
            <Tag tone={row.rating === 'positive' ? 'success' : 'danger'}>{row.event === 'delete' ? t("撤销") : row.rating === 'positive' ? t("点赞") : t("点踩")}</Tag>
            <span className="min-w-0 truncate font-mono text-[10.5px] text-fg-3">{row.message_id}</span>
            <span className="ml-auto shrink-0 text-[10.5px] text-fg-3">{new Date(row.at).toLocaleString()}</span>
          </span>
          {(row.reasons.length > 0 || row.note_present || row.trajectory_summary_id) && <span className="flex flex-wrap gap-1.5 text-fg-3">
            {row.reasons.map((id) => <span key={id}>{FEEDBACK_REASONS.find((reason) => reason.id === id)?.label ?? id}</span>)}
            {row.note_present && <span>{t(`有补充说明（${row.note_length} 字）`)}</span>}
            {row.trajectory_summary_id && <span className="font-mono">{row.trajectory_summary_id}</span>}
          </span>}
        </li>)}
      </ul>
    </>}
  </section>;
}

export default FeedbackAuditPanel;