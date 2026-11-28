import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import { api } from '../../services/api';
import { Empty } from './Empty';
import { describeTrajectoryEvent } from './trajectory';

interface RolloutArchive { run_id: string; exists: boolean; path: string | null; events: Array<Record<string, unknown>>; event_count?: number; size_bytes?: number; error?: string }

/** Read only view of Atlas's redacted per-run JSONL diagnostic archive. */
export default function RolloutPanel({ runId: liveRunId, apiBaseUrl, conversationId }: { runId?: string; apiBaseUrl: string; conversationId?: string }) {
  // After a reload the store no longer holds finished runs, but their archives are still on disk:
  // fall back to the conversation's most recent run id from the backend activity index.
  const [latestRunId, setLatestRunId] = useState('');
  useEffect(() => {
    if (liveRunId || !conversationId) { setLatestRunId(''); return; }
    let stale = false;
    api<{ items?: Array<{ conversation_id: string; run_id: string }> }>(apiBaseUrl, '/api/conversation-activity')
      .then((result) => { if (!stale) setLatestRunId(result.items?.find((item) => item.conversation_id === conversationId)?.run_id ?? ''); })
      .catch(() => { if (!stale) setLatestRunId(''); });
    return () => { stale = true; };
  }, [liveRunId, conversationId, apiBaseUrl]);
  const runId = liveRunId || latestRunId;
  const [archive, setArchive] = useState<RolloutArchive | null>(null);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [notice, setNotice] = useState('');
  const [rawView, setRawView] = useState(false);
  useEffect(() => {
    if (!runId) { setArchive(null); return; }
    let stale = false;
    setArchive(null); setError('');
    api<RolloutArchive>(apiBaseUrl, `/api/runs/${encodeURIComponent(runId)}/rollout`)
      .then((result) => { if (!stale) setArchive(result); })
      .catch((exc) => { if (!stale) setError(exc instanceof Error ? exc.message : String(exc)); });
    return () => { stale = true; };
  }, [runId, apiBaseUrl, refresh]);
  if (!runId) return <Empty title={t("这个会话还没有运行记录")} body={t("开始一项任务后，这里会显示它的完整事件归档。")} />;
  if (error) return <section role="alert" className="rounded-xl bg-danger-soft p-3 text-[12.5px] text-danger">{t("读取运行归档失败：")}{error}<button type="button" onClick={() => setRefresh((value) => value + 1)} className="ml-2 underline">{t(`重试`)}</button></section>;
  if (!archive) return <p role="status" className="py-6 text-center text-[13px] text-fg-3">{t(`正在读取运行事件归档…`)}</p>;
  if (!archive.exists) return <Empty title={t("归档文件不存在")} body={archive.error ?? '运行事件没有保存归档文件。'} />;
  return <section aria-label={t("运行事件归档")} className="grid gap-3">
    <div className="rounded-xl card-surface p-3">
      <p className="m-0 mb-1 text-[12.5px] font-medium text-fg">{rawView ? t("本次运行完整事件流") : t("本次运行轨迹")}</p>
      <p className="m-0 break-all font-mono text-[11px] text-fg-3">{archive.path}</p>
      <p className="m-0 mt-1 text-[11.5px] text-fg-3">{t(`${archive.event_count ?? archive.events.length} 条事件 · ${archive.size_bytes ?? 0} 字节 · 只读脱敏归档`)}</p>
      <div className="mt-2 flex flex-wrap gap-2"><button type="button" onClick={() => setRawView((value) => !value)} aria-pressed={rawView} className="rounded-lg border border-line px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`切换为${rawView ? '轨迹' : '原始事件'}`)}</button><button type="button" onClick={() => { if (archive.path && window.atlasDesktop?.openPath) void window.atlasDesktop.openPath(archive.path).then((result) => setNotice(result === 'opened' || result === 'revealed' ? t("已打开归档文件位置。") : t(`打开失败：${result}`))).catch((exc) => setNotice(exc instanceof Error ? exc.message : String(exc))); else setNotice(t("当前运行环境不支持打开本机文件。")); }} className="rounded-lg bg-brand-soft px-3 py-1.5 text-[12px] text-fg">{t(`打开归档路径`)}</button><button type="button" onClick={() => void navigator.clipboard.writeText(archive.path ?? '').then(() => setNotice(t("已复制归档路径。"))).catch(() => setNotice(t("剪贴板不可用，请手动复制上方路径。")))} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`复制路径`)}</button><button type="button" onClick={() => { const blob = new Blob([archive.events.map((event) => JSON.stringify(event)).join('\n') + '\n'], { type: 'application/x-ndjson;charset=utf-8' }); const url = URL.createObjectURL(blob); const anchor = document.createElement('a'); anchor.href = url; anchor.download = `${archive.run_id}.jsonl`; anchor.click(); URL.revokeObjectURL(url); setNotice(t(`已导出 ${archive.event_count ?? archive.events.length} 条事件。`)); }} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`导出事件 JSONL`)}</button><button type="button" onClick={() => setRefresh((value) => value + 1)} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`重新读取`)}</button></div>
      {notice && <p role="status" className="m-0 mt-2 text-[11.5px] text-fg-3">{notice}</p>}
    </div>
    <ol className="m-0 grid list-none gap-2 p-0">{archive.events.map((event, index) => {
      const description = describeTrajectoryEvent(event);
      return <li key={`${String(event.timestamp ?? '')}-${index}`} className="overflow-hidden rounded-xl card-surface">
      <div className="flex flex-wrap gap-x-2 border-b border-line px-3 py-2 text-[11px] text-fg-3"><time>{String(event.timestamp ?? t("无时间戳"))}</time><b className="text-fg-2">{description.label}</b><span className="font-mono">#{index + 1}</span></div>
      {description.detail && <p className="m-0 whitespace-pre-wrap break-words px-3 py-2 text-[12px] text-fg-2">{description.detail}</p>}
      {rawView && <pre className="m-0 max-h-60 overflow-auto whitespace-pre-wrap break-words p-3 font-mono text-[11px] leading-[1.5] text-fg-2">{JSON.stringify(event, null, 2)}</pre>}
    </li>;
    })}</ol>
  </section>;
}
