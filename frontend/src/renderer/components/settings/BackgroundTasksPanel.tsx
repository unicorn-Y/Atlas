import { localizeTable, t } from '../../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { ArrowDown, ArrowUp, ExternalLink, LoaderCircle, Pause, Play, Plus, RotateCcw, Ticket, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';

export type IdleTask = {
  id: string;
  title?: string;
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
  permission_preset?: string;
  conversation_id?: string;
};

export type OffpeakTicket = {
  id: string;
  task_id: string;
  state: 'ready' | 'active' | 'paused' | 'expired' | 'settled' | string;
  queue_position: number;
  expires_in?: number;
  next_poll_in?: number;
  pause_reason?: string;
};

export type OffpeakResident = {
  ticket_id: string;
  task_id: string;
  state: 'resident' | 'user_takeover' | 'ticket_released' | 'completed' | string;
  renewal_id?: string;
  detail?: string;
};

type IdleQueueResponse = { tasks: IdleTask[] };
type TicketListResponse = { tickets: OffpeakTicket[] };
type ResidentListResponse = { residents: OffpeakResident[] };
type AvailabilityResponse = { take_number?: boolean; available?: boolean; reason?: string; max_concurrent?: number; active?: number };
type TemplateResponse = { templates?: Array<{ id: string; title: string; prompt: string }> };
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

const TICKET_STATE_LABEL: Record<string, string> = localizeTable({
  ready: '待执行', active: '执行中', paused: '票据暂停', expired: '票据过期', settled: '票据已结算',
});

const IDLE_POLL_MS = 5000;
const EFFORT_OPTIONS = ['', 'minimal', 'low', 'medium', 'high'] as const;
const PERMISSION_OPTIONS = [['ask', '每次询问'], ['trusted', '可信'], ['observe', '只读观察'], ['free', '完全访问']] as const;

function normalizeMail(value: Partial<MailConfig>): MailConfig {
  return {
    enabled: value.enabled === true,
    server: typeof value.server === 'string' ? value.server : '',
    username: typeof value.username === 'string' ? value.username : '',
    interval_seconds: Number.isFinite(value.interval_seconds) ? Number(value.interval_seconds) : 300,
    rules: Array.isArray(value.rules) ? value.rules.filter((rule): rule is MailRule => !!rule && typeof rule === 'object') : [],
  };
}

