import { localizeTable, t } from '../../services/i18n';
/** 计划任务管理页：列表、创建、编辑、暂停/恢复、立即运行与删除。 */
import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from 'react';
import {
  CalendarClock, LoaderCircle, Pause, Pencil, Play, Plus, Power, RefreshCw, Search, Trash2, X,
} from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { EditorDialog } from '../../ui/EditorDialog';
import { cn } from '../../ui/cn';
import { CLEAR_ENDED_DISABLED_REASON } from './clear-ended.ts';
import { sameDraft } from './editor-draft.ts';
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

/** 编辑中触发退出时的待确认动作：关闭编辑器，或在保存/放弃后切到另一条任务。 */
type PendingExit =
  | { readonly kind: 'close' }
  | { readonly kind: 'switch'; readonly record: AtlasScheduleRecord };

const STATUS_TEXT: Record<TaskStatus, string> = localizeTable({
  active: '启用中',
  paused: '已暂停',
  disabled: '已禁用',
});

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
    return t("事件/Webhook 触发没有时间规则，请在自动化页编辑。");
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
 * 创建/更新/删除分别对应 POST/PATCH/DELETE `/api/automations/{id}`。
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
  const [editorBaseline, setEditorBaseline] = useState<TaskEditorDraft | null>(null);
  const [pendingExit, setPendingExit] = useState<PendingExit | null>(null);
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

  const editorDirty = editorDraft !== null && editorBaseline !== null && !sameDraft(editorDraft, editorBaseline);

  const startCreate = (): void => {
    const draft = newTaskDraft(now);
    setEditorDraft(draft);
    setEditorBaseline(draft);
    setEditingId('');
    setFormError('');
    setConfirmId('');
    setSelectedId('');
    setPendingExit(null);
  };

  const startEdit = (record: AtlasScheduleRecord): void => {
    const draft = taskDraft(record, now);
    setEditorDraft(draft);
    setEditorBaseline(draft);
    setEditingId(record.id);
    setFormError('');
    setConfirmId('');
    setSelectedId(record.id);
    setPendingExit(null);
  };

  /** 无条件关闭编辑器；调用方负责处理未保存改动。 */
  const closeEditor = (): void => {
    setEditorDraft(null);
    setEditorBaseline(null);
    setEditingId('');
    setFormError('');
  };

  /** 关闭按钮：只有实际改动才询问；取消保留草稿。 */
  const requestCloseEditor = (): void => {
    if (saving) return;
    if (editorDirty) { setPendingExit({ kind: 'close' }); return; }
    closeEditor();
  };

  /** 点击其它任务：同样尊重未保存改动；取消后继续编辑原任务。 */
  const selectRecord = (record: AtlasScheduleRecord): void => {
    if (saving) return;
    if (editorDraft !== null && editingId === record.id) return;
    if (editorDirty) { setPendingExit({ kind: 'switch', record }); return; }
    closeEditor();
    setSelectedId(record.id);
    setConfirmId('');
  };

  const discardPendingExit = (): void => {
    const pending = pendingExit;
    setPendingExit(null);
    if (pending === null) return;
    closeEditor();
    if (pending.kind === 'switch') { setSelectedId(pending.record.id); setConfirmId(''); }
  };

  const savePendingExit = async (): Promise<void> => {
    const pending = pendingExit;
    if (pending === null) return;
    const saved = await persistDraft(false);
    if (!saved) { setPendingExit(null); return; }
    setPendingExit(null);
    if (pending.kind === 'switch') { setSelectedId(pending.record.id); setConfirmId(''); }
  };

  const triggerRun = async (id: string, announce = true): Promise<boolean> => {
    setBusyAction(`run:${id}`);
    try {
      await api<Record<string, unknown>>(
        apiBaseUrl, `/api/automations/${encodeURIComponent(id)}/run-now`, { method: 'POST' },
      );
      if (announce) onToast(t("已触发一次运行"));
      setError('');
      return true;
    } catch (exc) {
      setError(errorText(exc));
      return false;
    } finally {
      setBusyAction('');
    }
  };

  const runNow = async (record: AtlasScheduleRecord): Promise<void> => {
    await triggerRun(record.id);
    await refresh();
  };

  /**
   * 保存编辑器草稿。返回是否保存成功；保存失败时保留编辑器并把错误写入 formError。
   * runAfter=true 时只有保存成功才触发运行；保存失败不会执行。
   */
  const persistDraft = async (runAfter = false): Promise<boolean> => {
    if (editorDraft === null || saving || !connected) return false;
    const name = editorDraft.name.trim();
    const prompt = editorDraft.prompt.trim();
    if (name === '') { setFormError('请填写名称。'); return false; }
    if (name.length > 120) { setFormError('名称不能超过 120 个字符。'); return false; }
    if (prompt === '') { setFormError('请填写指令。'); return false; }
    const issue = timingIssue(editorDraft);
    if (issue !== undefined) { setFormError(issue); return false; }
    const trigger = triggerFromDraft(editorDraft);
    setSaving(true);
    setFormError('');
    try {
      let savedId = editingId;
      let created = false;
      if (editingId !== '') {
        const original = records.find((record) => record.id === editingId);
        if (original === undefined) throw new Error(t("任务已不存在，请刷新后重试。"));
        const seeded = taskDraft(original, now);
        const patch: Record<string, unknown> = {};
        if (name !== taskName(original)) patch.name = name;
        const messageChanged = prompt !== taskPrompt(original).trim();
        const conversation = editorDraft.conversationId;
        const conversationChanged = conversation !== (original.payload.conversation_id ?? '');
        if (messageChanged || conversationChanged) {
          patch.payload = Object.assign({ kind: 'agent_turn' },
            messageChanged ? { message: prompt } : {},
            conversationChanged ? { conversation_id: conversation } : {});
        }
        if (!sameTrigger(trigger, triggerFromDraft(seeded))) patch.trigger = trigger;
        if (Object.keys(patch).length === 0) {
          closeEditor();
          if (runAfter) {
            const started = await triggerRun(editingId, false);
            await refresh();
            onToast(started ? t("没有改动，已触发一次运行") : t("没有改动"));
            return true;
          }
          onToast(t("没有改动"));
          return true;
        }
        const body = await api<{ automation: AtlasScheduleRecord }>(
          apiBaseUrl, `/api/automations/${encodeURIComponent(editingId)}`, { method: 'PATCH', json: patch },
        );
        savedId = body.automation?.id ?? editingId;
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
        savedId = body.automation?.id ?? '';
        created = true;
      }
      closeEditor();
      await refresh();
      if (savedId !== '') setSelectedId(savedId);
      if (runAfter && savedId !== '') {
        const started = await triggerRun(savedId, false);
        await refresh();
        onToast(started ? t("已保存并触发一次运行") : t("已保存，但触发运行失败。"));
      } else {
        onToast(created ? t("已创建计划任务") : t("已保存计划任务"));
      }
      return true;
    } catch (exc) {
      setFormError(errorText(exc));
      return false;
    } finally {
      setSaving(false);
    }
  };

  const save = async (event: FormEvent): Promise<void> => {
    event.preventDefault();
    await persistDraft(false);
  };

  /** 保存并立即运行：保存失败时不触发执行，编辑器保持打开。 */
  const saveAndRun = async (): Promise<void> => {
    await persistDraft(true);
  };

  const togglePause = async (record: AtlasScheduleRecord): Promise<void> => {
    const status = taskStatus(record);
    setBusyAction(`pause:${record.id}`);
    try {
      if (status === 'disabled') {
        await api(apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}`, {
          method: 'PATCH', json: { enabled: true },
        });
        onToast(t("已启用"));
      } else {
        await api(apiBaseUrl, `/api/automations/${encodeURIComponent(record.id)}/${status === 'paused' ? 'resume' : 'pause'}`, { method: 'POST' });
        onToast(status === 'paused' ? t("已恢复") : t("已暂停"));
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
      onToast(t("已删除计划任务"));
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
            <h1>{t(`计划任务`)}</h1>
            <p className="tabular-nums">{t(`
 按时间安排 Agent 执行任务，查看最近的运行结果。
 ${maxAutomations !== undefined && t(` 当前 ${records.length} / ${maxAutomations}。`)}
 `)}</p>
          </div>
          <div className="btns">
            <Button variant="ghost" aria-label={t("刷新计划任务")} disabled={!connected || loading} onClick={() => { void refresh(); }}>
              {loading ? <LoaderCircle className="spin" /> : <RefreshCw />}{t("刷新")}
            </Button>
            <Button
              variant={editorDraft !== null ? 'secondary' : 'primary'}
              disabled={!connected || atLimit}
              title={atLimit ? `已达到自动化上限 ${maxAutomations}` : undefined}
              onClick={startCreate}
            >
              <Plus />{t("新建任务")}
            </Button>
          </div>
        </header>

        {!connected && <div className="note" role="status">{t(`后端未连接：计划任务列表与操作暂不可用。`)}</div>}
        {connected && engineStarted === false && (
          <div className="note" role="status">{t(`自动化引擎未启动：可以创建和编辑任务，但“立即运行”会返回 503。`)}</div>
        )}
        {error !== '' && (
          <div className="error-note" role="alert">
            <span className="min-w-0 break-words">{error}</span>
            <Button variant="ghost" onClick={() => { setError(''); }}><X />{t("关闭")}</Button>
          </div>
        )}

        {editorDraft && <EditorDialog
          title={editingId ? '编辑计划任务' : '新建计划任务'}
          description={t("填写要执行的指令，并设定首次运行及重复规则。")}
          onClose={requestCloseEditor} onSubmit={(event) => void save(event)}
          submitLabel={editingId ? '保存更改' : '创建任务'}
          busy={saving} disabled={!connected} error={formError}
          secondaryAction={{ label: t("保存并运行"), onClick: () => { void saveAndRun(); }, disabled: !connected, title: t("保存成功后立即触发一次运行") }}
        >
          <TaskEditorFields draft={editorDraft} onChange={setEditorDraft} now={now} />
        </EditorDialog>}

        <div className="page-split schedule-split">
          <section className="grid content-start overflow-hidden rounded-2xl bg-card ring-1 ring-line" aria-label={t("计划任务列表")}>
            <div className="flex flex-wrap items-center gap-1.5 border-b border-line px-3 py-2.5" role="group" aria-label={t("状态筛选")}>
              {(['active', 'paused', 'all'] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  aria-pressed={statusFilter === value}
                  className={cn(
                    'h-7 rounded-full px-2.5 text-[12px] tabular-nums pressable ring-1 ring-line',
                    statusFilter === value ? 'bg-selected font-medium text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg',
                  )}
                  onClick={() => { setStatusFilter(value); }}
                >
                  {value === 'active' ? t("启用中") : value === 'paused' ? t("已暂停") : t("全部")} {counts[value]}
                </button>
              ))}
              <span className="flex-1" />
              <label className="flex h-8 min-w-[min(170px,100%)] flex-1 items-center gap-1.5 rounded-lg bg-sunken px-2 ring-1 ring-line focus-within:ring-brand">
                <Search size={12} className="shrink-0 text-fg-3" />
                <input
                  type="search"
                  aria-label={t("搜索计划任务")}
                  className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-3"
                  placeholder={t("搜索名称或指令")}
                  value={search}
                  onChange={(event) => { setSearch(event.target.value); }}
                />
              </label>
            </div>

            {rows.length === 0 ? (
              <div className="empty" role="status">
                <CalendarClock size={22} />
                <b>{search.trim() === '' ? t("还没有计划任务") : t("没有匹配的任务")}</b>
                {search.trim() === '' ? t("新建一个，让 Agent 到点自己动手。") : t("换个关键词或切换状态筛选。")}
                {search.trim() === '' && connected && (
                  <div className="mt-3"><Button variant="secondary" onClick={startCreate}><Plus />{t("新建任务")}</Button></div>
                )}
              </div>
            ) : (
              <ul className="m-0 grid list-none p-0" aria-busy={loading}>
                {rows.map((record) => {
                  const status = taskStatus(record);
                  const nextRunAt = taskNextRunAt(record);
                  const nextRun = nextRunAt === '' ? undefined : nextRunParts(nextRunAt, now);
                  const reason = editorDisabledReason(record);
                  return (
                    <li key={record.id} className="border-b border-line last:border-0">
                      <button
                        type="button"
                        aria-label={taskName(record)}
                        aria-expanded={selectedId === record.id}
                        className={cn(
                          'grid w-full gap-1 px-4 py-2.5 text-left transition-[background-color,color] duration-150 ease-[var(--ease-out)]',
                          selectedId === record.id ? 'bg-selected' : 'hover:bg-hover',
                        )}
                        onClick={() => { selectRecord(record); }}
                      >
                        <span className="flex items-center gap-2">
                          <CalendarClock size={14} className={cn('shrink-0', status === 'active' ? 'text-brand' : 'text-fg-3')} />
                          <b className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={taskName(record)}>{taskName(record)}</b>
                          <span className={cn('shrink-0 rounded-full px-2 py-0.5 text-[10.5px]', STATUS_TONE[status])}>
                            {STATUS_TEXT[status]}
                          </span>
                        </span>
                        <span className="pl-6 text-[11.5px] tabular-nums text-fg-3">{formatScheduleFrequency(record, now)}</span>
                        {status === 'active' && nextRun !== undefined && (
                          <span className="pl-6 text-[11.5px] tabular-nums text-fg-3">
                            {t("下次")} <time dateTime={nextRunAt}>{nextRun.absolute}</time> <span>{nextRun.relative}</span>
                          </span>
                        )}
                        {reason !== undefined && <span className="pl-6 text-[10.5px] text-fg-3">{t(`只读：${reason}`)}</span>}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {statusFilter === 'all' && (
              <div className="border-t border-line px-3 py-3">
                <Button
                  variant="ghost"
                  disabled
                  title={CLEAR_ENDED_DISABLED_REASON}
                >
                  <Trash2 />{t("清理已结束任务（不可用）")}
                </Button>
                <p className="m-0 mt-1 text-[11px] text-fg-3">{CLEAR_ENDED_DISABLED_REASON}</p>
              </div>
            )}
          </section>

          <aside className="min-w-0 rounded-2xl bg-card p-4 ring-1 ring-line" aria-label={t("计划任务详情或编辑器")}>
            {selected !== undefined ? (
              <div className="grid gap-3">
                <header className="flex items-start gap-2">
                  <div className="min-w-0 flex-1">
                    <h2 className="m-0 truncate text-[16px] font-semibold text-heading">{taskName(selected)}</h2>
                    <p className="m-0 mt-1 text-[11.5px] text-fg-3">
                      <span className="tabular-nums">{formatScheduleFrequency(selected, now)}</span> {t("· 任务")} <span className="font-mono">{selected.id}</span>
                    </p>
                  </div>
                  <span className={cn('mt-0.5 shrink-0 rounded-full px-2 py-0.5 text-[10.5px]', STATUS_TONE[taskStatus(selected)])}>
                    {STATUS_TEXT[taskStatus(selected)]}
                  </span>
                  <Button variant="ghost" size="icon" aria-label={t("关闭详情")} onClick={() => { setSelectedId(''); }}><X /></Button>
                </header>

                <dl className="m-0 grid gap-1.5 text-[12px]">
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">{t(`下次运行`)}</dt>
                    <dd className="m-0 tabular-nums text-fg-2">
                      {taskStatus(selected) === 'active' && taskNextRunAt(selected) !== ''
                        ? nextRunParts(taskNextRunAt(selected), now).absolute
                        : taskStatus(selected) === 'paused' ? t("已暂停") : taskStatus(selected) === 'disabled' ? t("已禁用") : t("未排期")}
                    </dd>
                  </div>
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">{t(`上次运行`)}</dt>
                    <dd className="m-0 tabular-nums text-fg-2">
                      {taskLastRunAt(selected) === ''
                        ? t("尚未运行")
                        : `${formatScheduleRelative(taskLastRunAt(selected), now)}（${selected.last_status ?? selected.state?.last_status ?? t("未知")}）`}
                    </dd>
                  </div>
                  <div className="flex flex-wrap gap-x-2">
                    <dt className="text-fg-3">{t(`目标会话`)}</dt>
                    <dd className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-2">{selected.payload.conversation_id || t("每次执行新建会话")}</dd>
                  </div>
                  {selectedLastError !== '' && (
                    <div className="flex flex-wrap gap-x-2">
                      <dt className="text-fg-3">{t(`最近错误`)}</dt>
                      <dd className="m-0 break-words text-danger">{selectedLastError}</dd>
                    </div>
                  )}
                </dl>

                <section className="grid gap-1" aria-label={t("任务指令")}>
                  <h3 className="m-0 text-[12px] font-medium text-fg">{t(`指令`)}</h3>
                  <pre className="m-0 max-h-40 overflow-auto scroll-contain whitespace-pre-wrap break-words rounded-lg bg-sunken p-2.5 text-[12px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{taskPrompt(selected)}</pre>
                </section>

                <ScheduleTurnCard record={selected} now={now} />

                <div className="btns flex-wrap">
                  <Button
                    variant="secondary"
                    disabled={busy || !connected || engineStarted === false}
                    title={engineStarted === false ? '自动化引擎未启动，立即运行会返回 503' : undefined}
                    onClick={() => { void runNow(selected); }}
                  >
                    {busyAction === `run:${selected.id}` ? <LoaderCircle className="spin" /> : <Play />}{t("立即运行")}
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={busy || !connected}
                    onClick={() => { void togglePause(selected); }}
                  >
                    {busyAction === `pause:${selected.id}` ? <LoaderCircle className="spin" /> : taskStatus(selected) === 'active' ? <Pause /> : <Power />}
                    {taskStatus(selected) === 'active' ? t("暂停") : taskStatus(selected) === 'paused' ? t("恢复") : t("启用")}
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={busy || !connected || editorDisabledReason(selected) !== undefined}
                    title={editorDisabledReason(selected)}
                    onClick={() => { startEdit(selected); }}
                  >
                    <Pencil />{t("编辑")}
                  </Button>
                  <Button
                    variant="danger"
                    disabled={busy || !connected}
                    onClick={() => { setConfirmId(selected.id); }}
                  >
                    <Trash2 />{t("删除")}
                  </Button>
                </div>
                {editorDisabledReason(selected) !== undefined && (
                  <p className="m-0 text-[11.5px] text-fg-3">{t(`只读：${editorDisabledReason(selected)}`)}</p>
                )}
                {confirmId === selected.id && (
                  <div className="grid gap-2 rounded-xl bg-danger-soft p-3 text-[12px] text-danger" role="alertdialog" aria-label={t("确认删除计划任务")}>
                    <p className="m-0">{t(`删除这个计划任务？历史会话会保留，任务本身不再执行。`)}</p>
                    <div className="btns">
                      <Button variant="danger" disabled={busy} onClick={() => { void remove(selected); }}>
                        {busyAction === `delete:${selected.id}` ? <LoaderCircle className="spin" /> : <Trash2 />}{t("确认删除")}
                      </Button>
                      <Button variant="ghost" disabled={busy} onClick={() => { setConfirmId(''); }}>{t(`取消`)}</Button>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="empty" role="status">
                <CalendarClock size={22} />
                <b>{t(`选择一条计划任务`)}</b>
                {t("左侧列表点开可查看规则、运行历史摘要，或直接新建。")}
                <div className="mt-3"><Button variant="secondary" disabled={!connected} onClick={startCreate}><Plus />{t("新建任务")}</Button></div>
              </div>
            )}
          </aside>
        </div>
      </div>
      {pendingExit !== null && (
        <div role="dialog" aria-modal="true" aria-label={t("未保存的改动")} className="fixed inset-0 z-[60] grid place-items-center bg-black/40 p-4">
          <section className="grid w-full max-w-md gap-3 rounded-2xl bg-card p-5 ring-1 ring-line">
            <h2 className="m-0 text-[16px] font-semibold text-heading">{t("未保存的改动")}</h2>
            <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">
              {pendingExit.kind === 'switch'
                ? t(`当前编辑内容有未保存的改动。保存后再切换到「${taskName(pendingExit.record)}」？`)
                : t("当前编辑内容有未保存的改动。要先保存吗？")}
            </p>
            <div className="flex flex-wrap justify-end gap-2">
              <Button variant="ghost" disabled={saving} onClick={() => { setPendingExit(null); }}>{t("取消")}</Button>
              <Button variant="danger" disabled={saving} onClick={discardPendingExit}>{t("放弃修改")}</Button>
              <Button variant="primary" disabled={saving || !connected} onClick={() => { void savePendingExit(); }}>
                {saving ? <LoaderCircle className="spin" /> : null}{t("保存")}
              </Button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}