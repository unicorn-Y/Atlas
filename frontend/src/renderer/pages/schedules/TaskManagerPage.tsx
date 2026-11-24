/** 计划任务管理页：列表、创建、编辑、暂停/恢复、立即运行与删除。 */
import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from 'react';
import {
  CalendarClock, LoaderCircle, Pause, Pencil, Play, Plus, Power, RefreshCw, Search, Trash2, X,
} from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import { CLEAR_ENDED_DISABLED_REASON } from './clear-ended.ts';
import { timingIssue, triggerFromDraft, sameTrigger } from './editor-timing.ts';
import { useRelativeClock } from './relative-clock.ts';
import { formatScheduleFrequency, formatScheduleRelative, nextRunParts, orderScheduleRecords } from './schedule-format.ts';
import { ScheduleTurnCard } from './ScheduleTurnCard.tsx';
import { newTaskDraft, taskDraft, TaskEditorFields } from './TaskEditorFields.tsx';
import type { TaskEditorDraft } from './TaskEditorFields.tsx';
import type { AtlasScheduleRecord, TaskStatus } from './task-record.ts';
import {
  isAgentTurn, isSchedulableTrigger, taskLastRunAt, taskName, taskNextRunAt, taskPrompt, taskStatus,
} from './task-record.ts';

interface AutomationsResponse {
  readonly automations: AtlasScheduleRecord[];
  readonly engine_started?: boolean;
  readonly max_automations?: number;
}

type StatusFilter = 'active' | 'paused' | 'all';

const STATUS_TEXT: Record<TaskStatus, string> = {
  active: '启用中',
  paused: '已暂停',
  disabled: '已禁用',
};

const STATUS_TONE: Record<TaskStatus, string> = {
  active: 'bg-brand-soft text-fg',
  paused: 'bg-sunken text-fg-3',
  disabled: 'bg-sunken text-fg-3',
};

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** 该记录是否能用本页的时间编辑器；不能时给出一句原因。 */
function editorDisabledReason(record: AtlasScheduleRecord): string | undefined {
  if (!isAgentTurn(record)) {
    return record.payload.kind === 'heartbeat'
      ? '心跳自动化在 Agent 的 Heartbeat 页编辑。'
      : '脚本自动化没有指令与时间编辑器，请在自动化页编辑。';
  }
  if (!isSchedulableTrigger(record.trigger)) {
    return '事件/Webhook 触发没有时间规则，请在自动化页编辑。';
  }
  return undefined;
}

function statusFilterMatch(record: AtlasScheduleRecord, filter: StatusFilter): boolean {
  if (filter === 'all') return true;
  return taskStatus(record) === filter;
}

/**
 * 计划任务页。
 *
 * 数据来自 `/api/automations`，与自动化页共用同一份后端记录；本页只编辑
 * `agent_turn` + cron/interval/date 的任务，其余记录只读并说明去自动化页。
 * 创建/更新/删除分别对应 POST/PATCH/DELETE `/api/automations[...]`。
 */