function newTaskId(): string {
  const cryptoApi = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  return cryptoApi?.randomUUID?.() ?? `idle-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

/**
 * 闲时任务：任务级生命周期（排队/运行/暂停/驻留收尾/失败保留位置）。
 *
 * 轮询只在面板存活且文档可见时进行；面板卸载后所有异步续体都由
 * `usePanelAlive` 丢弃，避免把结果写回已卸载的 React 树。
 *
 * G033: 创建时冻结标题/模型/推理强度/权限，执行时不再跟随全局配置。
 * G034: 可绑定已有会话，运行结果可从队列直接打开。
 * 票据：/api/automations/offpeak/tickets 展示服务端位置、暂停/续跑与驻留交接。
 */
export function IdleTasksSection({ apiBaseUrl, onOpenConversation }: { apiBaseUrl: string; onOpenConversation?: (id: string) => void }) {
  const alive = usePanelAlive();
  const [tasks, setTasks] = useState<IdleTask[]>([]);
  const [history, setHistory] = useState<IdleTask[]>([]);
  const [tickets, setTickets] = useState<Record<string, OffpeakTicket>>({});
  const [residents, setResidents] = useState<Record<string, OffpeakResident>>({});
  const [availability, setAvailability] = useState<AvailabilityResponse | null>(null);
  const [templates, setTemplates] = useState<Array<{ id: string; title: string; prompt: string }>>([]);
  const [tab, setTab] = useState<'queue' | 'history'>('queue');
  const [prompt, setPrompt] = useState('');
  const [title, setTitle] = useState('');
  const [workspace, setWorkspace] = useState('');
  const [conversationId, setConversationId] = useState('');
  const [model, setModel] = useState('');
  const [effort, setEffort] = useState('');
  const [permissionPreset, setPermissionPreset] = useState('ask');
  const [error, setError] = useState('');
  const [actionId, setActionId] = useState('');

  const reload = useCallback(async () => {
    try {
      const [queue, ticketBody, residentBody, gateBody, templateBody, historyBody] = await Promise.all([
        api<IdleQueueResponse>(apiBaseUrl, '/api/idle-tasks'),
        api<TicketListResponse>(apiBaseUrl, '/api/automations/offpeak/tickets').catch(() => ({ tickets: [] })),
        api<ResidentListResponse>(apiBaseUrl, '/api/automations/offpeak/residents').catch(() => ({ residents: [] })),
        api<AvailabilityResponse>(apiBaseUrl, '/api/automations/offpeak/availability').catch(() => null),
        api<TemplateResponse>(apiBaseUrl, '/api/idle-tasks/templates').catch(() => ({ templates: [] })),
        api<IdleQueueResponse>(apiBaseUrl, '/api/idle-tasks/history').catch(() => ({ tasks: [] })),
      ]);
      if (!alive.current) return;
      setTasks(Array.isArray(queue.tasks) ? queue.tasks : []);
      setTickets(Object.fromEntries((Array.isArray(ticketBody.tickets) ? ticketBody.tickets : []).map((ticket) => [ticket.task_id, ticket])));
      setResidents(Object.fromEntries((Array.isArray(residentBody.residents) ? residentBody.residents : []).map((resident) => [resident.ticket_id, resident])));
      setAvailability(gateBody && typeof gateBody === 'object' ? gateBody : null);
      setTemplates(Array.isArray(templateBody?.templates) ? templateBody.templates : []);
      setHistory(Array.isArray(historyBody?.tasks) ? historyBody.tasks : []);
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
      const id = newTaskId();
      await api(apiBaseUrl, '/api/idle-tasks', {
        method: 'POST',
        json: {
          id, prompt, title, workspace, conversation_id: conversationId.trim(),
          execution_model: model, execution_reasoning_effort: effort,
          permission_preset: permissionPreset,
        },
      });
      // The ticket is a local quota gate; failing to get one never drops the task.
      await api(apiBaseUrl, '/api/automations/offpeak/tickets', {
        method: 'POST', json: { task_id: id },
      }).catch(() => undefined);
      if (!alive.current) return;
      setPrompt(''); setTitle(''); setConversationId('');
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
      const ticket = tickets[task.id];
      if (action === 'delete') {
        if (ticket && ['ready', 'active', 'paused'].includes(ticket.state)) {
          await api(apiBaseUrl, `/api/automations/offpeak/tickets/${encodeURIComponent(ticket.id)}/settle`, {
            method: 'POST', json: { outcome: 'deleted' },
          }).catch(() => undefined);
        }
        await api(apiBaseUrl, base, { method: 'DELETE' });
      } else if (action === 'run-now') await api(apiBaseUrl, `${base}/run-now`, { method: 'POST' });
      else {
        await api<{ task: IdleTask }>(apiBaseUrl, `${base}/${action}`, { method: 'POST' });
        if (ticket) {
          await api(apiBaseUrl, `/api/automations/offpeak/tickets/${encodeURIComponent(ticket.id)}/${action}`, {
            method: 'POST', json: {},
          }).catch(() => undefined);
        }
      }
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    } finally {
      if (alive.current) setActionId('');
    }
  };

  const residentAction = async (ticketId: string, eventName: 'user_takeover' | 'ticket_released') => {
    setActionId(ticketId);
    setError('');
    try {
      await api(apiBaseUrl, `/api/automations/offpeak/residents/${encodeURIComponent(ticketId)}/events`, {
        method: 'POST', json: { event: eventName },
      });
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    } finally {
      if (alive.current) setActionId('');
    }
  };

  const deleteHistory = async (taskId: string) => {
    setActionId(taskId);
    setError('');
    try {
      await api(apiBaseUrl, `/api/idle-tasks/history/${encodeURIComponent(taskId)}`, { method: 'DELETE' });
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    } finally {
      if (alive.current) setActionId('');
    }
  };

  const clearHistory = async () => {
    if (actionId) return;
    setActionId('history');
    setError('');
    try {
      await api(apiBaseUrl, '/api/idle-tasks/history', { method: 'DELETE' });
      await reload();
    } catch (cause) {
      if (alive.current) setError(String(cause));
    } finally {
      if (alive.current) setActionId('');
    }
  };

  const applyTemplate = (templateId: string) => {
    const template = templates.find((item) => item.id === templateId);
    if (!template) return;
    setTitle(template.title);
    setPrompt(template.prompt);
  };

  const ticketGate = availability?.take_number === false;
  const gateReason = ticketGate
    ? t(`票据不可用（${availability?.reason || 'quota'}）；仍有队列位置，稍后可继续。`)
    : '';

  const counts = {
    queued: tasks.filter((task) => task.status === 'queued').length,
    running: tasks.filter((task) => task.status === 'running').length,
    paused: tasks.filter((task) => task.status === 'paused').length,
    failed: tasks.filter((task) => task.status === 'failed').length,
    resident: tasks.filter((task) => task.resident).length,
  };
  const shownTasks = tab === 'history' ? history : tasks.filter((task) => task.status !== 'completed');

  return <div className="grid gap-3 rounded-xl border border-line p-4" aria-label={t("闲时任务队列")}>
    <div>
      <h3 className="m-0 text-[14px] font-medium">{t(`闲时任务队列`)}</h3>
      <p className="m-0 mt-1 text-[12px] text-fg-3">{t(`默认在 01:00–07:00 或电脑无输入 15 分钟后执行。运行中可暂停/续跑；用户重新输入时会先暂停同一个运行；失败保留队列位置，可重试。`)}</p>
      <div className="mt-2 flex flex-wrap items-center gap-2" role="tablist" aria-label={t("闲时任务视图")}>
        <button type="button" role="tab" aria-selected={tab === 'queue'} aria-label={t("队列")} onClick={() => setTab('queue')} className={`btn h-7 ${tab === 'queue' ? 'primary' : 'ghost'}`}>{t("队列")}</button>
        <button type="button" role="tab" aria-selected={tab === 'history'} aria-label={t("历史")} onClick={() => setTab('history')} className={`btn h-7 ${tab === 'history' ? 'primary' : 'ghost'}`}>{t(`历史 ${history.length}`)}</button>
        <span className="flex-1" />
        {tab === 'history' && <button type="button" className="btn ghost h-7" aria-label={t("清除历史")} disabled={!history.length || Boolean(actionId)} onClick={() => void clearHistory()}>{t("清除历史")}</button>}
      </div>
      {tab === 'queue' && <p className="m-0 mt-1 text-[11px] tabular-nums text-fg-3" role="status">{t(`
 排队 ${counts.queued} · 运行 ${counts.running} · 暂停 ${counts.paused} · 失败 ${counts.failed}${counts.resident ? t(` · 驻留收尾 ${counts.resident}`) : ''}
 `)}</p>}
      {tab === 'history' && <p className="m-0 mt-1 text-[11px] text-fg-3" role="status" aria-live="polite">{t(`已完成 ${history.filter((task) => task.status === 'completed').length} · 失败 ${history.filter((task) => task.status === 'failed').length} · 取消 ${history.filter((task) => task.status === 'cancelled').length}`)}</p>}
    </div>
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    {tab === 'queue' && <form onSubmit={(event) => void addTask(event)} className="grid gap-2">
      <div className="flex flex-wrap gap-2">
        {templates.length > 0 && <select aria-label={t("任务模板")} defaultValue="" onChange={(event) => applyTemplate(event.target.value)} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">
          <option value="">{t("选择模板…")}</option>
          {templates.map((template) => <option key={template.id} value={template.id}>{template.title}</option>)}
        </select>}
        <input value={title} onChange={(event) => setTitle(event.target.value)} placeholder={t("任务标题（可选）")} aria-label={t("任务标题")} className="h-8 min-w-[160px] rounded-md border border-line bg-surface px-2 text-[12px]" />
        <input value={prompt} onChange={(event) => setPrompt(event.target.value)} placeholder={t("任务提示")} className="h-8 min-w-[220px] flex-1 rounded-md border border-line bg-surface px-2 text-[12px]" />
        <input value={workspace} onChange={(event) => setWorkspace(event.target.value)} placeholder={t("工作区路径（可选）")} className="h-8 min-w-[180px] rounded-md border border-line bg-surface px-2 text-[12px]" />
      </div>
      <div className="flex flex-wrap gap-2">
        <select value={model} onChange={(event) => setModel(event.target.value)} aria-label={t("执行模型")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">
          <option value="">{t("默认模型")}</option>
          <option value="inherit">{t("跟随全局")}</option>
        </select>
        <select value={effort} onChange={(event) => setEffort(event.target.value)} aria-label={t("推理强度")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">
          {EFFORT_OPTIONS.map((value) => <option key={value} value={value}>{value || t("默认推理强度")}</option>)}
        </select>
        <select value={permissionPreset} onChange={(event) => setPermissionPreset(event.target.value)} aria-label={t("权限预设")} className="h-8 rounded-md border border-line bg-surface px-2 text-[12px]">
          {PERMISSION_OPTIONS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
        <input value={conversationId} onChange={(event) => setConversationId(event.target.value)} placeholder={t("绑定已有会话 id（可选）")} aria-label={t("绑定会话")} className="h-8 min-w-[200px] flex-1 rounded-md border border-line bg-surface px-2 text-[12px]" />
        <button className="btn primary" disabled={!prompt.trim() || ticketGate} title={gateReason || undefined}><Plus size={14} />{t("加入队列")}</button>
      </div>
      {gateReason && <p className="m-0 text-[11px] text-warning" role="status">{gateReason}</p>}
    </form>}
    <div className="grid gap-1" aria-label={tab === 'history' ? t("历史任务") : t("队列任务")}>
      {shownTasks.map((task, index) => {
        const busy = actionId === task.id;
        const active = task.status === 'running' || task.status === 'paused';
        const ticket = tickets[task.id];
        const resident = ticket ? residents[ticket.id] : undefined;
        const queuePosition = ticket?.queue_position || (['queued', 'running', 'paused'].includes(task.status)
          ? tasks.slice(0, index + 1).filter((item) => ['queued', 'running', 'paused'].includes(item.status)).length
          : 0);
        return <div key={task.id} data-task-id={task.id} data-status={task.status} data-resident={task.resident ? 'true' : 'false'}
          data-ticket-state={ticket?.state ?? ''}
          className="flex items-start gap-2 rounded-lg bg-sunken px-2 py-1.5 text-[12px]">
          <div className="min-w-0 flex-1">
            <p className="m-0 truncate" title={task.prompt}>{task.title ? `${task.title} · ${task.prompt}` : task.prompt}</p>
            <p className="m-0 mt-0.5 flex flex-wrap items-center gap-1.5 text-[10.5px] text-fg-3">
              {queuePosition > 0 && <span className="tabular-nums" aria-label={t(`队列位置 ${queuePosition}`)} title={t(`队列序号 ${task.position}`)}>{t(`位置 #${queuePosition}`)}</span>}
              <span className={`rounded-full px-1.5 py-0.5 ${IDLE_STATUS_TONE[task.status] ?? 'bg-sunken text-fg-3'}`}>{IDLE_STATUS_LABEL[task.status] ?? task.status}</span>
              {ticket && <span className="flex items-center gap-1 rounded-full bg-sunken px-1.5 py-0.5 text-fg-2" data-ticket-id={ticket.id}>
                <Ticket size={10} aria-hidden="true" />{t(`票据 ${TICKET_STATE_LABEL[ticket.state] ?? ticket.state}`)}
                {ticket.state === 'ready' && ticket.next_poll_in != null && <span className="tabular-nums">{t(` · ${Math.max(0, Math.ceil(ticket.next_poll_in))}s 后轮询`)}</span>}
                {ticket.state === 'active' && ticket.expires_in != null && <span className="tabular-nums">{t(` · ${Math.max(0, Math.ceil(ticket.expires_in / 60))} 分钟后过期`)}</span>}
              </span>}
              {task.resident && <span className="rounded-full bg-brand-soft px-1.5 py-0.5 text-brand">{t(`驻留收尾`)}</span>}
              {resident && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-fg-2">{t(`驻留：${resident.state}`)}</span>}
              {task.resume_pending && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-fg-2">{t(`恢复中`)}</span>}
              {task.attempt_count > 0 && <span className="tabular-nums">{t(`第 ${task.attempt_count} 次尝试`)}</span>}
              {task.execution_model && <span className="max-w-[140px] truncate" title={task.execution_model}>{task.execution_model}</span>}
              {task.execution_reasoning_effort && <span>{task.execution_reasoning_effort}</span>}
              {task.permission_preset && task.permission_preset !== 'ask' && <span>{task.permission_preset}</span>}
              {task.run_id && <span className="font-mono" title={task.run_id}>run {task.run_id.slice(0, 8)}</span>}
              {task.workspace && <span className="max-w-[180px] truncate" title={task.workspace}>{task.workspace}</span>}
            </p>
            {task.last_error && <details className="mt-1 text-[11px] text-danger">
              <summary className="cursor-pointer">{t(`失败原因`)}</summary>
              <p className="m-0 whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{task.last_error}</p>
            </details>}
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            {tab === 'history' ? <>
              {task.run_id && <span className="font-mono text-[10px] text-fg-3" title={task.run_id}>run {task.run_id.slice(0, 8)}</span>}
              <button type="button" aria-label={t("删除历史")} disabled={busy} onClick={() => void deleteHistory(task.id)}>{busy ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={14} />}</button>
            </> : <>
              <button type="button" aria-label={t("上移")} disabled={busy || index === 0} onClick={() => void reorder(index, -1)}><ArrowUp size={14} /></button>
              <button type="button" aria-label={t("下移")} disabled={busy || index === shownTasks.length - 1} onClick={() => void reorder(index, 1)}><ArrowDown size={14} /></button>
              {task.status === 'queued' && <button type="button" aria-label={t("立即运行")} disabled={busy} onClick={() => void runAction(task, 'run-now')}><Play size={14} /></button>}
              {task.status === 'running' && <button type="button" aria-label={t("暂停任务")} disabled={busy} onClick={() => void runAction(task, 'pause')}>{busy ? <LoaderCircle size={14} className="spin" /> : <Pause size={14} />}</button>}
              {task.status === 'paused' && <button type="button" aria-label={t("继续任务")} disabled={busy} onClick={() => void runAction(task, 'resume')}><Play size={14} /></button>}
              {(task.status === 'failed' || task.status === 'cancelled') && <button type="button" aria-label={t("重试任务")} disabled={busy} onClick={() => void runAction(task, 'retry')}>{busy ? <LoaderCircle size={14} className="spin" /> : <RotateCcw size={14} />}</button>}
              {resident?.state === 'resident' && ticket && <button type="button" aria-label={t("用户接管")} disabled={busy} onClick={() => void residentAction(ticket.id, 'user_takeover')}>{t("接管")}</button>}
              {task.conversation_id && onOpenConversation && <button type="button" aria-label={t("打开执行会话")} disabled={busy} onClick={() => onOpenConversation(task.conversation_id!)}><ExternalLink size={14} /></button>}
              <button type="button" aria-label={active ? '取消并删除任务' : '删除任务'} disabled={busy} onClick={() => void runAction(task, 'delete')}><Trash2 size={14} /></button>
            </>}
          </div>
        </div>;
      })}
      {!shownTasks.length && <p className="m-0 rounded-lg bg-sunken px-2 py-3 text-center text-[12px] text-fg-3">{tab === 'history' ? t(`暂无历史任务。完成的闲时任务会出现在这里。`) : t(`暂无闲时任务。加入后会按队列顺序在空闲时执行。`)}</p>}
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
