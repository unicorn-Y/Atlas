import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { ArrowDown, ArrowUp, LoaderCircle, Pause, Play, Plus, RotateCcw, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';

export type IdleTask = {
  id: string;
  prompt: string;
  workspace: string;
  position: number;
  status: 'queued' | 'running' | 'paused' | 'completed' | 'failed' | 'cancelled' | string;
  run_id: string;
  run_now: boolean;
  resident: boolean;
  attempt_count: number;
  last_error: string;
  run_started_at: string;
  updated_at: string;
  resume_pending: boolean;
  execution_model?: string;
  execution_reasoning_effort?: string;
};

type IdleQueueResponse = { tasks: IdleTask[] };
type MailRule = { sender: string; subject: string; keyword: string; template: string };
type MailConfig = { enabled: boolean; server: string; username: string; interval_seconds: number; rules: MailRule[] };

const IDLE_STATUS_LABEL: Record<string, string> = localizeTable({
  queued: '排队中', running: '运行中', paused: '已暂停',
  completed: '已完成', failed: '失败', cancelled: '已取消',
});

const IDLE_STATUS_TONE: Record<string, string> = {
  queued: 'bg-sunken text-fg-3',
  running: 'bg-brand-soft text-brand',
  paused: 'bg-warning/10 text-warning',
  completed: 'bg-sunken text-fg-2',
  failed: 'bg-danger-soft text-danger',
  cancelled: 'bg-sunken text-fg-3',
};

const IDLE_POLL_MS = 5000;

function normalizeMail(value: Partial<MailConfig>): MailConfig {
  return {
    enabled: value.enabled === true,
    server: typeof value.server === 'string' ? value.server : '',
    username: typeof value.username === 'string' ? value.username : '',
    interval_seconds: Number.isFinite(value.interval_seconds) ? Number(value.interval_seconds) : 300,
    rules: Array.isArray(value.rules) ? value.rules.filter((rule): rule is MailRule => !!rule && typeof rule === 'object') : [],
  };
}

/**
 * 闲时任务：任务级生命周期（排队/运行/暂停/驻留收尾/失败保留位置）。
 *
 * 轮询只在面板存活且文档可见时进行；面板卸载后所有异步续体都由
 * `usePanelAlive` 丢弃，避免把结果写回已卸载的 React 树。
 */
export function IdleTasksSection({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [tasks, setTasks] = useState<IdleTask[]>([]);
  const [prompt, setPrompt] = useState('');
  const [workspace, setWorkspace] = useState('');
  const [error, setError] = useState('');
  const [actionId, setActionId] = useState('');

  const reload = useCallback(async () => {
    try {
      const result = await api<IdleQueueResponse>(apiBaseUrl, '/api/idle-tasks');
      if (!alive.current) return;
      setTasks(Array.isArray(result.tasks) ? result.tasks : []);
    } catch (cause) {
      if (alive.current) setError(String(cause));
    }
  }, [apiBaseUrl, alive]);

  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!alive.current || document.visibilityState === 'hidden') return;
      void reload();
    }, IDLE_POLL_MS);
    const onVisibility = () => {
      if (alive.current && document.visibilityState !== 'hidden') void reload();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [alive, reload]);

  const addTask = async (event: FormEvent) => {
    event.preventDefault();
    try {
      await api(apiBaseUrl, '/api/idle-tasks', { method: 'POST', json: { prompt, workspace } });
      if (!alive.current) return;
      setPrompt('');
      setError('');
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    }
  };

  const reorder = async (index: number, delta: number) => {
    const next = [...tasks]; const target = index + delta;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    try {
      const result = await api<IdleQueueResponse>(apiBaseUrl, '/api/idle-tasks/order', { method: 'PUT', json: { ids: next.map((task) => task.id) } });
      if (alive.current) setTasks(result.tasks);
    } catch (cause) {
      if (alive.current) setError(String(cause));
    }
  };

  const runAction = async (task: IdleTask, action: 'pause' | 'resume' | 'retry' | 'run-now' | 'delete') => {
    if (actionId) return;
    setActionId(task.id);
    setError('');
    try {
      const base = `/api/idle-tasks/${encodeURIComponent(task.id)}`;
      if (action === 'delete') await api(apiBaseUrl, base, { method: 'DELETE' });
      else if (action === 'run-now') await api(apiBaseUrl, `${base}/run-now`, { method: 'POST' });
      else await api<{ task: IdleTask }>(apiBaseUrl, `${base}/${action}`, { method: 'POST' });
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    } finally {
      if (alive.current) setActionId('');
    }
  };

  const counts = {
    queued: tasks.filter((task) => task.status === 'queued').length,
    running: tasks.filter((task) => task.status === 'running').length,
    paused: tasks.filter((task) => task.status === 'paused').length,
    failed: tasks.filter((task) => task.status === 'failed').length,
    resident: tasks.filter((task) => task.resident).length,
  };

  return <div className="grid gap-3 rounded-xl border border-line p-4" aria-label={t("闲时任务队列")}>
    <div>
      <h3 className="m-0 text-[14px] font-medium">{t(`闲时任务队列`)}</h3>
      <p className="m-0 mt-1 text-[12px] text-fg-3">{t(`默认在 01:00–07:00 或电脑无输入 15 分钟后执行。运行中可暂停/续跑；用户重新输入时会先暂停同一个运行；失败保留队列位置，可重试。`)}</p>
      <p className="m-0 mt-1 text-[11px] tabular-nums text-fg-3" role="status">{t(`
 排队 ${counts.queued} · 运行 ${counts.running} · 暂停 ${counts.paused} · 失败 ${counts.failed}${counts.resident ? t(` · 驻留收尾 ${counts.resident}`) : ''}
 `)}</p>
    </div>
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    <form onSubmit={(event) => void addTask(event)} className="flex flex-wrap gap-2">
      <input value={prompt} onChange={(event) => setPrompt(event.target.value)} placeholder={t("任务提示")} className="h-8 min-w-[220px] flex-1 rounded-md border border-line bg-surface px-2 text-[12px]" />
      <input value={workspace} onChange={(event) => setWorkspace(event.target.value)} placeholder={t("工作区路径（可选）")} className="h-8 min-w-[180px] rounded-md border border-line bg-surface px-2 text-[12px]" />
      <button className="btn primary" disabled={!prompt.trim()}><Plus size={14} />{t("加入队列")}</button>
    </form>
    <div className="grid gap-1">
      {tasks.map((task, index) => {
        const busy = actionId === task.id;
        const active = task.status === 'running' || task.status === 'paused';
        const queuePosition = ['queued', 'running', 'paused'].includes(task.status)
          ? tasks.slice(0, index + 1).filter((item) => ['queued', 'running', 'paused'].includes(item.status)).length
          : 0;
        return <div key={task.id} data-task-id={task.id} data-status={task.status} data-resident={task.resident ? 'true' : 'false'}
          className="flex items-start gap-2 rounded-lg bg-sunken px-2 py-1.5 text-[12px]">
          <div className="min-w-0 flex-1">
            <p className="m-0 truncate" title={task.prompt}>{task.prompt}</p>
            <p className="m-0 mt-0.5 flex flex-wrap items-center gap-1.5 text-[10.5px] text-fg-3">
              {queuePosition > 0 && <span className="tabular-nums" aria-label={t(`队列位置 ${queuePosition}`)} title={t(`队列序号 ${task.position}`)}>{t(`位置 #${queuePosition}`)}</span>}
              <span className={`rounded-full px-1.5 py-0.5 ${IDLE_STATUS_TONE[task.status] ?? 'bg-sunken text-fg-3'}`}>{IDLE_STATUS_LABEL[task.status] ?? task.status}</span>
              {task.resident && <span className="rounded-full bg-brand-soft px-1.5 py-0.5 text-brand">{t(`驻留收尾`)}</span>}
              {task.resume_pending && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-fg-2">{t(`恢复中`)}</span>}
              {task.attempt_count > 0 && <span className="tabular-nums">{t(`第 ${task.attempt_count} 次尝试`)}</span>}
              {task.run_id && <span className="font-mono" title={task.run_id}>run {task.run_id.slice(0, 8)}</span>}
              {task.workspace && <span className="max-w-[180px] truncate" title={task.workspace}>{task.workspace}</span>}
            </p>
            {task.last_error && <details className="mt-1 text-[11px] text-danger">
              <summary className="cursor-pointer">{t(`失败原因`)}</summary>
              <p className="m-0 whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{task.last_error}</p>
            </details>}
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            <button type="button" aria-label={t("上移")} disabled={busy || index === 0} onClick={() => void reorder(index, -1)}><ArrowUp size={14} /></button>
            <button type="button" aria-label={t("下移")} disabled={busy || index === tasks.length - 1} onClick={() => void reorder(index, 1)}><ArrowDown size={14} /></button>
            {task.status === 'queued' && <button type="button" aria-label={t("立即运行")} disabled={busy} onClick={() => void runAction(task, 'run-now')}><Play size={14} /></button>}
            {task.status === 'running' && <button type="button" aria-label={t("暂停任务")} disabled={busy} onClick={() => void runAction(task, 'pause')}>{busy ? <LoaderCircle size={14} className="spin" /> : <Pause size={14} />}</button>}
            {task.status === 'paused' && <button type="button" aria-label={t("继续任务")} disabled={busy} onClick={() => void runAction(task, 'resume')}><Play size={14} /></button>}
            {(task.status === 'failed' || task.status === 'cancelled') && <button type="button" aria-label={t("重试任务")} disabled={busy} onClick={() => void runAction(task, 'retry')}>{busy ? <LoaderCircle size={14} className="spin" /> : <RotateCcw size={14} />}</button>}
            <button type="button" aria-label={active ? '取消并删除任务' : '删除任务'} disabled={busy} onClick={() => void runAction(task, 'delete')}><Trash2 size={14} /></button>
          </div>
        </div>;
      })}
      {!tasks.length && <p className="m-0 rounded-lg bg-sunken px-2 py-3 text-center text-[12px] text-fg-3">{t(`暂无闲时任务。加入后会按队列顺序在空闲时执行。`)}</p>}
    </div>
  </div>;
}

