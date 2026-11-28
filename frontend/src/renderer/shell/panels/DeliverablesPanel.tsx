import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Eye, ExternalLink, File, FileArchive, FileCode2, FileImage, FileSpreadsheet, FileText, FolderOpen, LoaderCircle, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '../../ui/Button';
import { relativeTime } from '../../services/api';
import {
  deleteDeliverable, formatDeliverableSize, isDeliverablePresent, listDeliverables, openDeliverable, sortDeliverables,
  type DeliverableOpenMode, type DeliverableRecord,
} from '../../services/deliverablesApi';
import { Empty } from './Empty';

const KIND_LABEL: Record<string, string> = localizeTable({
  document: '文档', code: '代码', image: '图片', data: '数据', archive: '压缩包', other: '文件',
});

const KIND_ICON: Record<string, typeof File> = {
  document: FileText, code: FileCode2, image: FileImage, data: FileSpreadsheet, archive: FileArchive, other: File,
};

const normalizePath = (value: string) => value.replace(/\\/g, '/').replace(/\/+$/, '');
const isWindowsPath = (value: string) => /^([a-zA-Z]:\/|\/\/|\/)/.test(value);

/** True when `path` resolves inside `workspace` (case-insensitive on Windows). */
export function deliverableInsideWorkspace(path: string, workspace?: string | null): boolean {
  const root = normalizePath(String(workspace ?? ''));
  const target = normalizePath(String(path ?? ''));
  if (!root || !target) return false;
  const fold = (value: string) => isWindowsPath(value) ? value.toLowerCase() : value;
  const loweredRoot = fold(root);
  const loweredTarget = fold(target);
  return loweredTarget === loweredRoot || loweredTarget.startsWith(`${loweredRoot}/`);
}

export function deliverableDisplayPath(path: string, workspace?: string | null): string {
  const root = normalizePath(String(workspace ?? ''));
  const target = normalizePath(String(path ?? ''));
  if (root && deliverableInsideWorkspace(target, root)) {
    const relative = target.slice(root.length + 1);
    if (relative) return relative;
  }
  return target;
}

/**
 * The deliverables list for one conversation. Every action is the backend's
 * own route: the renderer never launches a path itself, so the same
 * workspace/exists/safe-extension checks apply on both sides.
 */
