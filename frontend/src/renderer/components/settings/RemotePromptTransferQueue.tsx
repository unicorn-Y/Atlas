import { useEffect, useState } from 'react';
import { api } from '../../services/api';
import { t } from '../../services/i18n';
import { usePanelAlive } from './panelLifecycle';

export type PromptTransferRow = {
  transferId: string;
  attachmentId: string;
  direction: 'pull' | 'push' | string;
  filename: string;
  mime: string;
  size: number;
  sha256: string;
  chunkSize: number;
  chunksTotal: number;
  chunksReceived: number;
  receivedSize: number;
  progress: number;
  status: 'pending' | 'transferring' | 'completed' | 'failed' | 'cancelled' | string;
  error: string | null;
  landingPath: string | null;
  canRetry?: boolean;
  canCancel?: boolean;
};

const STATUS_LABELS: Record<string, string> = {
  pending: '待传输', transferring: '传输中', completed: '已完成', failed: '失败', cancelled: '已取消',
};

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0 B';
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`;
  return `${(value / (1024 * 1024)).toFixed(1)} MiB`;
}

/** Owner-side queue for chunked prompt-attachment transfers on one lease. */
export default function RemotePromptTransferQueue({
  apiBaseUrl,
  attachmentId,
  onToast,
}: {
  apiBaseUrl: string;
  attachmentId?: string;
  onToast: (text: string) => void;
}) {
  const alive = usePanelAlive();
  const [rows, setRows] = useState<PromptTransferRow[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');

  const load = async () => {
    if (!attachmentId) {
      setRows([]);
      return;
    }
    try {
      const value = await api<{ transfers: PromptTransferRow[] }>(
        apiBaseUrl,
        `/api/remote/attachments/${encodeURIComponent(attachmentId)}/transfers`,
      );
      if (!alive.current) return;
      setRows(value.transfers ?? []);
      setError('');
    } catch (exc) {
      if (alive.current) setError(exc instanceof Error ? exc.message : String(exc));
    }
  };

  useEffect(() => {
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [attachmentId, apiBaseUrl]);

  const act = async (row: PromptTransferRow, action: 'retry' | 'cancel') => {
    if (!attachmentId) return;
    setBusy(`${row.transferId}:${action}`);
    setError('');
    try {
      await api(
        apiBaseUrl,
        `/api/remote/attachments/${encodeURIComponent(attachmentId)}/transfers/${encodeURIComponent(row.transferId)}/${action}`,
        { method: 'POST' },
      );
      if (!alive.current) return;
      await load();
      onToast(action === 'retry' ? t('传输已重置，等待重试') : t('传输已取消'));
    } catch (exc) {
      if (alive.current) setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      if (alive.current) setBusy('');
    }
  };

  return <div className="grid gap-1 rounded-lg border border-line p-3" aria-label={t('提示附件传输队列')}>
    <div className="flex items-center justify-between gap-2">
      <strong className="text-[12px] text-heading">{t('提示附件传输')}</strong>
      <button type="button" disabled={!attachmentId || busy !== ''} onClick={() => void load()} className="h-7 rounded-lg border border-line px-2 text-[11px]">{t('刷新传输队列')}</button>
    </div>
    {!attachmentId && <span className="text-[11px] text-fg-3">{t('选择共享附件通道后显示传输队列')}</span>}
    {attachmentId && !rows.length && <span className="text-[11px] text-fg-3">{t('暂无提示附件传输')}</span>}
    {attachmentId && rows.map((row) => {
      const percent = Math.round(Math.max(0, Math.min(1, row.progress || 0)) * 100);
      const retryable = row.canRetry ?? (row.status === 'failed' || row.status === 'cancelled');
      const cancellable = row.canCancel ?? (row.status === 'pending' || row.status === 'transferring');
      return <div key={row.transferId} data-transfer-id={row.transferId} className="grid gap-0.5 text-[11px]">
        <div className="flex items-center justify-between gap-2">
          <span className="min-w-0 truncate">
            {row.filename} · {row.direction === 'push' ? t('上传') : t('下载')} · {t(STATUS_LABELS[row.status] ?? row.status)}
          </span>
          <span className="flex shrink-0 items-center gap-1">
            {retryable && <button type="button" disabled={busy !== ''} aria-label={t(`重试传输 ${row.filename}`)} onClick={() => void act(row, 'retry')} className="h-7 rounded-lg border border-line px-2 text-[11px]">{t('重试')}</button>}
            {cancellable && <button type="button" disabled={busy !== ''} aria-label={t(`取消传输 ${row.filename}`)} onClick={() => void act(row, 'cancel')} className="h-7 rounded-lg border border-line px-2 text-[11px] text-danger">{t('取消')}</button>}
          </span>
        </div>
        <div role="progressbar" aria-label={t(`传输进度 ${row.filename}`)} aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent} className="h-1.5 overflow-hidden rounded bg-sunken">
          <div className="h-full bg-brand transition-[width]" style={{ width: `${percent}%` }} />
        </div>
        <span className="text-fg-3">
          {percent}% · {formatBytes(row.receivedSize)} / {formatBytes(row.size)} · {t(`${row.chunksReceived}/${row.chunksTotal} 分块`)}
          {row.error ? ` · ${row.error}` : ''}
          {row.landingPath ? ` · ${row.landingPath}` : ''}
        </span>
      </div>;
    })}
    {error && <p role="alert" className="m-0 text-[11px] text-danger">{t('传输队列错误：')}{error}</p>}
  </div>;
}
