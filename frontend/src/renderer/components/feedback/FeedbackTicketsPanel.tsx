import { localizeTable, t } from '../../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { AlertCircle, LoaderCircle, MessageSquareWarning, Paperclip, Trash2 } from 'lucide-react';
import { api, relativeTime } from '../../services/api';
import { cn } from '../../ui/cn';

/**
 * Local feedback tickets: issue-style reports stored in
 * `DATA_ROOT/data/feedback-tickets.db` by `atlas.api.feedback_tickets_router`.
 *
 * Attachments are deliberately path references, not uploads. The form asks for
 * a path that already exists inside Atlas's DATA_ROOT and the backend enforces
 * that; this panel never claims a file was uploaded.
 */

export type TicketStatus = 'open' | 'in_progress' | 'resolved' | 'closed';
export type TicketCategory = 'bug' | 'feature' | 'performance' | 'usage';

export interface FeedbackTicket {
  id: string;
  title: string;
  body: string;
  category: TicketCategory;
  status: TicketStatus;
  created_at: string;
  updated_at: string;
  attachment_paths: string[];
  diagnostics: Record<string, unknown> | null;
}

interface TicketListResponse {
  items: FeedbackTicket[];
  count: number;
  limit: number;
  offset: number;
}

export const STATUS_LABELS: Record<TicketStatus, string> = localizeTable({
  open: '待处理',
  in_progress: '处理中',
  resolved: '已解决',
  closed: '已关闭',
});

export const CATEGORY_LABELS: Record<TicketCategory, string> = localizeTable({
  bug: '缺陷',
  feature: '功能建议',
  performance: '性能',
  usage: '使用问题',
});

/** Mirrors `TRANSITIONS` in `core/atlas/feedback/tickets.py`. */
export const NEXT_STATUSES: Record<TicketStatus, TicketStatus[]> = {
  open: ['in_progress', 'resolved', 'closed'],
  in_progress: ['open', 'resolved', 'closed'],
  resolved: ['open', 'in_progress', 'closed'],
  closed: ['open'],
};

const STATUS_FILTERS: Array<TicketStatus | 'all'> = [
  'all', 'open', 'in_progress', 'resolved', 'closed',
];

const inputClass =
  'min-w-0 flex-1 rounded-lg border border-line bg-[var(--sunken)] px-3 py-2 text-[12.5px] text-fg placeholder:text-fg-3 outline-none focus:border-brand';

const smallButton =
  'shrink-0 rounded-lg border border-line px-3 py-2 text-[12px] text-fg-2 hover:bg-[var(--hover)] disabled:cursor-not-allowed disabled:opacity-40';

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function statusBadgeClass(status: TicketStatus): string {
  switch (status) {
    case 'open': return 'bg-amber-500/10 text-amber-600';
    case 'in_progress': return 'bg-brand-soft text-brand';
    case 'resolved': return 'bg-emerald-500/10 text-emerald-600';
    case 'closed': return 'bg-[var(--sunken)] text-fg-3';
  }
}

