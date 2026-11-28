import { t } from '../../../services/i18n';
import { useEffect, useState } from 'react';
import { Plus, X } from 'lucide-react';
import { cn } from '../../../ui/cn';
import type { AttachableJob, TerminalPtyClient } from './terminalClient';

const RUNNING = new Set(['queued', 'running']);

/**
 * The attach surface for JobEngine background jobs. It polls the job list
 * while open; attaching adds a terminal tab that streams that job's output.
 */
export default function JobPicker({
  client, attachedIds, onAttach, onClose,
}: {
  client: TerminalPtyClient;
  attachedIds: Set<string>;
  onAttach: (job: AttachableJob) => void;
  onClose: () => void;
}) {
  const [jobs, setJobs] = useState<AttachableJob[]>([]);
  const [available, setAvailable] = useState(true);
  const [reason, setReason] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    let disposed = false;
    const load = async () => {
      try {
        const result = await client.jobs();
        if (disposed) return;
        setAvailable(result.available);
        setReason(result.reason ?? '');
        setJobs(result.jobs);
        setError('');
      } catch (caught) {
        if (!disposed) setError(caught instanceof Error ? caught.message : t("读取后台作业失败"));
      }
    };
    void load();
    const timer = window.setInterval(load, 2500);
    return () => { disposed = true; window.clearInterval(timer); };
  }, [client]);

  return <section className="rounded-xl border border-line bg-sunken p-2.5" aria-label={t("后台作业列表")}>
    <div className="mb-2 flex items-center gap-2 text-[12px] text-fg-2">
      <strong className="font-medium text-fg">{t(`后台作业（JobEngine）`)}</strong>
      <span className="text-fg-3">{t(`附着后实时查看输出，可在终端标签里一键终止`)}</span>
      <button type="button" aria-label={t("关闭后台作业列表")} onClick={onClose}
        className="ml-auto grid size-6 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
    </div>
    {error && <p role="alert" className="m-0 mb-2 text-[12px] text-danger">{error}</p>}
    {!available && <p role="status" className="m-0 text-[12px] text-fg-2">{t(`
 后端没有可用的后台作业接口${reason ? `（${reason}）` : ''}；路由挂载后这里会自动列出作业。
 `)}</p>}
    {available && !jobs.length && <p className="m-0 text-[12px] text-fg-3">{t(`当前没有后台作业。`)}</p>}
    {available && jobs.length > 0 && <ul className="m-0 grid max-h-48 gap-1 overflow-auto p-0">
      {jobs.map((job) => {
        const attached = attachedIds.has(job.id);
        return <li key={job.id} className="flex items-center gap-2 rounded-lg bg-overlay px-2 py-1.5 text-[12px]" data-job-row={job.id}>
          <span className={cn('size-1.5 shrink-0 rounded-full', RUNNING.has(job.state) ? 'bg-ok' : 'bg-fg-3')} />
          <span className="min-w-0 flex-1 truncate text-fg" title={job.title}>{job.title}</span>
          <code className="shrink-0 font-mono text-[10.5px] text-fg-3">{job.id}</code>
          <span className="shrink-0 text-[11px] text-fg-3">{job.state}</span>
          <button type="button" disabled={attached} onClick={() => onAttach(job)}
            aria-label={t(`附着作业 ${job.title}`)}
            className="inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-0.5 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-40">
            {attached ? t("已附着") : <><Plus size={11} />{t("附着")}</>}
          </button>
        </li>;
      })}
    </ul>}
  </section>;
}