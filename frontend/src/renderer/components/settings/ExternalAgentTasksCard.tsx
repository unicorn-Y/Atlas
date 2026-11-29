import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { LoaderCircle, Play, RefreshCw, Square, TerminalSquare } from 'lucide-react';
import { api } from '../../services/api';

type AgentTask = {
  id: string;
  backend: string;
  session_id: string;
  status: 'running' | 'completed' | 'failed' | 'cancelled';
  created_at: number;
  updated_at: number;
  error?: string | null;
};

type TaskResult = { id: string; status: string; result: string; events: Array<Record<string, unknown>>; error?: string | null };

const STATUS_LABEL: Record<AgentTask['status'], string> = {
  running: '运行中', completed: '已完成', failed: '失败', cancelled: '已取消',
};

function timeText(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '';
  return new Date(value * 1000).toLocaleString();
}

/**
 * External-agent task monitor: create a delegated turn, poll status, read the
 * result and cancel. Mirrors `/api/agent/tasks*` without owning any adapter.
 */
export default function ExternalAgentTasksCard({ apiBaseUrl, defaultCwd = '', onToast }: {
  apiBaseUrl: string;
  defaultCwd?: string;
  onToast?: (message: string) => void;
}) {
  const [backends, setBackends] = useState<string[]>([]);
  const [tasks, setTasks] = useState<AgentTask[]>([]);
  const [backend, setBackend] = useState('');
  const [prompt, setPrompt] = useState('');
  const [cwd, setCwd] = useState(defaultCwd);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [results, setResults] = useState<Record<string, TaskResult>>({});

  useEffect(() => { setCwd(defaultCwd); }, [defaultCwd]);

  const refresh = useCallback(async () => {
    if (!apiBaseUrl) return;
    const [backendList, taskList] = await Promise.all([
      api<{ backends?: string[] }>(apiBaseUrl, '/api/agent/backends'),
      api<{ tasks?: AgentTask[] }>(apiBaseUrl, '/api/agent/tasks?limit=50'),
    ]);
    const names = (backendList.backends ?? []).filter((name): name is string => typeof name === 'string');
    setBackends(names);
    setBackend((current) => current && names.includes(current) ? current : (names[0] ?? ''));
    setTasks((taskList.tasks ?? []).filter((task) => task && typeof task.id === 'string'));
  }, [apiBaseUrl]);

  useEffect(() => {
    void refresh().catch((exc) => setError(exc instanceof Error ? exc.message : String(exc)));
  }, [refresh]);

  const running = useMemo(() => tasks.some((task) => task.status === 'running'), [tasks]);
  useEffect(() => {
    if (!running) return undefined;
    const timer = window.setInterval(() => {
      void refresh().catch(() => undefined);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh, running]);

  const run = async (action: () => Promise<void>) => {
    if (busy) return;
    setBusy(true);
    setError('');
    try { await action(); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };

  const createTask = () => run(async () => {
    if (!backend || !prompt.trim()) return;
    await api(apiBaseUrl, `/api/agent/backends/${encodeURIComponent(backend)}/tasks`, {
      method: 'POST',
      json: { prompt: prompt.trim(), ...(cwd.trim() ? { cwd: cwd.trim() } : {}) },
    });
    setPrompt('');
    onToast?.(t(`已交给 ${backend} 执行；可在下方查看状态`));
    await refresh();
  });

  const cancelTask = (task: AgentTask) => run(async () => {
    await api(apiBaseUrl, `/api/agent/tasks/${encodeURIComponent(task.id)}/cancel`, { method: 'POST' });
    await refresh();
  });

  const loadResult = (task: AgentTask) => run(async () => {
    const value = await api<TaskResult>(apiBaseUrl, `/api/agent/tasks/${encodeURIComponent(task.id)}/result`);
    setResults((current) => ({ ...current, [task.id]: value }));
  });

  return <section aria-label={t("外部 Agent 任务")} className="grid gap-2 rounded-xl bg-sunken p-3">
    <header className="flex items-center gap-2">
      <TerminalSquare size={14} className="text-brand" />
      <h3 className="m-0 flex-1 text-[12.5px] font-semibold text-fg-2">{t(`外部 Agent 任务`)}</h3>
      <button type="button" aria-label={t("刷新外部 Agent 任务")} disabled={busy} onClick={() => void run(refresh)}
        className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40">
        <RefreshCw size={12} className={busy ? 'spin' : undefined} />
      </button>
    </header>
    {backends.length === 0 ? <p className="m-0 text-[12px] text-fg-3">{t("没有已注册的外部 Agent 适配器。可在运行设置里安装 Claude Code、Codex 等命令行。")}</p> : <div className="grid gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <label className="text-[11px] text-fg-3">{t("Agent")}
          <select aria-label={t("外部 Agent 后端")} value={backend} disabled={busy} onChange={(event) => setBackend(event.target.value)}
            className="ml-1 h-7 rounded-md border border-line bg-surface px-1.5 text-[11.5px] text-fg">
            {backends.map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
        </label>
        <input aria-label={t("外部 Agent 工作目录")} value={cwd} disabled={busy} onChange={(event) => setCwd(event.target.value)} placeholder={t("工作目录（可选）")}
          className="h-7 min-w-44 flex-1 rounded-md border border-line bg-surface px-2 text-[11.5px] text-fg" />
      </div>
      <textarea aria-label={t("委派给外部 Agent 的任务")} value={prompt} rows={2} disabled={busy} onChange={(event) => setPrompt(event.target.value)}
        placeholder={t("描述要交给外部 Agent 完成的独立任务")}
        className="min-h-12 w-full resize-y rounded-md border border-line bg-surface px-2 py-1.5 text-[12px] text-fg" />
      <button type="button" disabled={busy || !backend || !prompt.trim()} onClick={() => void createTask()}
        className="inline-flex h-7 items-center justify-center gap-1 justify-self-start rounded-md bg-brand px-3 text-[11.5px] text-white disabled:opacity-45">
        {busy ? <LoaderCircle size={12} className="spin" /> : <Play size={12} />}{t("委派任务")}
      </button>
    </div>}
    {error && <p role="alert" className="m-0 rounded-md bg-danger/10 px-2 py-1.5 text-[11px] text-danger">{error}</p>}
    {tasks.length === 0 ? <p className="m-0 text-[12px] text-fg-3">{t("还没有外部 Agent 任务。")}</p> : <ul className="m-0 grid list-none gap-1.5 p-0">
      {tasks.slice(0, 12).map((task) => <li key={task.id} className="rounded-lg border border-line bg-panel p-2">
        <div className="flex flex-wrap items-center gap-2 text-[11.5px]">
          <b className="text-fg-2">{task.backend}</b>
          <span className={task.status === 'failed' ? 'text-danger' : task.status === 'completed' ? 'text-ok' : 'text-fg-3'}>{t(STATUS_LABEL[task.status] ?? task.status)}</span>
          <span className="min-w-0 flex-1 truncate text-[10.5px] text-fg-3" title={task.id}>{task.id}</span>
          <span className="text-[10px] text-fg-3">{timeText(task.created_at)}</span>
          {task.status === 'running' && <button type="button" disabled={busy} onClick={() => void cancelTask(task)}
            className="inline-flex h-6 items-center gap-1 rounded border border-line px-1.5 text-[10.5px] text-danger disabled:opacity-40"><Square size={10} />{t("取消")}</button>}
          {task.status !== 'running' && <button type="button" disabled={busy} onClick={() => void loadResult(task)}
            className="inline-flex h-6 items-center gap-1 rounded border border-line px-1.5 text-[10.5px] text-fg disabled:opacity-40">{t("查看结果")}</button>}
        </div>
        {task.error && <p className="m-0 mt-1 break-all text-[10.5px] text-danger">{task.error}</p>}
        {results[task.id] && <div className="mt-1.5 rounded bg-sunken p-2 text-[11px] text-fg-2">
          <p className="m-0 whitespace-pre-wrap break-words">{results[task.id].result || results[task.id].error || t("（无文本结果）")}</p>
          <p className="m-0 mt-1 text-[10px] text-fg-3">{t(`事件 ${results[task.id].events?.length ?? 0} 条 · 状态 ${results[task.id].status}`)}</p>
        </div>}
      </li>)}
    </ul>}
  </section>;
}