export default function TaskManagerPage({
  apiBaseUrl, connected, onToast,
}: {
  readonly apiBaseUrl: string;
  readonly connected: boolean;
  readonly onToast: (text: string) => void;
}): ReactNode {
  const [records, setRecords] = useState<AtlasScheduleRecord[]>([]);
  const [engineStarted, setEngineStarted] = useState<boolean | null>(null);
  const [maxAutomations, setMaxAutomations] = useState<number | undefined>(undefined);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [search, setSearch] = useState('');
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('active');
  const [selectedId, setSelectedId] = useState('');
  const [editorDraft, setEditorDraft] = useState<TaskEditorDraft | null>(null);
  const [editingId, setEditingId] = useState('');
  const [formError, setFormError] = useState('');
  const [saving, setSaving] = useState(false);
  const [busyAction, setBusyAction] = useState('');
  const [confirmId, setConfirmId] = useState('');
  const now = useRelativeClock();

  const refresh = useCallback(async () => {
    if (!connected) {
      setRecords([]);
      setEngineStarted(null);
      return;
    }
    setLoading(true);
    try {
      const body = await api<AutomationsResponse>(apiBaseUrl, '/api/automations');
      setRecords(body.automations ?? []);
      setEngineStarted(body.engine_started ?? null);
      setMaxAutomations(body.max_automations);
      setError('');
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setLoading(false);
    }
  }, [apiBaseUrl, connected]);

  useEffect(() => { void refresh(); }, [refresh]);

  const counts = useMemo(() => ({
    active: records.filter((record) => taskStatus(record) === 'active').length,
    paused: records.filter((record) => taskStatus(record) === 'paused').length,
    all: records.length,
  }), [records]);

  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase();
    const filtered = records.filter((record) => {
      if (!statusFilterMatch(record, statusFilter)) return false;
      if (needle === '') return true;
      const haystack = `${taskName(record)}\n${taskPrompt(record)}\n${record.id}`.toLowerCase();
      return haystack.includes(needle);
    });
    return orderScheduleRecords(filtered, now);
  }, [records, search, statusFilter, now]);

  const selected = records.find((record) => record.id === selectedId);
  const selectedLastError = selected?.state?.last_error ?? '';

  useEffect(() => {
    if (loading || selectedId === '') return;
    if (!records.some((record) => record.id === selectedId)) setSelectedId('');
  }, [records, selectedId, loading]);

  const startCreate = (): void => {
    setEditorDraft(newTaskDraft(now));
    setEditingId('');
    setFormError('');
    setConfirmId('');
    setSelectedId('');
  };

  const startEdit = (record: AtlasScheduleRecord): void => {
    setEditorDraft(taskDraft(record, now));
    setEditingId(record.id);
    setFormError('');
    setConfirmId('');
    setSelectedId(record.id);
  };

  const closeEditor = (): void => {
    if (saving) return;
    setEditorDraft(null);
    setEditingId('');
    setFormError('');
  };

  const save = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    if (editorDraft === null || saving) return;
    const name = editorDraft.name.trim();
    const prompt = editorDraft.prompt.trim();
    if (name === '') { setFormError('请填写名称。'); return; }
    if (name.length > 120) { setFormError('名称不能超过 120 个字符。'); return; }
    if (prompt === '') { setFormError('请填写指令。'); return; }
    const issue = timingIssue(editorDraft);
    if (issue !== undefined) { setFormError(issue); return; }
    const trigger = triggerFromDraft(editorDraft);
    setSaving(true);
    setFormError('');
    try {
      if (editingId !== '') {
        const original = records.find((record) => record.id === editingId);
        if (original === undefined) throw new Error('任务已不存在，请刷新后重试。');
        const seeded = taskDraft(original, now);
        const patch: Record<string, unknown> = {};
        if (name !== taskName(original)) patch.name = name;
        const messageChanged = prompt !== taskPrompt(original).trim();
        const conversation = editorDraft.conversationId;
        const conversationChanged = conversation !== (original.payload.conversation_id ?? '');
        if (messageChanged || conversationChanged) {
          patch.payload = {
            kind: 'agent_turn',
            ...(messageChanged ? { message: prompt } : {}),
            ...(conversationChanged ? { conversation_id: conversation } : {}),
          };
        }
        if (!sameTrigger(trigger, triggerFromDraft(seeded))) patch.trigger = trigger;
        if (Object.keys(patch).length === 0) {
          onToast('没有改动');
          setEditorDraft(null);
          setEditingId('');
          return;
        }
        const body = await api<{ automation: AtlasScheduleRecord }>(
          apiBaseUrl, `/api/automations/${encodeURIComponent(editingId)}`, { method: 'PATCH', json: patch },
        );
        onToast('已保存计划任务');
        setEditorDraft(null);
        setEditingId('');
        setSelectedId(body.automation?.id ?? editingId);
      } else {
        const body = await api<{ automation: AtlasScheduleRecord }>(apiBaseUrl, '/api/automations', {
          method: 'POST',
          json: {
            name,
            enabled: true,
            trigger,
            payload: {
              kind: 'agent_turn',
              message: prompt,
              conversation_id: editorDraft.conversationId,
            },
            delivery: { mode: 'none' },
            policy: { missed_run: 'skip' },
          },
        });
        onToast('已创建计划任务');
        setEditorDraft(null);
        setSelectedId(body.automation?.id ?? '');
      }
      await refresh();
    } catch (exc) {
      setFormError(errorText(exc));
    } finally {
      setSaving(false);
    }
  };

  const runNow = async (record: AtlasScheduleRecord): Promise<void> => {
    setBusyAction(`run:${record.id}`);
    try {
      await api<Record<string, unknown>>(
        apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}/run-now`, { method: 'POST' },
      );
      onToast('已触发一次运行');
      setError('');
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusyAction('');
    }
    await refresh();
  };

  const togglePause = async (record: AtlasScheduleRecord): Promise<void> => {
    const status = taskStatus(record);
    setBusyAction(`pause:${record.id}`);
    try {
      if (status === 'disabled') {
        await api(apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}`, {
          method: 'PATCH', json: { enabled: true },
        });
        onToast('已启用');
      } else {
        await api(apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}/${status === 'paused' ? 'resume' : 'pause'}`, { method: 'POST' });
        onToast(status === 'paused' ? '已恢复' : '已暂停');
      }
      setError('');
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusyAction('');
    }
    await refresh();
  };

  const remove = async (record: AtlasScheduleRecord): Promise<void> => {
    setBusyAction(`delete:${record.id}`);
    try {
      // 后端只有在请求体给出 conversation_policy 时才不再要求确认；
      // `keep` 表示删除任务、保留历史会话。
      await api(apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}`, {
        method: 'DELETE', json: { conversation_policy: 'keep' },
      });
      onToast('已删除计划任务');
      setConfirmId('');
      setSelectedId('');
      setError('');
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusyAction('');
    }
    await refresh();
  };

  const busy = busyAction !== '';
  const atLimit = maxAutomations !== undefined && records.length >= maxAutomations;

  return (
    <div className="screen page">
      <div className="page-inner">
        <header className="page-head">
          <div>
            <h1>计划任务</h1>
            <p>
              用 cron、固定间隔或一次性时间安排 Agent 执行；底层与自动化页共用 /api/automations。
              {maxAutomations !== undefined && ` 当前 ${records.length} / ${maxAutomations}。`}
            </p>
          </div>
          <div className="btns">
            <Button variant="secondary" size="sm" aria-label="刷新计划任务" disabled={!connected || loading} onClick={() => { void refresh(); }}>
              {loading ? <LoaderCircle className="spin" /> : <RefreshCw />}刷新
            </Button>
            <Button
              variant="primary"
              size="sm"
              disabled={!connected || atLimit}
              title={atLimit ? `已达到自动化上限 ${maxAutomations}` : undefined}
              onClick={startCreate}
            >
              <Plus />新建任务
            </Button>
          </div>
        </header>

        {!connected && <div className="note" role="status">后端未连接：计划任务列表与操作暂不可用。</div>}
        {connected && engineStarted === false && (
          <div className="note" role="status">自动化引擎未启动：可以创建和编辑任务，但“立即运行”会返回 503。</div>
        )}
        {error !== '' && (
          <div className="error-note" role="alert">
            <span className="min-w-0 break-words">{error}</span>
            <Button variant="ghost" size="sm" onClick={() => { setError(''); }}><X />关闭</Button>
          </div>
        )}

        <div className="grid gap-4 lg:grid-cols-[minmax(0,0.95fr)_minmax(0,1.2fr)]">
          <section className="card-surface grid content-start gap-3 rounded-2xl p-3" aria-label="计划任务列表">
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="状态筛选">
              {(['active', 'paused', 'all'] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={statusFilter === value}
                  className={cn(
                    'h-7 rounded-lg px-2.5 text-[12px] shadow-[inset_0_0_0_1px_var(--line)]',
                    statusFilter === value ? 'bg-brand-soft text-fg' : 'bg-sunken text-fg-3 hover:text-fg',
                  )}
                  onClick={() => { setStatusFilter(value); }}
                >
                  {value === 'active' ? '启用中' : value === 'paused' ? '已暂停' : '全部'} {counts[value]}
                </button>
              ))}
              <span className="flex-1" />
              <label className="flex h-7 min-w-[170px] flex-1 items-center gap-1.5 rounded-lg bg-sunken px-2 shadow-[inset_0_0_0_1px_var(--line)] focus-within:shadow-[inset_0_0_0_1px_var(--brand)]">
                <Search size={12} className="shrink-0 text-fg-3" />
                <input
                  type="search"
                  aria-label="搜索计划任务"
                  className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-3"
                  placeholder="搜索名称或指令"
                  value={search}
                  onChange={(event) => { setSearch(event.target.value); }}
                />
              </label>
            </div>

            {rows.length === 0 ? (
              <div className="empty" role="status">
                <CalendarClock size={22} />
                <b>{search.trim() === '' ? '还没有计划任务' : '没有匹配的任务'}</b>
                {search.trim() === '' ? '新建一个，让 Agent 到点自己动手。' : '换个关键词或切换状态筛选。'}
                {search.trim() === '' && connected && (
                  <div className="mt-3"><Button variant="secondary" size="sm" onClick={startCreate}><Plus />新建任务</Button></div>
                )}
              </div>
            ) : (
              <ul className="m-0 grid list-none gap-1.5 p-0" aria-busy={loading}>
                {rows.map((record) => {
                  const status = taskStatus(record);
                  const nextRunAt = taskNextRunAt(record);
                  const nextRun = nextRunAt === '' ? undefined : nextRunParts(nextRunAt, now);
                  const reason = editorDisabledReason(record);
                  return (
                    <li key={record.id}>
                      <button
                        type="button"
                        aria-label={taskName(record)}
                        aria-expanded={selectedId === record.id}
                        className={cn(
                          'grid w-full gap-1 rounded-xl px-3 py-2.5 text-left shadow-[inset_0_0_0_1px_var(--line)] transition-colors',
                          selectedId === record.id ? 'bg-sunken' : 'bg-surface hover:bg-hover',
                        )}
                        onClick={() => { setSelectedId(record.id); setEditorDraft(null); setEditingId(''); setConfirmId(''); }}
                      >
                        <span className="flex items-center gap-2">
                          <CalendarClock size={14} className={cn('shrink-0', status === 'active' ? 'text-brand' : 'text-fg-3')} />
                          <b className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg">{taskName(record)}</b>
                          <span className={cn('shrink-0 rounded-full px-2 py-0.5 text-[10.5px]', STATUS_TONE[status])}>
                            {STATUS_TEXT[status]}
                          </span>
                        </span>
                        <span className="pl-6 text-[11.5px] text-fg-3">{formatScheduleFrequency(record, now)}</span>
                        {status === 'active' && nextRun !== undefined && (
                          <span className="pl-6 text-[11.5px] text-fg-3">
                            下次 <time dateTime={nextRunAt}>{nextRun.absolute}</time> <span>{nextRun.relative}</span>
                          </span>
                        )}
                        {reason !== undefined && <span className="pl-6 text-[10.5px] text-fg-3">只读：{reason}</span>}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {statusFilter === 'all' && (
              <div className="border-t border-line pt-3">
                <Button
                  variant="ghost"
                  size="sm"
                  disabled
                  title={CLEAR_ENDED_DISABLED_REASON}
                >
                  <Trash2 />清理已结束任务（不可用）
                </Button>
                <p className="m-0 mt-1 text-[11px] text-fg-3">{CLEAR_ENDED_DISABLED_REASON}</p>
              </div>
            )}
          </section>

          <aside className="card-surface min-w-0 rounded-2xl p-4" aria-label="计划任务详情或编辑器">
            {editorDraft !== null ? (
              <form noValidate className="grid gap-3" onSubmit={(event) => { void save(event); }}>
                <header className="flex items-center gap-2">
                  <h2 className="m-0 flex-1 text-[15px] font-semibold text-heading">
                    {editingId === '' ? '新建计划任务' : '编辑计划任务'}
                  </h2>
                  <Button variant="ghost" size="icon-sm" aria-label="关闭编辑器" disabled={saving} onClick={closeEditor}><X /></Button>
                </header>
                <TaskEditorFields
                  draft={editorDraft}
                  onChange={setEditorDraft}
                  disabled={saving || !connected}
                  now={now}
                />
                {formError !== '' && <p role="alert" className="m-0 text-[12px] text-danger">{formError}</p>}
                <div className="btns">
                  <Button type="submit" variant="primary" disabled={saving || !connected}>
                    {saving ? <LoaderCircle className="spin" /> : <CalendarClock />}
                    {saving ? '保存中…' : '保存'}
                  </Button>
                  <Button variant="ghost" disabled={saving} onClick={closeEditor}>取消</Button>
                </div>
              </form>
            ) : selected !== undefined ? (
              <div className="grid gap-3">
                <header className="flex items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <h2 className="m-0 truncate text-[16px] font-semibold text-heading">{taskName(selected)}</h2>
                    <p className="m-0 mt-1 text-[11.5px] text-fg-3">
                      {formatScheduleFrequency(selected, now)} · 任务 {selected.id}
                    </p>
                  </div>
                  <span className={cn('mt-0.5 shrink-0 rounded-full px-2 py-0.5 text-[10.5px]', STATUS_TONE[taskStatus(selected)])}>
                    {STATUS_TEXT[taskStatus(selected)]}
                  </span>
                  <Button variant="ghost" size="icon-sm" aria-label="关闭详情" onClick={() => { setSelectedId(''); }}><X /></Button>
                </header>

                <dl className="m-0 grid gap-1.5 text-[12px]">
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">下次运行</dt>
                    <dd className="m-0 text-fg-2">
                      {taskStatus(selected) === 'active' && taskNextRunAt(selected) !== ''
                        ? nextRunParts(taskNextRunAt(selected), now).absolute
                        : taskStatus(selected) === 'paused' ? '已暂停' : taskStatus(selected) === 'disabled' ? '已禁用' : '未排期'}
                    </dd>
                  </div>
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">上次运行</dt>
                    <dd className="m-0 text-fg-2">
                      {taskLastRunAt(selected) === ''
                        ? '尚未运行'
                        : `${formatScheduleRelative(taskLastRunAt(selected), now)}（${selected.last_status ?? selected.state?.last_status ?? '未知'}）`}
                    </dd>
                  </div>
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">目标会话</dt>
                    <dd className="m-0 break-all text-fg-2">{selected.payload.conversation_id || '每次执行新建会话'}</dd>
                  </div>
                  {selectedLastError !== '' && (
                    <div className="flex flex-wrap gap-x-2">
                      <dt className="text-fg-3">最近错误</dt>
                      <dd className="m-0 break-words text-danger">{selectedLastError}</dd>
                    </div>
                  )}
                </dl>

                <section className="grid gap-1" aria-label="任务指令">
                  <h3 className="m-0 text-[12px] font-medium text-fg">指令</h3>
                  <pre className="m-0 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-sunken p-2.5 text-[12px] leading-[1.6] text-fg-2">{taskPrompt(selected)}</pre>
                </section>

                <ScheduleTurnCard record={selected} now={now} />

                <div className="btns flex-wrap">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={busy || !connected || engineStarted === false}
                    title={engineStarted === false ? '自动化引擎未启动，立即运行会返回 503' : undefined}
                    onClick={() => { void runNow(selected); }}
                  >
                    {busyAction === `run:${selected.id}` ? <LoaderCircle className="spin" /> : <Play />}立即运行
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={busy || !connected}
                    onClick={() => { void togglePause(selected); }}
                  >
                    {busyAction === `pause:${selected.id}` ? <LoaderCircle className="spin" /> : taskStatus(selected) === 'active' ? <Pause /> : <Power />}
                    {taskStatus(selected) === 'active' ? '暂停' : taskStatus(selected) === 'paused' ? '恢复' : '启用'}
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={busy || !connected || editorDisabledReason(selected) !== undefined}
                    title={editorDisabledReason(selected)}
                    onClick={() => { startEdit(selected); }}
                  >
                    <Pencil />编辑
                  </Button>
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={busy || !connected}
                    onClick={() => { setConfirmId(selected.id); }}
                  >
                    <Trash2 />删除
                  </Button>
                </div>
                {editorDisabledReason(selected) !== undefined && (
                  <p className="m-0 text-[11.5px] text-fg-3">只读：{editorDisabledReason(selected)}</p>
                )}
                {confirmId === selected.id && (
                  <div className="grid gap-2 rounded-xl bg-danger-soft p-3 text-[12px] text-danger" role="alertdialog" aria-label="确认删除计划任务">
                    <p className="m-0">删除这个计划任务？历史会话会保留，任务本身不再执行。</p>
                    <div className="btns">
                      <Button variant="danger" size="sm" disabled={busy} onClick={() => { void remove(selected); }}>
                        {busyAction === `delete:${selected.id}` ? <LoaderCircle className="spin" /> : <Trash2 />}确认删除
                      </Button>
                      <Button variant="ghost" size="sm" disabled={busy} onClick={() => { setConfirmId(''); }}>取消</Button>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="empty" role="status">
                <CalendarClock size={22} />
                <b>选择一条计划任务</b>
                左侧列表点开可查看规则、运行历史摘要，或直接新建。
                <div className="mt-3"><Button variant="secondary" size="sm" disabled={!connected} onClick={startCreate}><Plus />新建任务</Button></div>
              </div>
            )}
          </aside>
        </div>
      </div>
    </div>
  );
}