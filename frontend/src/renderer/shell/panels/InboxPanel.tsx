import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import { ArrowDown, ArrowUp, LoaderCircle, Pencil, RefreshCw, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { Empty } from './Empty';

/** The two durable inbox lanes the kernel drains from. */
export type InboxLane = 'next-step' | 'next-turn';

/** One queued input as returned by the inbox router. */
export interface InboxItem {
  event_id: string;
  lane: string;
  content: string;
  seq?: number;
  started?: boolean;
  started_run_id?: string | null;
  request_id?: string | null;
}

type InboxListResponse = { items?: InboxItem[] };

function messageOf(reason: unknown): string {
  return reason instanceof Error ? reason.message : String(reason);
}

/**
 * Durable input queue for one conversation: view, edit, delete and reorder the
 * `next-step` / `next-turn` items the kernel will inject next. Every successful
 * mutation refetches the lane; a failed one keeps the current list intact.
 */
export default function InboxPanel({ apiBaseUrl, conversationId }: { apiBaseUrl: string; conversationId: string }) {
  const [lane, setLane] = useState<InboxLane>('next-step');
  const [items, setItems] = useState<InboxItem[] | null>(null);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [busyId, setBusyId] = useState('');
  const [editing, setEditing] = useState<{ id: string; content: string } | null>(null);
  const [confirmingId, setConfirmingId] = useState('');
  const [reload, setReload] = useState(0);

  const conversationPath = `/api/conversations/${encodeURIComponent(conversationId)}/inbox`;
  const itemPath = (eventId: string) => `${conversationPath}/${encodeURIComponent(eventId)}`;

  useEffect(() => {
    let stale = false;
    setItems(null);
    setLoadError('');
    setActionError('');
    setEditing(null);
    setConfirmingId('');
    void api<InboxListResponse>(apiBaseUrl, `${conversationPath}?lane=${lane}`)
      .then((payload) => { if (!stale) setItems(Array.isArray(payload.items) ? payload.items : []); })
      .catch((reason) => { if (!stale) { setItems(null); setLoadError(messageOf(reason)); } });
    return () => { stale = true; };
  }, [apiBaseUrl, conversationPath, lane, reload]);

  const runAction = async (id: string, failure: (detail: string) => string, task: () => Promise<unknown>) => {
    if (busyId) return;
    setBusyId(id);
    setActionError('');
    try {
      await task();
      setEditing(null);
      setConfirmingId('');
      setReload((value) => value + 1);
    } catch (reason) {
      setActionError(failure(messageOf(reason)));
    } finally {
      setBusyId('');
    }
  };

  const saveEdit = (item: InboxItem) => {
    if (!editing || editing.id !== item.event_id || !editing.content.trim()) return;
    const content = editing.content;
    void runAction(item.event_id, (detail) => t(`保存失败：${detail}`), () => api(apiBaseUrl, itemPath(item.event_id), {
      method: 'PUT', json: { content, lane },
    }));
  };

  const removeItem = (item: InboxItem) => void runAction(item.event_id, (detail) => t(`删除失败：${detail}`), () => api(apiBaseUrl, `${itemPath(item.event_id)}?lane=${lane}`, {
    method: 'DELETE',
  }));

  const moveItem = (item: InboxItem, index: number, direction: -1 | 1) => {
    const anchor = items?.[index + direction];
    if (!anchor) return;
    // The kernel reorder route accepts exactly one anchor: move up = before
    // the previous sibling, move down = after the next sibling.
    const body = direction < 0 ? { before: anchor.event_id, lane } : { after: anchor.event_id, lane };
    void runAction(item.event_id, (detail) => t(`移动失败：${detail}`), () => api(apiBaseUrl, `${itemPath(item.event_id)}/reorder`, {
      method: 'POST', json: body,
    }));
  };

  const laneLabel = (value: string) => value === 'next-turn' ? t('下一轮') : t('下一步');
  const loading = items === null && !loadError;

  return <section className="inspector-panel grid gap-3" data-inspector-inbox data-lane={lane} aria-label={t('输入队列')}>
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="inspector-panel-title m-0">{t('输入队列')}</h3>
      <div role="tablist" aria-label={t('队列通道')} className="flex gap-0.5 rounded-lg bg-sunken p-0.5">
        {(['next-step', 'next-turn'] as const).map((id) => <button key={id} type="button" role="tab" data-inbox-lane={id}
          aria-selected={lane === id} onClick={() => setLane(id)}
          className={cn('pressable rounded-md px-2 py-1 text-[12px]', lane === id ? 'bg-selected font-semibold text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
          {laneLabel(id)}
        </button>)}
      </div>
      <Button variant="ghost" size="icon-sm" aria-label={t('刷新队列')} title={t('刷新队列')} className="ml-auto"
        data-inbox-action="refresh" onClick={() => setReload((value) => value + 1)}>
        <RefreshCw size={14} aria-hidden="true" />
      </Button>
    </div>
    <p className="inspector-meta m-0">{lane === 'next-step'
      ? t('这些输入会在当前步骤结束后按顺序交给 Atlas。')
      : t('这些输入会在当前轮结束后按顺序交给 Atlas。')}</p>

    {actionError && <div role="alert" data-inbox-error className="rounded-lg border border-danger/30 bg-danger-soft px-3 py-2 text-[12px] text-danger">{actionError}</div>}
    {loading && <div role="status" className="flex items-center gap-2 text-[12.5px] text-fg-3"><LoaderCircle size={14} className="spin" aria-hidden="true" />{t('正在读取队列…')}</div>}
    {!loading && loadError && <div role="alert" className="grid gap-2 rounded-lg border border-danger/30 bg-danger-soft px-3 py-2 text-[12px] text-danger">
      <span>{t(`队列读取失败：${loadError}`)}</span>
      <Button variant="secondary" size="sm" className="justify-self-start" data-inbox-action="retry" onClick={() => setReload((value) => value + 1)}>{t('重试')}</Button>
    </div>}
    {!loading && !loadError && items && (items.length === 0
      ? <Empty title={t('队列是空的')} body={t('在输入框里选择下一步或下一轮发送，消息就会排在这里，轮到时会按顺序交给 Atlas。')} />
      : <ol className="m-0 grid list-none gap-2 p-0">
        {items.map((item, index) => {
          const draft = editing?.id === item.event_id ? editing : null;
          const isConfirming = confirmingId === item.event_id;
          const busy = Boolean(busyId);
          const locked = item.started === true;
          return <li key={item.event_id} data-inbox-item={item.event_id} className="grid gap-2 rounded-xl bg-sunken px-3 py-2">
            <div className="flex flex-wrap items-center gap-1.5 text-[11.5px] text-fg-3">
              <span className="rounded bg-panel px-1.5 py-0.5 text-fg-2">{laneLabel(item.lane)}</span>
              <span className="tabular-nums">{t(`第 ${index + 1} 条`)}</span>
              {typeof item.seq === 'number' && item.seq > 0 && <span className="tabular-nums">{t(`创建序号 ${item.seq}`)}</span>}
              {locked && <span className="text-warning">{t('已开始，不可修改')}</span>}
            </div>
            {draft ? <div className="grid gap-1.5">
              <textarea rows={3} data-inbox-editor aria-label={t('编辑队列输入内容')} value={draft.content}
                onChange={(event) => setEditing({ id: item.event_id, content: event.target.value })}
                className="w-full resize-y rounded-lg border border-line bg-panel px-2 py-1.5 text-[13px] leading-[1.6] text-fg outline-none focus:border-brand" />
              <div className="flex items-center justify-end gap-1">
                <Button variant="primary" size="sm" data-inbox-action="save" disabled={!draft.content.trim() || busyId === item.event_id}
                  onClick={() => saveEdit(item)}>{t('保存')}</Button>
                <Button variant="ghost" size="sm" data-inbox-action="cancel-edit" onClick={() => setEditing(null)}>{t('取消')}</Button>
              </div>
            </div> : <p className="m-0 whitespace-pre-wrap text-[13px] leading-[1.6] text-fg [overflow-wrap:anywhere]">{item.content}</p>}
            {!draft && (isConfirming ? <div className="flex flex-wrap items-center justify-end gap-1.5">
              <span className="text-[12px] text-fg-2">{t('删除这条输入？')}</span>
              <Button variant="danger" size="sm" data-inbox-action="confirm-delete" disabled={busy}
                onClick={() => removeItem(item)}>{t('确认删除')}</Button>
              <Button variant="ghost" size="sm" data-inbox-action="cancel-delete" onClick={() => setConfirmingId('')}>{t('取消')}</Button>
            </div> : <div className="flex items-center justify-end gap-0.5">
              <Button variant="ghost" size="icon-sm" aria-label={t('上移')} title={t('上移')} data-inbox-action="up"
                disabled={locked || busy || index === 0} onClick={() => moveItem(item, index, -1)}><ArrowUp size={14} aria-hidden="true" /></Button>
              <Button variant="ghost" size="icon-sm" aria-label={t('下移')} title={t('下移')} data-inbox-action="down"
                disabled={locked || busy || index === items.length - 1} onClick={() => moveItem(item, index, 1)}><ArrowDown size={14} aria-hidden="true" /></Button>
              <Button variant="ghost" size="icon-sm" aria-label={t('编辑')} title={t('编辑')} data-inbox-action="edit"
                disabled={locked || busy} onClick={() => { setActionError(''); setConfirmingId(''); setEditing({ id: item.event_id, content: item.content }); }}>
                <Pencil size={14} aria-hidden="true" />
              </Button>
              <Button variant="ghost" size="icon-sm" aria-label={t('删除')} title={t('删除')} data-inbox-action="delete"
                disabled={locked || busy} onClick={() => { setActionError(''); setEditing(null); setConfirmingId(item.event_id); }}>
                <Trash2 size={14} aria-hidden="true" />
              </Button>
            </div>)}
          </li>;
        })}
      </ol>)}
  </section>;
}