export default function DeliverablesPanel({ conversationId, apiBaseUrl, connected, workspace, onToast, refreshKey = '', presentedSequence = 0 }: {
  conversationId: string;
  apiBaseUrl: string;
  connected: boolean;
  workspace?: string | null;
  onToast: (text: string) => void;
  /** Extra cache key (run id/status) so a finished run re-lists its files. */
  refreshKey?: string;
  /** Newest `deliverable.presented` event sequence, if one arrived in this run. */
  presentedSequence?: number;
}) {
  const [items, setItems] = useState<DeliverableRecord[] | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const [confirmDelete, setConfirmDelete] = useState('');
  const [reload, setReload] = useState(0);
  const openController = useRef<AbortController | null>(null);
  const openCancelledByUser = useRef(false);

  useEffect(() => () => {
    openCancelledByUser.current = false;
    openController.current?.abort();
  }, [apiBaseUrl, conversationId]);

  const load = useCallback(async () => {
    if (!connected || !conversationId) { setItems([]); setError(''); return; }
    setError('');
    try {
      const result = await listDeliverables(apiBaseUrl, conversationId);
      setItems(sortDeliverables(result.deliverables));
    } catch (cause) {
      setItems([]);
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }, [apiBaseUrl, connected, conversationId]);

  useEffect(() => {
    let stale = false;
    const controller = new AbortController();
    if (!connected || !conversationId) { setItems([]); setError(''); return; }
    setItems(null);
    setError('');
    void listDeliverables(apiBaseUrl, conversationId, controller.signal)
      .then((result) => { if (!stale) setItems(sortDeliverables(result.deliverables)); })
      .catch((cause) => { if (!stale && !controller.signal.aborted) { setItems([]); setError(cause instanceof Error ? cause.message : String(cause)); } });
    return () => { stale = true; controller.abort(); };
  }, [apiBaseUrl, connected, conversationId, refreshKey, presentedSequence, reload]);

  const present = (item: DeliverableRecord) => isDeliverablePresent(item);

  const open = async (item: DeliverableRecord, mode: DeliverableOpenMode) => {
    if (busy) return;
    const controller = new AbortController();
    openController.current = controller;
    openCancelledByUser.current = false;
    setBusy(`${mode}:${item.deliverable_id}`);
    setError('');
    try {
      const result = await openDeliverable(apiBaseUrl, {
        path: item.path, mode, conversation_id: conversationId, deliverable_id: item.deliverable_id,
      }, controller.signal);
      if (!result.opened) onToast(t(`没能打开 ${item.title}：后端报告未执行打开动作。`));
      else if (result.downgraded) onToast(t(`出于安全考虑，改为在文件管理器中定位 ${item.title}。`));
      else onToast(mode === 'reveal' ? t(`已在文件夹中定位 ${item.title}。`) : t(`已用本机程序打开 ${item.title}。`));
    } catch (cause) {
      if (controller.signal.aborted && openCancelledByUser.current) {
        onToast(t("已停止等待交付物操作；如果系统已开始打开或定位，取消请求无法撤回该动作。"));
      } else if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (openController.current === controller) {
        openController.current = null;
        setBusy('');
      }
    }
  };

  const remove = async (item: DeliverableRecord) => {
    if (busy) return;
    if (confirmDelete !== item.deliverable_id) { setConfirmDelete(item.deliverable_id); return; }
    setConfirmDelete('');
    setBusy(`delete:${item.deliverable_id}`);
    setError('');
    try {
      await deleteDeliverable(apiBaseUrl, conversationId, item.deliverable_id);
      setItems((current) => current?.filter((row) => row.deliverable_id !== item.deliverable_id) ?? current);
      onToast(t(`已从交付物列表移除 ${item.title}（磁盘文件未删除）。`));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(''); }
  };

  const preview = (item: DeliverableRecord) => {
    if (!deliverableInsideWorkspace(item.path, workspace)) {
      onToast(t("该交付物不在当前工作区内，无法在预览面板中打开；可以用「打开」交给本机程序。"));
      return;
    }
    window.dispatchEvent(new CustomEvent('atlas:open-file-preview', { detail: { path: item.path } }));
    onToast(t(`已在任务面板预览 ${item.title}。`));
  };

  const heading = useMemo(() => items === null ? '交付物' : `交付物 ${items.length}`, [items]);
  return <section aria-label={t("交付物")} data-deliverables-panel className="grid gap-3">
    <div className="flex flex-wrap items-center gap-2">
      <FileText size={15} aria-hidden="true" className="shrink-0 text-brand" />
      <strong className="text-[12.5px] font-semibold text-heading">{heading}</strong>
      <span className="min-w-0 flex-1 text-[11.5px] text-fg-3">{t(`工具在会话里生成并展示过的文件；列表保存在后端，刷新后仍在。`)}</span>
      <Button variant="ghost" size="sm" disabled={busy.startsWith('delete:') || !connected} onClick={() => setReload((value) => value + 1)}>
        <RefreshCw aria-hidden />{t("刷新")}
      </Button>
    </div>

    {!connected && <Empty title={t("后端未连接")} body={t("连接 Atlas 后端后才能读取这次会话的交付物。")} />}
    {connected && error && <div role="alert" className="rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">
      <span className="mr-2">{t(`读取或操作交付物失败：${error}`)}</span>
      <button type="button" onClick={() => void load()} className="underline underline-offset-2">{t(`重新读取列表`)}</button>
    </div>}
    {connected && items === null && !error && <p role="status" className="m-0 py-6 text-center text-[13px] text-fg-3">{t(`正在读取交付物…`)}</p>}
    {connected && items !== null && !error && !items.length && <Empty icon={<File size={20} />} title={t("这次会话还没有交付物")}
      body={t("Atlas 生成报告、图表或文档时会登记到这里；也可以从工具结果里的文件直接打开预览。")} />}
    {connected && items !== null && items.length > 0 && <ul aria-label={t("交付物列表")} className="m-0 grid list-none gap-2 p-0">
      {items.map((item) => {
        const Icon = KIND_ICON[String(item.kind)] ?? File;
        const exists = present(item);
        const inside = deliverableInsideWorkspace(item.path, workspace);
        const busyOpen = busy === `default:${item.deliverable_id}` || busy === `reveal:${item.deliverable_id}`;
        const busyDelete = busy === `delete:${item.deliverable_id}`;
        return <li key={item.deliverable_id} className="card-surface grid gap-2 rounded-xl p-3" data-deliverable-id={item.deliverable_id}>
          <div className="flex min-w-0 items-start gap-2.5">
            <Icon size={17} aria-hidden="true" className="mt-0.5 shrink-0 text-fg-3" />
            <div className="grid min-w-0 flex-1 gap-0.5">
              <b className="truncate text-[13px] font-medium text-fg" title={item.title}>{item.title || String(item.path).split(/[\\/]/).pop()}</b>
              <code className="truncate font-mono text-[11px] text-fg-3" title={item.path}>{deliverableDisplayPath(item.path, workspace)}</code>
              <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-fg-3">
                <span className="rounded-full bg-sunken px-1.5 py-0.5">{KIND_LABEL[String(item.kind)] ?? t("文件")}</span>
                {formatDeliverableSize(item.size) && <span className="tabular-nums">{formatDeliverableSize(item.size)}</span>}
                <span className="tabular-nums">{relativeTime(item.updated_at || item.created_at)}</span>
                {Boolean(item.presented) && <span className="text-brand">{t(`已展示`)}</span>}
                {!exists && <span className="text-danger">{t(`文件已移动或删除`)}</span>}
              </span>
              {item.summary && <p className="m-0 mt-0.5 line-clamp-2 text-[11.5px] leading-[1.55] text-fg-2">{item.summary}</p>}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {inside && exists && <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => preview(item)}>
              <Eye aria-hidden />{t("预览")}
            </Button>}
            {exists && <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => void open(item, 'default')}>
              {busyOpen && busy === `default:${item.deliverable_id}` ? <LoaderCircle className="spin" aria-hidden /> : <ExternalLink aria-hidden />}{t("打开")}
            </Button>}
            {exists && <Button variant="ghost" size="sm" disabled={Boolean(busy)} onClick={() => void open(item, 'reveal')}>
              {busy === `reveal:${item.deliverable_id}` ? <LoaderCircle className="spin" aria-hidden /> : <FolderOpen aria-hidden />}
              {busy === `reveal:${item.deliverable_id}` ? t("正在定位…") : t("在文件夹中显示")}
            </Button>}
            <Button variant={confirmDelete === item.deliverable_id ? 'danger' : 'ghost'} size="sm" disabled={Boolean(busy)} onClick={() => void remove(item)}
              onBlur={() => setConfirmDelete((current) => current === item.deliverable_id ? '' : current)}>
              {busyDelete ? <LoaderCircle className="spin" aria-hidden /> : <Trash2 aria-hidden />}
              {confirmDelete === item.deliverable_id ? t("再点一次从列表移除") : t("从列表移除")}
            </Button>
            {(busy === `default:${item.deliverable_id}` || busy === `reveal:${item.deliverable_id}`) &&
              <Button variant="secondary" size="sm" onClick={() => {
                openCancelledByUser.current = true;
                openController.current?.abort();
              }}>
                {t("取消等待")}
              </Button>}
          </div>
        </li>;
      })}
    </ul>}
  </section>;
}
