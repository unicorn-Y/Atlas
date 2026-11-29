import { t } from '../../services/i18n';
import { useEffect, useMemo, useState } from 'react';
import { Copy, Lock, RefreshCw, Share2, Trash2 } from 'lucide-react';
import { cn } from '../../ui/cn';
import {
  filterShares, paginateShares, remainingShareTime, restoreSharePayload, shareStatus, sortShares,
  type RestoreSharePayload, type ShareStatus, type ShareSummary,
} from './shareManagement';

export interface ShareManagementPanelProps {
  readonly shares: readonly ShareSummary[];
  readonly onRevoke?: (id: string) => void;
  readonly onRestore?: (payload: RestoreSharePayload) => void;
  readonly onCopy?: (url: string) => void;
  /** Fixed clock for deterministic status/remaining-time tests. */
  readonly now?: number;
  readonly pageSize?: number;
  readonly busyId?: string;
  readonly error?: string;
}

const STATUS_LABELS: Record<ShareStatus, string> = {
  active: '有效',
  expired: '已过期',
  revoked: '已撤销',
};

const STATUS_CLASS: Record<ShareStatus, string> = {
  active: 'bg-ok-soft text-ok',
  expired: 'bg-warn-soft text-warn',
  revoked: 'bg-sunken text-fg-3',
};

const FILTERS: Array<ShareStatus | 'all'> = ['all', 'active', 'expired', 'revoked'];

/**
 * Share management list: status filter, text search, remaining lifetime,
 * cursor pagination, copy, revoke and re-share.
 */
export default function ShareManagementPanel({
  shares, onRevoke, onRestore, onCopy, now, pageSize = 10, busyId = '', error = '',
}: ShareManagementPanelProps) {
  const [status, setStatus] = useState<ShareStatus | 'all'>('all');
  const [query, setQuery] = useState('');
  const [cursor, setCursor] = useState(0);
  const clock = now ?? Date.now();
  const visible = useMemo(
    () => sortShares(filterShares(shares, { status, query }, clock), clock),
    [clock, query, shares, status],
  );
  const page = useMemo(() => paginateShares(visible, cursor, pageSize), [cursor, pageSize, visible]);
  useEffect(() => { setCursor(0); }, [query, status, shares]);

  return <section data-share-management aria-label={t("分享管理")} className="grid gap-3 rounded-2xl bg-panel p-4 text-[13px] text-fg">
    <header className="flex flex-wrap items-center gap-2">
      <h2 className="m-0 flex items-center gap-2 text-[15px] font-semibold text-heading"><Share2 size={16} />{t("分享管理")}</h2>
      <span className="rounded-full bg-sunken px-2 py-0.5 text-[11px] text-fg-3">{t(`共 ${page.total} 条`)}</span>
      <span className="flex-1" />
      <input aria-label={t("搜索分享")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("按标题或 ID 搜索")} className="h-8 w-48 rounded-lg border border-line bg-sunken px-2 text-[12px] text-fg" />
    </header>

    <div role="tablist" aria-label={t("分享状态")} className="flex w-fit flex-wrap gap-0.5 rounded-lg bg-sunken p-[3px]">
      {FILTERS.map((value) => <button key={value} type="button" role="tab" aria-selected={status === value} onClick={() => setStatus(value)}
        className={cn('rounded-md px-2.5 py-1 text-[11.5px]', status === value ? 'bg-raised text-fg shadow-sm' : 'text-fg-2 hover:text-fg')}>
        {value === 'all' ? t("全部") : t(STATUS_LABELS[value])}
      </button>)}
    </div>

    {error ? <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">{error}</p> : null}
    {visible.length === 0 ? <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t("没有符合条件的分享。")}</p> : (
      <ul aria-label={t("分享列表")} className="m-0 grid list-none gap-1.5 p-0">
        {page.items.map((share) => {
          const state = shareStatus(share, clock);
          const busy = busyId === share.id;
          return <li key={share.id} data-share-id={share.id} className="grid gap-1 rounded-xl bg-sunken px-3 py-2.5">
            <div className="flex flex-wrap items-center gap-2">
              <b className="min-w-0 flex-1 truncate text-[12.5px] text-fg" title={share.title}>{share.title}</b>
              <span className={cn('rounded-full px-2 py-0.5 text-[10.5px]', STATUS_CLASS[state])}>{t(STATUS_LABELS[state])}</span>
              {share.password_protected ? <span className="inline-flex items-center gap-1 rounded-full bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3"><Lock size={10} />{t("口令")}</span> : null}
              <span className="text-[11px] tabular-nums text-fg-3">{t(remainingShareTime(share, clock))}</span>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-fg-3">
              <code className="max-w-[280px] truncate">{share.id}</code>
              {share.created_at ? <span>{t(`创建于 ${new Date(share.created_at).toLocaleString()}`)}</span> : null}
              {share.expires_at ? <span>{t(`到期 ${new Date(share.expires_at).toLocaleString()}`)}</span> : null}
              <span className="flex-1" />
              {state === 'active' && share.url ? <button type="button" disabled={busy} onClick={() => onCopy?.(share.url!)} className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-hover hover:text-fg disabled:opacity-40"><Copy size={11} />{t("复制链接")}</button> : null}
              {state !== 'active' && onRestore ? <button type="button" disabled={busy} onClick={() => {
                const payload = restoreSharePayload(share);
                if (payload) onRestore(payload);
              }} className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-hover hover:text-fg disabled:opacity-40"><RefreshCw size={11} />{t("重新分享")}</button> : null}
              {state !== 'revoked' ? <button type="button" disabled={busy} onClick={() => onRevoke?.(share.id)} className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-fg-3 hover:bg-danger-soft hover:text-danger disabled:opacity-40"><Trash2 size={11} />{busy ? t("处理中…") : t("撤销")}</button> : null}
            </div>
          </li>;
        })}
      </ul>
    )}

    <footer className="flex items-center justify-between text-[11px] text-fg-3">
      <span>{t(`第 ${page.total === 0 ? 0 : page.cursor + 1}–${Math.min(page.cursor + page.items.length, page.total)} 条，共 ${page.total} 条`)}</span>
      <span className="flex gap-1">
        <button type="button" disabled={page.cursor <= 0} onClick={() => setCursor(Math.max(0, page.cursor - pageSize))} className="rounded-md border border-line px-2 py-0.5 hover:bg-hover disabled:opacity-40">{t("上一页")}</button>
        <button type="button" disabled={page.nextCursor === null} onClick={() => setCursor(page.nextCursor ?? page.cursor)} className="rounded-md border border-line px-2 py-0.5 hover:bg-hover disabled:opacity-40">{t("下一页")}</button>
      </span>
    </footer>
  </section>;
}