export default function FeedbackTicketsPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [tickets, setTickets] = useState<FeedbackTicket[]>([]);
  const [total, setTotal] = useState(0);
  const [filter, setFilter] = useState<TicketStatus | 'all'>('all');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [refreshKey, setRefreshKey] = useState(0);

  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [category, setCategory] = useState<TicketCategory>('bug');
  const [creating, setCreating] = useState(false);

  const [selected, setSelected] = useState<FeedbackTicket | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [statusBusy, setStatusBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [attachmentPath, setAttachmentPath] = useState('');
  const [attaching, setAttaching] = useState(false);
  const [bundleBusy, setBundleBusy] = useState(false);

  const refresh = () => setRefreshKey((value) => value + 1);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    const suffix = filter === 'all' ? '' : `?status=${encodeURIComponent(filter)}`;
    api<TicketListResponse>(apiBaseUrl, `/api/feedback/tickets${suffix}`)
      .then((result) => {
        if (cancelled) return;
        setTickets(result.items);
        setTotal(result.count);
        setError('');
      })
      .catch((exc: unknown) => {
        if (!cancelled) setError(t(`加载工单失败：${messageOf(exc)}`));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [apiBaseUrl, filter, refreshKey]);

  const createTicket = async (event: FormEvent) => {
    event.preventDefault();
    if (!title.trim()) {
      setError(t("工单标题不能为空。"));
      return;
    }
    setCreating(true);
    setError('');
    try {
      const created = await api<FeedbackTicket>(apiBaseUrl, '/api/feedback/tickets', {
        method: 'POST',
        json: { title: title.trim(), body, category },
      });
      setTitle('');
      setBody('');
      setCategory('bug');
      setSelected(created);
      setConfirmDelete(false);
      refresh();
    } catch (exc) {
      setError(t(`创建工单失败：${messageOf(exc)}`));
    } finally {
      setCreating(false);
    }
  };

  const openTicket = async (id: string) => {
    setDetailLoading(true);
    setError('');
    setConfirmDelete(false);
    setAttachmentPath('');
    try {
      const detail = await api<FeedbackTicket>(
        apiBaseUrl,
        `/api/feedback/tickets/${encodeURIComponent(id)}`,
      );
      setSelected(detail);
    } catch (exc) {
      setError(t(`读取工单失败：${messageOf(exc)}`));
    } finally {
      setDetailLoading(false);
    }
  };

  const changeStatus = async (target: TicketStatus) => {
    if (!selected || target === selected.status) return;
    setStatusBusy(true);
    setError('');
    try {
      const updated = await api<FeedbackTicket>(
        apiBaseUrl,
        `/api/feedback/tickets/${encodeURIComponent(selected.id)}`,
        { method: 'PUT', json: { status: target } },
      );
      setSelected(updated);
      refresh();
    } catch (exc) {
      setError(t(`变更状态失败：${messageOf(exc)}`));
    } finally {
      setStatusBusy(false);
    }
  };

  const deleteTicket = async () => {
    if (!selected) return;
    if (!confirmDelete) {
      setConfirmDelete(true);
      return;
    }
    setDeleting(true);
    setError('');
    try {
      await api<FeedbackTicket>(
        apiBaseUrl,
        `/api/feedback/tickets/${encodeURIComponent(selected.id)}`,
        { method: 'DELETE' },
      );
      setSelected(null);
      setConfirmDelete(false);
      refresh();
    } catch (exc) {
      setError(t(`删除工单失败：${messageOf(exc)}`));
    } finally {
      setDeleting(false);
    }
  };

  const attach = async (event: FormEvent) => {
    event.preventDefault();
    if (!selected || !attachmentPath.trim()) return;
    setAttaching(true);
    setError('');
    try {
      const updated = await api<FeedbackTicket>(
        apiBaseUrl,
        `/api/feedback/tickets/${encodeURIComponent(selected.id)}/attachments`,
        { method: 'POST', json: { path: attachmentPath.trim() } },
      );
      setSelected(updated);
      setAttachmentPath('');
      refresh();
    } catch (exc) {
      setError(t(`添加附件失败：${messageOf(exc)}`));
    } finally {
      setAttaching(false);
    }
  };

  const attachDiagnosticsBundle = async () => {
    if (!selected) return;
    setBundleBusy(true);
    setError('');
    try {
      const bundle = await api<{ path: string }>(apiBaseUrl, '/api/diagnostics/bundle', { method: 'POST' });
      const updated = await api<FeedbackTicket>(
        apiBaseUrl,
        `/api/feedback/tickets/${encodeURIComponent(selected.id)}/attachments`,
        { method: 'POST', json: { path: bundle.path } },
      );
      setSelected(updated);
      refresh();
    } catch (exc) {
      setError(t(`生成并附加诊断包失败：${messageOf(exc)}`));
    } finally {
      setBundleBusy(false);
    }
  };

  return (
    <section
      data-feedback-tickets
      aria-label={t("反馈工单")}
      className="flex h-full flex-col gap-4 overflow-hidden p-4 text-[13px] text-fg"
    >
      <header className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <MessageSquareWarning size={16} className="text-brand" aria-hidden="true" />
          <h2 className="text-[14px] font-medium">{t(`反馈工单`)}</h2>
          <span data-ticket-count className="rounded-full bg-brand-soft px-2 text-[11px] text-brand">
            {total}
          </span>
        </div>
        {loading && <LoaderCircle size={14} className="animate-spin text-fg-3" aria-label={t("加载中")} />}
      </header>

      {error && (
        <div role="alert" className="flex items-start gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">
          <AlertCircle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      <form
        onSubmit={createTicket}
        aria-label={t("新建反馈工单")}
        className="grid gap-2 rounded-xl border border-line bg-surface p-3"
      >
        <div className="flex gap-2">
          <input
            aria-label={t("工单标题")}
            value={title}
            maxLength={200}
            onChange={(event) => setTitle(event.target.value)}
            placeholder={t("一句话说明问题")}
            className={inputClass}
          />
          <select
            aria-label={t("工单分类")}
            value={category}
            onChange={(event) => setCategory(event.target.value as TicketCategory)}
            className="shrink-0 rounded-lg border border-line bg-[var(--sunken)] px-2 text-[12px] text-fg outline-none focus:border-brand"
          >
            {(Object.keys(CATEGORY_LABELS) as TicketCategory[]).map((value) => (
              <option key={value} value={value}>{CATEGORY_LABELS[value]}</option>
            ))}
          </select>
        </div>
        <textarea
          aria-label={t("工单正文")}
          value={body}
          maxLength={20000}
          rows={3}
          onChange={(event) => setBody(event.target.value)}
          placeholder={t("发生了什么、期望什么、什么时候出现……")}
          className={cn(inputClass, 'resize-y')}
        />
        <div className="flex justify-end">
          <button
            type="submit"
            disabled={creating || !title.trim()}
            className="rounded-lg bg-brand px-3 py-1.5 text-[12px] font-medium text-white disabled:cursor-not-allowed disabled:opacity-40"
          >
            {creating ? t("创建中…") : t("新建工单")}
          </button>
        </div>
      </form>

      <div role="tablist" aria-label={t("状态筛选")} className="flex flex-wrap gap-1">
        {STATUS_FILTERS.map((value) => (
          <button
            key={value}
            type="button"
            role="tab"
            aria-selected={filter === value}
            onClick={() => setFilter(value)}
            className={cn(
              'rounded-full px-2.5 py-1 text-[11.5px]',
              filter === value ? 'bg-brand-soft font-medium text-brand' : 'text-fg-3 hover:text-fg',
            )}
          >
            {value === 'all' ? t("全部") : STATUS_LABELS[value]}
          </button>
        ))}
      </div>

      <div className="grid min-h-0 flex-1 grid-cols-[minmax(220px,320px)_minmax(0,1fr)] gap-4">
        <div className="min-h-0 overflow-auto rounded-xl border border-line bg-surface">
          {tickets.length === 0 && !loading ? (
            <p className="p-4 text-[12px] text-fg-3">{t(`还没有反馈工单。`)}</p>
          ) : (
            <ul aria-label={t("工单列表")} className="divide-y divide-line">
              {tickets.map((ticket) => (
                <li key={ticket.id}>
                  <button
                    type="button"
                    data-ticket-id={ticket.id}
                    aria-current={selected?.id === ticket.id ? 'true' : undefined}
                    onClick={() => void openTicket(ticket.id)}
                    className={cn(
                      'block w-full px-3 py-2.5 text-left hover:bg-[var(--hover)]',
                      selected?.id === ticket.id && 'bg-[var(--sunken)]',
                    )}
                  >
                    <span className="flex items-center justify-between gap-2">
                      <span className="truncate font-medium">{ticket.title}</span>
                      <span className={cn('shrink-0 rounded-full px-1.5 text-[10.5px]', statusBadgeClass(ticket.status))}>
                        {STATUS_LABELS[ticket.status]}
                      </span>
                    </span>
                    <span className="mt-1 flex items-center gap-1.5 text-[11px] text-fg-3">
                      <span>{CATEGORY_LABELS[ticket.category] ?? ticket.category}</span>
                      <span aria-hidden="true">·</span>
                      <span>{relativeTime(ticket.updated_at)}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="min-h-0 overflow-auto rounded-xl border border-line bg-surface p-4">
          {!selected ? (
            <p className="text-[12px] text-fg-3">
              {detailLoading ? t("正在读取工单…") : t("从左侧选择一个工单查看详情。")}
            </p>
          ) : (
            <article data-ticket-detail={selected.id} className="flex flex-col gap-3">
              <header className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <h3 className="text-[15px] font-medium">{selected.title}</h3>
                  <p className="mt-1 break-all text-[11px] text-fg-3">
                    <code>{selected.id}</code>
                    {' · '}
                    {CATEGORY_LABELS[selected.category]}
                    {t(" · 创建于 ")}
                    {relativeTime(selected.created_at)}
                    {t(" · 更新于 ")}
                    {relativeTime(selected.updated_at)}
                  </p>
                </div>
                <span
                  data-ticket-status
                  className={cn('shrink-0 rounded-full px-2 py-0.5 text-[11px]', statusBadgeClass(selected.status))}
                >
                  {STATUS_LABELS[selected.status]}
                </span>
              </header>

              <p data-ticket-body className="whitespace-pre-wrap text-[13px] leading-6 text-fg-2">
                {selected.body || t("（无正文）")}
              </p>

              {selected.diagnostics && (
                <p className="text-[11px] text-fg-3">{t(`
 含 ${Object.keys(selected.diagnostics).length} 项诊断信息，仅保存在本机。
 `)}</p>
              )}

              <section aria-label={t("附件")} className="rounded-lg border border-line p-3">
                <div className="flex items-center gap-1.5 text-[12px] font-medium">
                  <Paperclip size={13} aria-hidden="true" />
                  {t("附件（路径引用）")}
                </div>
                <p className="mt-1 text-[11px] leading-5 text-fg-3">
                  {t("只记录本机 Atlas 数据目录（DATA_ROOT）内已存在的文件路径，不会上传或复制文件内容；\n                  单个文件不超过 25 MB，每张工单最多 20 个。")}
                </p>
                {selected.attachment_paths.length > 0 ? (
                  <ul aria-label={t("附件路径列表")} className="mt-2 space-y-1">
                    {selected.attachment_paths.map((path) => (
                      <li key={path} className="break-all font-mono text-[11px] text-fg-2">
                        {path}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-2 text-[11px] text-fg-3">{t(`尚未添加附件。`)}</p>
                )}
                <form onSubmit={attach} aria-label={t("添加附件")} className="mt-2 flex gap-2">
                  <input
                    aria-label={t("附件路径")}
                    value={attachmentPath}
                    onChange={(event) => setAttachmentPath(event.target.value)}
                    placeholder={t("例如 data/logs/run.log 或 DATA_ROOT 内的绝对路径")}
                    className={inputClass}
                  />
                  <button
                    type="submit"
                    disabled={attaching || !attachmentPath.trim()}
                    className={smallButton}
                  >
                    {attaching ? t("添加中…") : t("添加")}
                  </button>
                </form>
                <button type="button" disabled={bundleBusy} onClick={() => void attachDiagnosticsBundle()} className={cn(smallButton, 'mt-2')}>
                  {bundleBusy ? t("正在生成诊断包…") : t("生成并附加诊断包")}
                </button>
              </section>

              <footer className="flex flex-wrap items-center gap-2">
                <select
                  aria-label={t("变更状态")}
                  value=""
                  disabled={statusBusy}
                  onChange={(event) => {
                    const target = event.target.value as TicketStatus;
                    if (target) void changeStatus(target);
                  }}
                  className="rounded-lg border border-line bg-[var(--sunken)] px-2 py-1.5 text-[12px] text-fg outline-none focus:border-brand disabled:opacity-40"
                >
                  <option value="">{t(`变更状态…`)}</option>
                  {NEXT_STATUSES[selected.status].map((target) => (
                    <option key={target} value={target}>{STATUS_LABELS[target]}</option>
                  ))}
                </select>
                <button
                  type="button"
                  data-delete-ticket
                  onClick={() => void deleteTicket()}
                  disabled={deleting}
                  className={cn(
                    'ml-auto flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-[12px] disabled:opacity-40',
                    confirmDelete
                      ? 'bg-danger-soft font-medium text-danger'
                      : 'text-fg-3 hover:bg-[var(--hover)] hover:text-danger',
                  )}
                >
                  <Trash2 size={13} aria-hidden="true" />
                  {deleting ? t("删除中…") : confirmDelete ? t("确认删除") : t("删除工单")}
                </button>
              </footer>
            </article>
          )}
        </div>
      </div>
    </section>
  );
}