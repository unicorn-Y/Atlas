import { t } from '../../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import { CircleStop, Radio, RefreshCw } from 'lucide-react';
import { backend } from '../../../store/useAtlasStore';
import { cn } from '../../../ui/cn';
import { ansiToSpans } from './ansi';
import { TerminalPtyClient, type AttachableJob, type JobOutputPayload } from './terminalClient';

const TERMINAL_STATES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted']);

const stateTone = (state: string): string => {
  if (state === 'running') return 'bg-ok';
  if (state === 'queued') return 'bg-brand';
  if (state === 'failed') return 'bg-danger';
  if (state === 'succeeded') return 'bg-ok';
  return 'bg-fg-3';
};

/**
 * Jobs attachment tab: reads the Wave 6 JobEngine record, streams its bounded
 * output tails, and offers one-click cancellation (the engine kills the whole
 * process tree before settling the record).
 *
 * Attachment state is always visible: the header carries an "已附着" badge and
 * the job id; detaching only removes this view, the background job itself is
 * untouched.
 */
export default function JobAttachmentView({ jobId, active }: { jobId: string; active: boolean }) {
  const [job, setJob] = useState<AttachableJob | null>(null);
  const [output, setOutput] = useState<JobOutputPayload | null>(null);
  const [available, setAvailable] = useState(true);
  const [unavailableReason, setUnavailableReason] = useState('');
  const [notice, setNotice] = useState('');
  const [cancelling, setCancelling] = useState(false);
  const [reload, setReload] = useState(0);
  const preRef = useRef<HTMLPreElement>(null);
  const pinnedRef = useRef(true);

  useEffect(() => {
    if (!active) return;
    let disposed = false;
    const client = new TerminalPtyClient(backend.apiBaseUrl);
    const load = async () => {
      try {
        const [list, chunk] = await Promise.all([client.jobs(), client.jobOutput(jobId)]);
        if (disposed) return;
        setAvailable(list.available);
        setUnavailableReason(list.reason ?? '');
        setJob(list.jobs.find((candidate) => candidate.id === jobId) ?? job);
        setOutput(chunk);
      } catch (error) {
        if (disposed) return;
        setNotice(error instanceof Error ? t(`读取作业失败：${error.message}`) : t("读取作业失败"));
      }
    };
    void load();
    const timer = window.setInterval(load, 1500);
    return () => { disposed = true; window.clearInterval(timer); };
    // `job` is intentionally not a dependency: the poll carries the latest one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId, active, reload]);

  useEffect(() => {
    if (!pinnedRef.current) return;
    const pre = preRef.current;
    if (pre) pre.scrollTop = pre.scrollHeight;
  }, [output?.stdout, output?.stderr, output?.state]);

  const terminate = async () => {
    setCancelling(true);
    setNotice('');
    try {
      const client = new TerminalPtyClient(backend.apiBaseUrl);
      const result = await client.cancelJob(jobId);
      setNotice(result.cancelled
        ? t("已终止作业，JobEngine 已回收整棵进程树。")
        : t("作业已经结束，无需终止。"));
      const chunk = await client.jobOutput(jobId).catch(() => null);
      if (chunk) setOutput(chunk);
      const list = await client.jobs().catch(() => null);
      if (list?.available) setJob(list.jobs.find((candidate) => candidate.id === jobId) ?? job);
    } catch (error) {
      setNotice(error instanceof Error ? t(`终止失败：${error.message}`) : t("终止失败"));
    } finally {
      setCancelling(false);
    }
  };

  const terminal = job ? TERMINAL_STATES.has(job.state) : false;
  const text = [output?.stdout ?? '', output?.stderr ? `\n[stderr]\n${output.stderr}` : ''].join('');
  const spans = ansiToSpans(text);
  const dropped = (output?.stdout_dropped_bytes ?? 0) + (output?.stderr_dropped_bytes ?? 0);

  return <div className="flex h-full min-h-0 flex-col gap-2" data-job-attached={jobId}>
    <div className="flex min-h-8 flex-wrap items-center gap-2 rounded-lg bg-sunken px-2.5 py-1.5 text-[11.5px] text-fg-2">
      <span className="inline-flex items-center gap-1 rounded-full bg-overlay px-2 py-0.5 text-fg" data-attach-state="attached">
        <Radio size={11} className="text-brand" />{t("已附着")}
      </span>
      <span className={cn('size-1.5 shrink-0 rounded-full', stateTone(job?.state ?? 'running'))} />
      <strong className="min-w-0 truncate font-medium text-fg" title={job?.title ?? jobId}>{job?.title ?? jobId}</strong>
      <span className="shrink-0 text-fg-3">{job?.state ?? t("读取中")}{job?.exit_code != null ? t(` · 退出 ${job.exit_code}`) : ''}</span>
      <span className="min-w-0 flex-1" />
      {dropped > 0 && <span className="shrink-0 text-warn" title={t("JobEngine 的输出环形缓冲已丢弃较早内容")}>{t(`${dropped} 字节已滚动丢弃`)}</span>}
      <button type="button" aria-label={t("刷新作业输出")} title={t("立即刷新")} onClick={() => { setNotice(''); pinnedRef.current = true; setReload((value) => value + 1); }}
        className="grid size-6 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><RefreshCw size={12} /></button>
      <button type="button" aria-label={t("终止作业并回收进程树")} title={t("终止作业并回收整棵进程树")}
        onClick={() => void terminate()}
        disabled={cancelling || terminal}
        className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-fg-2 hover:bg-hover hover:text-danger disabled:opacity-40">
        <CircleStop size={12} />{cancelling ? t("正在终止…") : t("终止（回收进程树）")}
      </button>
    </div>
    {!available && <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-2">{t(`
 当前后端没有可用的后台作业接口${unavailableReason ? `（${unavailableReason}）` : ''}。附着视图保持挂起，作业本身不受影响。
 `)}</p>}
    {notice && <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-2">{notice}</p>}
    {job?.error && <p role="alert" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-danger">{job.error}</p>}
    <pre ref={preRef} aria-label={t("后台作业输出")} onScroll={(event) => {
      const element = event.currentTarget;
      pinnedRef.current = element.scrollHeight - element.scrollTop - element.clientHeight < 24;
    }} className="m-0 min-h-[160px] flex-1 overflow-auto rounded-xl bg-[#1c1c1e] p-3 font-mono text-[11.5px] leading-[1.55] whitespace-pre-wrap text-[#e4e4e7]">
      {spans.length
        ? spans.map((span, index) => <span key={index} style={{
          color: span.style.inverse ? span.style.bg ?? '#1c1c1e' : span.style.fg,
          background: span.style.inverse ? span.style.fg ?? '#e4e4e7' : span.style.bg,
          fontWeight: span.style.bold ? 600 : undefined,
          fontStyle: span.style.italic ? 'italic' : undefined,
          textDecoration: span.style.underline ? 'underline' : undefined,
          opacity: span.style.dim ? 0.65 : undefined,
        }}>{span.text}</span>)
        : <span className="text-fg-3">{t('（还没有输出）')}</span>}
    </pre>
  </div>;
}