export default function BackgroundTasksPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const alive = usePanelAlive();
  const [mail, setMail] = useState<MailConfig>({ enabled: false, server: '', username: '', interval_seconds: 300, rules: [] });
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    void api<MailConfig>(apiBaseUrl, '/api/mail-trigger').then((config) => {
      if (!alive.current) return;
      setMail(normalizeMail(config));
    }).catch((cause) => { if (alive.current) setError(String(cause)); });
  }, [apiBaseUrl, alive]);

  const addRule = () => setMail((current) => ({ ...current, rules: [...current.rules, { sender: '', subject: '', keyword: '', template: '请处理这封邮件：{subject}\n发件人：{sender}\n摘要：{body_summary}' }] }));
  const saveMail = async (event: FormEvent) => {
    event.preventDefault();
    try {
      const saved = await api<MailConfig>(apiBaseUrl, '/api/mail-trigger', { method: 'PUT', json: { ...mail, password: password || undefined } });
      if (!alive.current) return;
      setMail(normalizeMail(saved));
      setPassword(''); setError('');
    } catch (cause) { if (alive.current) setError(String(cause)); }
  };

  return <section className="grid max-w-[900px] gap-6" aria-label={t("后台任务设置")}>
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    <IdleTasksSection apiBaseUrl={apiBaseUrl} />
    <form onSubmit={(event) => void saveMail(event)} className="grid gap-3 rounded-xl border border-line p-4">
      <div><h3 className="m-0 text-[14px] font-medium">{t(`IMAP 邮件触发`)}</h3><p className="m-0 mt-1 text-[12px] text-fg-3">{t(`授权码存入系统密钥库；Atlas 只把匹配邮件的主题、发件人和摘要填入任务模板。`)}</p></div>
      <label className="flex items-center gap-2 text-[12px]"><input type="checkbox" checked={mail.enabled} onChange={(event) => setMail({ ...mail, enabled: event.target.checked })} />{t("启用轮询")}</label>
      <div className="grid gap-2 sm:grid-cols-2">
        <input value={mail.server} onChange={(event) => setMail({ ...mail, server: event.target.value })} placeholder={t("IMAP 服务器，例如 imap.example.com")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />
        <input value={mail.username} onChange={(event) => setMail({ ...mail, username: event.target.value })} placeholder={t("账号")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />
        <input type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder={t("授权码（留空保持已保存值）")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />
        <input type="number" min={30} max={86400} value={mail.interval_seconds} onChange={(event) => setMail({ ...mail, interval_seconds: Number(event.target.value) })} aria-label={t("轮询间隔秒")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />
      </div>
      {(mail.rules ?? []).map((rule, index) => <div key={index} className="grid gap-2 rounded-lg bg-sunken p-2 sm:grid-cols-2">
        {(['sender', 'subject', 'keyword', 'template'] as const).map((field) => <input key={field} value={rule[field]} onChange={(event) => setMail({ ...mail, rules: mail.rules.map((item, i) => i === index ? { ...item, [field]: event.target.value } : item) })} placeholder={{ sender: '发件人包含', subject: '主题包含', keyword: '正文或主题关键字', template: '任务模板：{subject} {sender} {body_summary}' }[field]} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]" />)}
      </div>)}
      <div className="flex gap-2"><button type="button" className="btn ghost" onClick={addRule}><Plus size={14} />{t("添加规则")}</button><button className="btn primary">{t(`保存 IMAP 设置`)}</button></div>
    </form>
  </section>;
}