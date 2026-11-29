import { localizeTable, t } from '../services/i18n';
import { FormEvent, useCallback, useEffect, useMemo, useState } from 'react';
import { Dialog } from '../ui/Dialog';
import { EditorDialog } from '../ui/EditorDialog';
import {
  CalendarClock, CheckCheck, ChevronLeft, ChevronRight, Copy, FileCog, Globe, HeartPulse, Inbox, LoaderCircle, Pause, Play, Plus, Power,
  RefreshCw, Repeat, Timer, Trash2, Upload, X,
} from 'lucide-react';
import { useAtlasStore } from '../store/useAtlasStore';
import { relativeTime } from '../services/api';
import type { AutomationDeleteImpact, AutomationInboxRun, AutomationRecord } from '../services/persistentApi';
import { automationsApi } from '../services/persistentApi';
import GoalsPanel from './GoalsPanel';
import DateTimePicker from '../components/DateTimePicker';
import { IdleTasksSection } from '../components/settings/BackgroundTasksPanel';
import { describeAutomation, describeTrigger } from './automations/describe';
import { AUTOMATION_TEMPLATES, AUTOMATION_TEMPLATE_CATALOG_VERSION, materializeAutomationTemplate } from './automations/templateCatalog';
import { RUN_STATUS, RunHistoryList } from './automations/RunHistoryList';
import StandingOrdersPanel from './StandingOrdersPanel';
import { PageState } from '../ui/PageState';

const TRIGGER_KINDS = localizeTable([
  ['cron', '定时（cron）'], ['interval', '固定间隔'], ['date', '某时刻一次'], ['event', '文件变化'], ['webhook', 'Webhook'],
] as const);
const BACKEND_DOWN = '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。';
const requestErrorText = (error: string) => error === 'Failed to fetch' ? BACKEND_DOWN : `读取失败：${error}`;

interface CreateForm {
  name: string; owner: string; kind: 'cron' | 'interval' | 'date' | 'event' | 'webhook';
  cron: string; everyHours: string; at: string; path: string; glob: string;
  message: string; agent: string; script: string; deliver: 'none' | 'channel'; channel: string; target: string; catchup: boolean;
  model: string; reasoningEffort: string;
  executionMode: 'local' | 'worktree'; baseDirectory: string; cleanupPolicy: 'keep' | 'remove_after_run';
  targetTaskId: string; maxRuns: string; endAt: string;
}
const EMPTY_FORM: CreateForm = {
  name: '', owner: '', kind: 'cron', cron: '0 9 * * *', everyHours: '4', at: '', path: '', glob: '',
  message: '', agent: '', model: '', reasoningEffort: '', script: '', deliver: 'none', channel: 'telegram', target: '', catchup: false,
  executionMode: 'local', baseDirectory: '', cleanupPolicy: 'keep',
  targetTaskId: '', maxRuns: '', endAt: '',
};

/** 持续目标仍长在旧调度形状上（/api/goals），这里保留它们的人话渲染。 */
interface LegacyTriggerShape { trigger_type: string; trigger_args?: Record<string, unknown> }
const WEEKDAYS = localizeTable(['一', '二', '三', '四', '五', '六', '日']);
const CRON_DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
const EVENTS: Record<string, string> = localizeTable({ 'run.completed': '有任务完成时', 'run.failed': '有任务失败时', 'file.changed': '文件夹里的文件变了' });
const pad = (value: unknown) => String(value ?? 0).padStart(2, '0');
export function describeSchedule(task: LegacyTriggerShape): string {
  const args = task.trigger_args ?? {};
  if (task.trigger_type === 'interval') {
    if (args.days) return t(`每 ${args.days} 天`);
    if (args.hours) return t(`每 ${args.hours} 小时`);
    if (args.minutes) return t(`每 ${args.minutes} 分钟`);
    return t("按固定间隔");
  }
  if (task.trigger_type === 'cron') {
    const time = args.hour !== undefined ? `${pad(args.hour)}:${pad(args.minute)}` : '';
    const day = typeof args.day_of_week === 'string' ? args.day_of_week : '';
    const index = CRON_DAYS.indexOf(day);
    if (index >= 0) return `每周${WEEKDAYS[index]} ${time}`.trim();
    return time ? `每天 ${time}` : '按计划';
  }
  if (task.trigger_type === 'date') return args.run_date ? `${new Date(String(args.run_date)).toLocaleString()} 执行一次` : '执行一次';
  if (task.trigger_type === 'event') return EVENTS[String(args.event)] ?? String(args.event ?? '事件');
  return task.trigger_type;
}

/**
 * 自动化：产品状态在 /api/automations（W4）。旧 /api/schedules 的一次性导入入口保留。
 * payload.kind=heartbeat 的条目是心跳的投影，只读（编辑心跳请去 Agent 的 Heartbeat 页）。
 */
export default function AutomationPage({ apiBaseUrl, connected, onToast, onOpenConversation }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; onOpenConversation: (id: string) => void }) {
  const automations = useAtlasStore((state) => state.automations);
  const maxAutomationCount = useAtlasStore((state) => state.maxAutomationCount);
  const engineStarted = useAtlasStore((state) => state.automationsEngineStarted);
  const loading = useAtlasStore((state) => state.automationsLoading);
  const error = useAtlasStore((state) => state.automationsError);
  const loadAutomations = useAtlasStore((state) => state.loadAutomations);
  const createAutomation = useAtlasStore((state) => state.createAutomation);
  const runAutomationNow = useAtlasStore((state) => state.runAutomationNow);
  const pauseAutomation = useAtlasStore((state) => state.pauseAutomation);
  const resumeAutomation = useAtlasStore((state) => state.resumeAutomation);
  const loadAutomationRuns = useAtlasStore((state) => state.loadAutomationRuns);
  const importLegacyAutomations = useAtlasStore((state) => state.importLegacyAutomations);
  const migrationReport = useAtlasStore((state) => state.migrationReport);
  const agents = useAtlasStore((state) => state.agents);
  const models = useAtlasStore((state) => state.models) as Array<{ id: string; name?: string; supports_reasoning_effort?: boolean; reasoning_efforts?: string[] }>;
  const defaultModel = useAtlasStore((state) => state.model);
  const loadAgents = useAtlasStore((state) => state.loadAgents);
  const runs = useAtlasStore((state) => state.automationRuns);

  const [tab, setTab] = useState<'tasks' | 'idle' | 'goals' | 'standing' | 'inbox'>('tasks');
  const [inboxRuns, setInboxRuns] = useState<AutomationInboxRun[]>([]);
  const [inboxTotal, setInboxTotal] = useState(0);
  const [inboxUnread, setInboxUnread] = useState(0);
  const [inboxOffset, setInboxOffset] = useState(0);
  const [inboxStatus, setInboxStatus] = useState('all');
  const [inboxSource, setInboxSource] = useState('all');
  const [inboxLoading, setInboxLoading] = useState(false);
  const [selected, setSelected] = useState('');
  const [creating, setCreating] = useState(false);
  const [editorError, setEditorError] = useState('');
  const [templateChoiceOpen, setTemplateChoiceOpen] = useState(false);
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'paused'>('all');
  const [selectedTemplateId, setSelectedTemplateId] = useState('');
  const [templateParameters, setTemplateParameters] = useState<Record<string, string>>({});
  const [form, setForm] = useState<CreateForm>(EMPTY_FORM);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleteImpact, setDeleteImpact] = useState<AutomationDeleteImpact | null>(null);
  const [deleteConversationPolicy, setDeleteConversationPolicy] = useState<'archive' | 'keep'>('archive');
  const [busy, setBusy] = useState(false);
  const [importing, setImporting] = useState(false);
  const [editingId, setEditingId] = useState('');
  const [webhookCredential, setWebhookCredential] = useState<{ id: string; secret: string; url: string } | null>(null);
  const [emergency, setEmergency] = useState<{ paused: boolean; affected?: Array<{ id: string; name?: string; cancelled?: number; error?: string }> }>({ paused: false });
  const [emergencyBusy, setEmergencyBusy] = useState(false);

  const refresh = useCallback(() => { void loadAutomations(); }, [loadAutomations]);
  useEffect(() => { refresh(); void loadAgents(); void automationsApi.emergencyStatus(apiBaseUrl).then(setEmergency).catch(() => undefined); }, [refresh, loadAgents, apiBaseUrl]);
  useEffect(() => setConfirmDelete(false), [selected]);
  const refreshInbox = useCallback(async (offset = inboxOffset) => {
    if (!connected) return;
    setInboxLoading(true);
    try {
      const result = await automationsApi.inbox(apiBaseUrl, { limit: 25, offset, status: inboxStatus, source: inboxSource });
      setInboxRuns(result.runs); setInboxTotal(result.total); setInboxUnread(result.unread); setInboxOffset(offset);
      const unseen = result.runs.filter((run) => !run.read_at).map((run) => run.run_key);
      if (unseen.length) {
        const marked = await automationsApi.markInboxRead(apiBaseUrl, unseen);
        setInboxUnread(marked.unread);
        window.dispatchEvent(new Event('atlas:automation-inbox-unread-changed'));
        setInboxRuns((runs) => runs.map((run) => unseen.includes(run.run_key) ? Object.assign({}, run, { read_at: new Date().toISOString() }) : run));
      }
    } catch (error) { onToast(t(`读取自动化收件箱失败：${error instanceof Error ? error.message : String(error)}`)); }
    finally { setInboxLoading(false); }
  }, [apiBaseUrl, connected, inboxOffset, inboxStatus, inboxSource, onToast]);
  useEffect(() => { if (tab === 'inbox') void refreshInbox(0); }, [tab, inboxStatus, inboxSource, apiBaseUrl, connected]);
  const markAllInboxRead = async () => {
    try {
      const result = await automationsApi.markInboxRead(apiBaseUrl);
      setInboxUnread(result.unread); setInboxRuns((current) => current.map((run) => Object.assign({}, run, { read_at: run.read_at || new Date().toISOString() })));
      window.dispatchEvent(new Event('atlas:automation-inbox-unread-changed'));
    } catch (error) { onToast(t(`标记收件箱已读失败：${error instanceof Error ? error.message : String(error)}`)); }
  };
  useEffect(() => {
    if (selected || !automations.length) return;
    setSelected(automations[0].id);
  }, [automations, selected]);
  // 引擎没接线时 run-now/runs 都是 503，只刷列表。
  const current = automations.find((item) => item.id === selected);
  const visibleAutomations = automations.filter((item) => {
    const paused = !item.enabled || Boolean(item.paused_reason);
    return statusFilter === 'all' || (statusFilter === 'paused' ? paused : !paused);
  });
  const atAutomationLimit = automations.length >= maxAutomationCount;
  useEffect(() => {
    if (!current || !engineStarted) return;
    void loadAutomationRuns(current.id);
  }, [current?.id, current?.last_run_at, engineStarted, loadAutomationRuns]);

  const agentsById = useMemo(() => new Map(agents.map((agent) => [agent.id, agent])), [agents]);
  const executingAgentId = form.agent || form.owner;
  const effectiveModelId = form.model || (executingAgentId ? agentsById.get(executingAgentId)?.model ?? '' : defaultModel);
  const selectedModel = models.find((model) => model.id === effectiveModelId);
  const supportedEfforts = selectedModel?.supports_reasoning_effort
    ? (selectedModel.reasoning_efforts?.length ? selectedModel.reasoning_efforts : ['minimal', 'low', 'medium', 'high']) : [];
  const editable = (item: AutomationRecord) => item.payload?.kind !== 'heartbeat';
  const selectedTemplate = AUTOMATION_TEMPLATES.find((item) => item.id === selectedTemplateId);
  const startCreate = () => { setEditorError(''); setEditingId(''); setSelectedTemplateId(''); setTemplateParameters({}); setTemplateChoiceOpen(true); setCreating(true); };
  const closeEditor = () => {
    if (busy) return;
    setCreating(false);
    setEditingId('');
    setTemplateChoiceOpen(false);
    setEditorError('');
  };
  const patchForm = (patch: Partial<CreateForm>) => setForm((current) => Object.assign({}, current, patch));
  const chooseTemplate = (templateId: string) => {
    const template = AUTOMATION_TEMPLATES.find((item) => item.id === templateId);
    const parameters = Object.fromEntries((template?.parameters ?? []).map((item) => [item.key, item.defaultValue]));
    setSelectedTemplateId(template?.id ?? '');
    setTemplateParameters(parameters);
    setForm(template ? Object.assign({}, EMPTY_FORM, {
      name: template.name, kind: template.trigger.kind,
      cron: template.trigger.cron ?? EMPTY_FORM.cron,
      everyHours: template.trigger.everyHours ?? EMPTY_FORM.everyHours,
      path: template.trigger.path ?? '', glob: template.trigger.glob ?? '',
      message: materializeAutomationTemplate(template, parameters),
    }) : Object.assign({}, EMPTY_FORM));
    setTemplateChoiceOpen(false);
  };
  const updateTemplateParameter = (key: string, value: string) => {
    const next = Object.assign({}, templateParameters, { [key]: value });
    setTemplateParameters(next);
    if (selectedTemplate) setForm((current) => {
      const patch: Partial<CreateForm> = { message: materializeAutomationTemplate(selectedTemplate, next) };
      if (selectedTemplate.trigger.kind === 'event' && key === 'folder') patch.path = value;
      return Object.assign({}, current, patch);
    });
  };

  const act = async (task: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await task();
      onToast(useAtlasStore.getState().automationsError || done);
    } catch (cause) { onToast(cause instanceof Error ? cause.message : String(cause)); }
    finally { setBusy(false); }
  };

  const inspectDelete = async (id: string) => {
    setBusy(true);
    try { setDeleteImpact(await automationsApi.deleteImpact(apiBaseUrl, id)); setDeleteConversationPolicy('archive'); }
    catch (cause) { onToast(t(`读取关联会话失败：${cause instanceof Error ? cause.message : String(cause)}`)); }
    finally { setBusy(false); }
  };
  const confirmDeleteAutomation = async () => {
    if (!deleteImpact) return;
    setBusy(true);
    try {
      const result = await automationsApi.remove(apiBaseUrl, deleteImpact.automation_id, deleteConversationPolicy);
      await loadAutomations(); setSelected(''); setConfirmDelete(false); setDeleteImpact(null);
      onToast(t(`已删除自动化；关联会话已归档 ${result.archived.length} 个，保留 ${result.retained.length} 个。`));
    } catch (cause) { onToast(t(`删除自动化失败：${cause instanceof Error ? cause.message : String(cause)}`)); }
    finally { setBusy(false); }
  };

  const create = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || !connected) return;
    setEditorError('');
    if (!form.script.trim() && !form.message.trim()) {
      setEditorError('请输入要执行的任务内容，或填写脚本。');
      return;
    }
    if (form.kind === 'cron' && !form.cron.trim()) {
      setEditorError('请输入 cron 表达式。');
      return;
    }
    const payload = {
      name: form.name.trim() || form.message.trim().slice(0, 24) || '新自动化',
      owner_agent_id: form.owner,
      target_task_id: form.targetTaskId.trim(),
      max_runs: Math.max(0, Number(form.maxRuns) || 0),
      end_at: form.endAt,
      schedule_edited_by_user: Boolean(editingId),
      trigger: form.kind === 'cron'
        ? { kind: 'cron', cron_expr: form.cron.trim() }
        : form.kind === 'interval'
          ? { kind: 'interval', every_seconds: Math.max(60, (Number(form.everyHours) || 1) * 3600) }
          : form.kind === 'date'
            ? { kind: 'date', at: form.at }
            : form.kind === 'event'
              ? Object.assign({ kind: 'event', event_path: form.path.trim() }, form.glob.trim() ? { event_glob: form.glob.trim() } : {})
              : { kind: 'webhook' },
      payload: form.script.trim()
        ? { kind: 'script', script: form.script, timeout_seconds: 120 }
        : { kind: 'agent_turn', message: form.message.trim(), agent_id: form.agent || form.owner,
          model: form.model, reasoning_effort: form.reasoningEffort,
          execution_mode: form.executionMode, base_directory: form.baseDirectory.trim(), cleanup_policy: form.cleanupPolicy },
      delivery: form.deliver === 'channel' ? { mode: 'channel', channel: form.channel, target: form.target.trim() } : { mode: 'none' },
      policy: { missed_run: form.catchup ? 'catchup' : 'skip' },
    };
    setBusy(true);
    try {
      const existingId = editingId;
      const saved = existingId
        ? await useAtlasStore.getState().patchAutomation(existingId, payload)
        : await createAutomation(payload);
      if (!saved) throw new Error(useAtlasStore.getState().automationsError || t("暂时无法保存，请重试。"));
      onToast(editingId ? t("已保存自动化") : t("已创建自动化"));
      setCreating(false);
      setEditingId('');
      setSelected(typeof saved === 'object' ? saved.id : existingId);
      setForm(EMPTY_FORM);
    } catch (cause) {
      setEditorError(cause instanceof Error ? cause.message : String(cause));
    } finally { setBusy(false); }
  };

  const doImport = async () => {
    setImporting(true);
    const report = await importLegacyAutomations();
    setImporting(false);
    onToast(report ? t(`导入完成：${report.imported_count} 条成功，${report.skipped_count} 条跳过`) : t("导入失败"));
  };

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div><h1>{t(`自动化`)}</h1><p>{t(`让 Atlas 按时、或者在某件事发生时替你做事。心跳和定时任务都在这里。`)}</p></div>
      {tab === 'tasks' && <div className="btns">
        <button className={`btn h-8 ${emergency.paused ? '' : 'danger'}`} disabled={!connected || emergencyBusy} aria-label={emergency.paused ? '恢复全局自动化' : '紧急暂停：停止所有自动化和正在运行的任务'} title={t("紧急暂停：停止所有自动化、正在运行的对话任务、子 Agent、后台进程和浏览器会话；恢复只重新启用暂停前启用的自动化")}
          onClick={() => { setEmergencyBusy(true); void (emergency.paused ? automationsApi.emergencyResume(apiBaseUrl) : automationsApi.emergencyPause(apiBaseUrl)).then((result) => {
            setEmergency({ paused: result.paused, affected: 'affected' in result ? result.affected : emergency.affected });
            const activity = (result as { activity?: { stopped: Array<{ id: string; name?: string }>; failed: Array<{ id: string; name?: string; reason?: string }> } }).activity;
            onToast(result.paused ? t(`全局暂停完成：${result.affected?.length ?? 0} 项自动化已处理；停止 ${activity?.stopped.length ?? 0} 项正在运行的任务（对话/子 Agent/后台进程/浏览器）${activity?.failed.length ? `，${activity.failed.length} 项停止失败：${activity.failed.map((item) => `${item.name ?? item.id}（${item.reason ?? t('未知原因')}）`).join('；')}` : ''}`) : t(`已恢复 ${result.resumed?.length ?? 0} 项此前启用的自动化${result.failures?.length ? `；${result.failures.length} 项失败` : ''}`));
            refresh();
          }).catch((error) => onToast(t(`全局控制失败：${error instanceof Error ? error.message : String(error)}`))).finally(() => setEmergencyBusy(false)); }}>
          {emergencyBusy ? <LoaderCircle size={15} className="spin" /> : emergency.paused ? <Play size={15} /> : <Pause size={15} />}{emergency.paused ? t("恢复全部") : t("紧急暂停全部")}
        </button>
        <select aria-label={t("按状态筛选自动化")} value={statusFilter} onChange={(event) => setStatusFilter(event.target.value as 'all' | 'active' | 'paused')} className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg ring-1 ring-line outline-none">
          <option value="all">{t("全部状态")}</option><option value="active">{t("启用中")}</option><option value="paused">{t("已暂停")}</option>
        </select>
        <button className="btn ghost h-8" onClick={() => void refresh()} disabled={loading} aria-label={t("刷新自动化")}>{loading ? <LoaderCircle size={15} className="spin" /> : <RefreshCw size={15} />}</button>
        <button className="btn h-8" disabled={importing || !connected} onClick={() => void doImport()} title={t("把旧版 /api/schedules 的调度一次性导入")}>
          {importing ? <LoaderCircle size={15} className="spin" /> : <Upload size={15} />}{t("导入旧调度")}
        </button>
        <button className={`btn h-8 ${creating ? '' : 'primary'}`} disabled={!connected || atAutomationLimit} title={atAutomationLimit ? `已达到 ${maxAutomationCount} 条上限，请先删除不再需要的自动化` : undefined} onClick={startCreate}><Plus size={15} />{t("新建自动化")}</button>
      </div>}
    </header>

    {connected && tab === 'tasks' && <p className={`mb-3 mt-[-8px] text-[11.5px] tabular-nums ${atAutomationLimit ? 'text-danger' : 'text-fg-3'}`} role={atAutomationLimit ? 'status' : undefined}>{t(`
 自动化 ${automations.length} / ${maxAutomationCount}${atAutomationLimit ? t(" · 已达上限。删除不再需要的任务后即可新建。") : ''}
 `)}</p>}

    <div role="tablist" aria-label={t("自动化类型")} className="mb-4 inline-flex max-w-full items-center gap-0.5 overflow-x-auto scroll-contain rounded-xl bg-sunken p-0.5">
      {([['tasks', '定时与触发'], ['idle', '闲时任务'], ['inbox', `运行收件箱${inboxUnread ? ` · ${inboxUnread}` : ''}`], ['goals', '持续目标'], ['standing', '常驻指令']] as const).map(([id, label]) => <button key={id} role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
        className={tab === id ? 'h-8 shrink-0 whitespace-nowrap rounded-lg bg-raised px-3 text-[12.5px] font-medium tabular-nums text-heading shadow-sm' : 'h-8 shrink-0 whitespace-nowrap rounded-lg px-3 text-[12.5px] tabular-nums text-fg-2 hover:bg-hover hover:text-fg'}>{label}</button>)}
    </div>

    {!connected && <div className="mb-4"><PageState icon={Repeat} title={t("自动化服务尚未连接")}>{t(`连接后可以查看计划、持续目标和运行结果。`)}</PageState></div>}
    {connected && !creating && error && <div className="error-note" role="alert"><span className="min-w-0 break-words">{requestErrorText(error)}</span><button type="button" className="iconbtn" aria-label={t("关闭错误提示")} onClick={() => void refresh()}><X size={15} /></button></div>}
    {connected && engineStarted === false && <div className="mb-3.5 flex items-center gap-2 rounded-xl bg-sunken px-3.5 py-2.5 text-[12.5px] text-fg-2 ring-1 ring-line" role="status">
      <Power size={15} className="shrink-0 text-fg-3" />{t("自动化引擎（DBOS）还没有接线：列表和编辑可用，「立即运行 / 运行历史」暂不可用。")}
    </div>}
    {emergency.paused && <div className="error-note" role="status"><strong>{t(`全局紧急暂停中。`)}</strong> {t("新触发已阻止；恢复只会重新启用暂停前已启用的任务。")}{emergency.affected?.map((item) => <span key={item.id} className="block">{item.name ?? item.id}：{item.error ? t(`失败：${item.error}`) : t(`已停止 ${item.cancelled ?? 0} 个运行`)}</span>)}</div>}

    {migrationReport && <details className="card mb-3.5 px-4 py-3" aria-label={t("导入报告")}>
      <summary className="cursor-pointer select-none text-[13px] text-fg-2">{t(`
 旧调度导入报告：成功 ${migrationReport.imported_count} 条 · 跳过 ${migrationReport.skipped_count} 条
 `)}</summary>
      <div className="mt-2 grid gap-1 text-[12.5px] text-fg-3">
        {migrationReport.imported.map((item, index) => <p key={index} className="m-0">{t(`已导入：${String(item.name ?? item.id ?? '?')}`)}</p>)}
        {migrationReport.skipped.map((item, index) => <p key={index} className="m-0 text-danger">{t(`跳过：${String(item.name ?? item.id ?? '?')}（${String(item.reason ?? '')}）`)}</p>)}
      </div>
    </details>}

    {connected && tab === 'idle' && <section aria-label={t("闲时任务")} className="grid gap-3">
      <div className="mr-auto min-w-0">
        <h2 className="m-0 flex items-center gap-2 text-[15px] font-semibold text-heading"><Timer size={17} className="text-brand" />{t("闲时任务")}</h2>
        <p className="mb-0 mt-1 text-[11.5px] text-fg-3">{t(`和定时任务分开管理：闲时任务只在凌晨窗口或电脑长时间无输入时执行，可暂停、续跑、失败重试；用户重新输入时会先让出前台。`)}</p>
      </div>
      <IdleTasksSection apiBaseUrl={apiBaseUrl} onOpenConversation={onOpenConversation} />
    </section>}
    {connected && tab === 'goals' && <GoalsPanel apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} />}
    {connected && tab === 'standing' && <StandingOrdersPanel apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} />}
    {connected && tab === 'inbox' && <section aria-label={t("自动化运行结果收件箱")} className="grid gap-3">
      <div className="flex flex-wrap items-end gap-2"><div className="mr-auto min-w-0"><h2 className="m-0 flex items-center gap-2 text-[15px] font-semibold text-heading"><Inbox size={17} className="text-brand" />{t("运行结果")} <span className="text-[11px] font-normal tabular-nums text-fg-3">{t(`${inboxTotal} 条 · 未读 ${inboxUnread}`)}</span></h2><p className="mb-0 mt-1 text-[11.5px] text-fg-3">{t(`跨自动化、心跳与脚本，按完成时间倒序排列。`)}</p></div>
        <label className="grid gap-1 text-[11px] text-fg-3">{t("状态")}<select className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg ring-1 ring-line outline-none" value={inboxStatus} onChange={(event) => setInboxStatus(event.target.value)}>{[['all','全部'],['ok','完成'],['error','失败'],['skipped','跳过'],['queued','排队'],['running','运行中'],['cancelled','已停止']].map(([value,label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <label className="grid gap-1 text-[11px] text-fg-3">{t("来源")}<select className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg ring-1 ring-line outline-none" value={inboxSource} onChange={(event) => setInboxSource(event.target.value)}>{[['all','全部'],['automation','自动化'],['heartbeat','心跳'],['script','脚本']].map(([value,label]) => <option key={value} value={value}>{label}</option>)}</select></label>
        <button className="btn ghost h-8" disabled={!inboxUnread} onClick={() => void markAllInboxRead()}><CheckCheck size={14} />{t("全部标为已读")}</button><button className="btn ghost h-8" disabled={inboxLoading} onClick={() => void refreshInbox(inboxOffset)}><RefreshCw size={14} />{t("刷新")}</button>
      </div>
      {inboxLoading && <p role="status" className="m-0 text-[12px] text-fg-3">{t(`正在读取运行结果…`)}</p>}
      {connected && !inboxLoading && !inboxRuns.length && <div className="list"><div className="empty"><Inbox size={22} /><b>{t(`暂无匹配的运行记录`)}</b>{t("任务运行完成后，摘要会出现在这里。")}<div className="mt-3"><button className="btn ghost h-8" onClick={() => void refreshInbox(0)}><RefreshCw size={14} />{t("刷新")}</button></div></div></div>}
      {inboxRuns.length > 0 && <div className="list">
        {inboxRuns.map((run) => <article key={run.run_key} className="grid gap-2 border-b border-line px-4 py-3 last:border-0" data-run-key={run.run_key}>
          <header className="flex flex-wrap items-center gap-2"><b className="min-w-0 truncate text-[13px] font-medium text-fg" title={run.automation_name || run.automation_id}>{run.automation_name || run.automation_id}</b><span className="rounded-full bg-sunken px-2 py-0.5 text-[10.5px] text-fg-2">{run.source === 'heartbeat' ? t("心跳") : run.source === 'script' ? t("脚本") : t("自动化")}</span><span className="text-[10.5px] text-fg-3">{RUN_STATUS[run.status] ?? run.status}</span>{!run.read_at && <span className="rounded-full bg-brand-soft px-2 py-0.5 text-[10px] text-brand">{t(`未读`)}</span>}<time className="ml-auto text-[10.5px] tabular-nums text-fg-3">{relativeTime(run.finished_at || run.started_at)}</time></header>
          <p className="m-0 whitespace-pre-wrap break-words text-[12.5px] leading-5 text-fg-2 [overflow-wrap:anywhere]">{run.summary || t("此运行没有文本摘要。")}</p>
          <div className="flex flex-wrap gap-3 text-[11px]">{run.result_url && <a className="text-brand hover:underline" href={run.result_url} target="_blank" rel="noreferrer">{t(`打开结果链接`)}</a>}{run.conversation_id && <button type="button" className="text-brand hover:underline" onClick={() => onOpenConversation(run.conversation_id)}>{t(`打开关联会话`)}</button>}{run.trigger && <span className="text-fg-3">{t(`触发：${run.trigger}`)}</span>}</div>
        </article>)}
      </div>}
      <div className="flex flex-wrap items-center justify-between gap-2"><span className="text-[11px] tabular-nums text-fg-3">{inboxTotal ? `${inboxOffset + 1}–${inboxOffset + inboxRuns.length} / ${inboxTotal}` : t("0 条")}</span><div className="flex gap-2"><button className="btn ghost h-8" disabled={inboxOffset <= 0 || inboxLoading} onClick={() => void refreshInbox(Math.max(0, inboxOffset - 25))}><ChevronLeft size={14} />{t("上一页")}</button><button className="btn ghost h-8" disabled={inboxOffset + inboxRuns.length >= inboxTotal || inboxLoading} onClick={() => void refreshInbox(inboxOffset + 25)}>{t("下一页")}<ChevronRight size={14} /></button></div></div>
    </section>}
    {connected && tab === 'tasks' && <>
      {creating && !editingId && templateChoiceOpen && <Dialog open onOpenChange={(open) => { if (!open) closeEditor(); }} label={t("选择自动化模板")} className="w-[min(680px,calc(100vw-32px))]">
        <section className="flex max-h-[min(700px,calc(100dvh-32px))] flex-col bg-overlay">
          <header className="flex shrink-0 items-start gap-3 border-b border-line px-6 py-4">
            <div className="min-w-0 flex-1">
              <h2 className="m-0 text-[19px] font-semibold text-heading">{t(`选择自动化模板`)}</h2>
              <p className="mb-0 mt-1 text-[12.5px] text-fg-2">{t(`从常用任务开始，或自己设置触发条件。`)}</p>
            </div>
            <button type="button" className="btn ghost h-8" onClick={closeEditor}>{t(`取消`)}</button>
          </header>
          <div className="grid min-h-0 gap-2 overflow-auto px-6 py-4 sm:grid-cols-2">{AUTOMATION_TEMPLATES.map((template) => <button key={template.id} type="button" className="rounded-xl bg-sunken p-3 text-left ring-1 ring-line pressable hover:bg-hover" onClick={() => chooseTemplate(template.id)}><b className="block text-[13px] font-medium text-fg">{template.name}<span className="ml-1 font-mono text-[10px] font-normal text-fg-3">v{template.version}</span></b><span className="mt-1 block text-[11.5px] leading-5 text-fg-3">{template.purpose}</span><span className="mt-2 block text-[10.5px] tabular-nums text-brand">{template.trigger.kind === 'cron' ? t(`定时 · ${template.trigger.cron}`) : template.trigger.kind === 'event' ? t("文件变化触发") : t("固定间隔")}</span></button>)}
          <button type="button" className="rounded-xl bg-sunken p-3 text-left ring-1 ring-line pressable hover:bg-hover" onClick={() => chooseTemplate('')}><b className="block text-[13px] font-medium text-fg">{t(`从空白开始`)}</b><span className="mt-1 block text-[11.5px] leading-5 text-fg-3">{t(`不套用模板，手动配置触发条件和任务描述。`)}</span></button>
        </div>
        </section>
      </Dialog>}
      {creating && (!templateChoiceOpen || Boolean(editingId)) && <EditorDialog
        title={editingId ? '编辑自动化' : '新建自动化'}
        description={t("设定触发条件、任务内容和结果投递。")}
        busy={busy} disabled={!connected} error={editorError}
        submitLabel={editingId ? '保存更改' : '创建自动化'}
        onClose={closeEditor} onSubmit={(event) => void create(event)}
      >
        <div className="form automation-editor">
        {!editingId && <div className="flex flex-wrap items-center gap-2 rounded-lg bg-sunken px-3 py-2 text-[11px] text-fg-3"><span className="min-w-0 flex-1">{selectedTemplate ? t(`模板：${selectedTemplate.name} v${selectedTemplate.version}（目录 v${AUTOMATION_TEMPLATE_CATALOG_VERSION}）`) : t("空白自动化")}</span><button type="button" className="text-brand hover:underline" onClick={() => setTemplateChoiceOpen(true)}>{t(`更换模板`)}</button></div>}
        {selectedTemplate && !editingId && <section className="rounded-xl bg-sunken p-3 ring-1 ring-line" aria-label={t("模板参数和任务预览")}>
          <b className="text-[12px] font-medium text-fg">{t(`模板参数`)}</b>
          <div className="mt-2 grid gap-2 sm:grid-cols-2">{selectedTemplate.parameters.map((parameter) => <label key={parameter.key} className="grid gap-1 text-[11.5px] text-fg-2">{parameter.label}<input value={templateParameters[parameter.key] ?? ''} onChange={(event) => updateTemplateParameter(parameter.key, event.target.value)} placeholder={parameter.placeholder} /></label>)}</div>
          <div className="mt-3 border-t border-line pt-2"><b className="text-[11px] font-medium text-fg-3">{t(`生成的任务内容预览`)}</b><pre className="mb-0 mt-1 whitespace-pre-wrap break-words text-[12px] leading-5 text-fg-2 [overflow-wrap:anywhere]">{materializeAutomationTemplate(selectedTemplate, templateParameters)}</pre></div>
        </section>}
        <div className="two">
          <label>{t("名称")}<input value={form.name} onChange={(event) => patchForm({ name: event.target.value })} placeholder={t("留空则用内容开头")} /></label>
          <label>{t("负责的 Agent")}
            <select value={form.owner} onChange={(event) => patchForm({ owner: event.target.value })}>
              <option value="">{t(`系统（Atlas 自己）`)}</option>
              {agents.filter((agent) => agent.kind === 'persistent').map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
            </select>
          </label>
        </div>
        <div className="two">
          <label>{t("触发条件")}
            <select value={form.kind} onChange={(event) => patchForm({ kind: event.target.value as CreateForm['kind'] })}>
              {TRIGGER_KINDS.map(([kind, label]) => <option key={kind} value={kind}>{label}</option>)}
            </select>
          </label>
          {form.kind === 'cron' && <label>{t("cron 表达式")}<input required value={form.cron} onChange={(event) => patchForm({ cron: event.target.value })} placeholder="0 9 * * *" /></label>}
          {form.kind === 'interval' && <label>{t("间隔（小时）")}<input type="number" min={1} step="0.5" value={form.everyHours} onChange={(event) => patchForm({ everyHours: event.target.value })} /></label>}
          {form.kind === 'date' && <DateTimePicker label={t("时刻")} value={form.at} required onChange={(at) => patchForm({ at })} />}
          {form.kind === 'event' && <>
            <label>{t("监视的文件夹")}<input required value={form.path} onChange={(event) => patchForm({ path: event.target.value })} placeholder={t("D:\\项目\\docs")} /></label>
            <label>{t("只看这些文件（可选）")}<input value={form.glob} onChange={(event) => patchForm({ glob: event.target.value })} placeholder="*.md" /></label>
          </>}
          {form.kind === 'webhook' && <p className="m-0 self-end text-[12.5px] text-fg-3">{t(`保存后会得到一个回调地址，HTTP 打到它就触发一次。`)}</p>}
        </div>
        <label>{t("要做什么")}
          <textarea required={!form.script.trim()} value={form.message} onChange={(event) => patchForm({ message: event.target.value })}
            placeholder={t("例如：整理今天 GitHub 上我关注仓库的新 issue，挑出需要我回复的")} />
        </label>
        {!form.script.trim() && <>
          <div className="two">
            <label>{t("执行位置")}
              <select value={form.executionMode} onChange={(event) => patchForm({ executionMode: event.target.value as CreateForm['executionMode'] })}>
                <option value="local">{t(`本地工作区`)}</option><option value="worktree">{t(`为每次运行新建隔离 worktree`)}</option>
              </select>
            </label>
            {form.executionMode === 'worktree' && <label>{t("完成后处理")}
              <select value={form.cleanupPolicy} onChange={(event) => patchForm({ cleanupPolicy: event.target.value as CreateForm['cleanupPolicy'] })}>
                <option value="keep">{t(`保留 worktree 供检查`)}</option><option value="remove_after_run">{t(`运行完成后删除 worktree 和分支`)}</option>
              </select>
            </label>}
          </div>
          <label>{t("基准目录")}{form.executionMode === 'worktree' ? t("（Git 仓库必填）") : t("（可选，留空使用 Atlas 默认）")}
            <input required={form.executionMode === 'worktree'} value={form.baseDirectory} onChange={(event) => patchForm({ baseDirectory: event.target.value })} placeholder="C:\\Projects\\my-app" />
          </label>
          {form.executionMode === 'worktree' && <p className="m-0 text-[12px] text-fg-3">{t(`每次触发会从所选仓库当前分支创建独立分支和目录；运行记录包含工作树路径、分支和结果。`)}</p>}
        </>}
        <div className="two">
          <label>{t("绑定会话（task id，可选）")}
            <input value={form.targetTaskId} onChange={(event) => patchForm({ targetTaskId: event.target.value })} placeholder={t("留空则每次运行创建新的自动化会话")} />
            <small className="text-[11px] text-fg-3">{t("绑定后每次运行都写入该任务会话，不会另起会话。")}</small>
          </label>
          <label>{t("最多运行次数（0 为不限）")}
            <input type="number" min={0} step={1} value={form.maxRuns} onChange={(event) => patchForm({ maxRuns: event.target.value })} placeholder="0" />
          </label>
        </div>
        <label>{t("结束时间（可选）")}
          <input type="datetime-local" value={form.endAt ? form.endAt.slice(0, 16) : ''} onChange={(event) => patchForm({ endAt: event.target.value })} />
          <small className="text-[11px] text-fg-3">{t("到达该时间后不再触发；已安排的运行不受影响。")}</small>
        </label>
        <div className="two">
          <label>{t("交给哪个 Agent")}
            <select value={form.agent} onChange={(event) => patchForm({ agent: event.target.value })}>
              <option value="">{t(`默认 Atlas`)}</option>
              {agents.filter((agent) => agent.kind === 'persistent').map((agent) => <option key={agent.id} value={agent.id}>{agent.name}</option>)}
            </select>
          </label>
          <label>{t("使用模型")}
            <select aria-label={t("自动化模型")} value={form.model} onChange={(event) => patchForm({ model: event.target.value, reasoningEffort: '' })}>
              <option value="">{t(`默认（跟随执行 Agent / Atlas）`)}</option>
              {models.map((model) => <option key={model.id} value={model.id}>{model.name || model.id}</option>)}
            </select>
          </label>
          <label>{t("推理强度")}
            <select aria-label={t("自动化推理强度")} value={form.reasoningEffort} disabled={!supportedEfforts.length}
              onChange={(event) => patchForm({ reasoningEffort: event.target.value })}>
              <option value="">{t(`默认（跟随执行 Agent / Atlas）`)}</option>
              {supportedEfforts.map((effort) => <option key={effort} value={effort}>{effort}</option>)}
            </select>
            <small className="text-[11px] text-fg-3">{selectedModel ? (supportedEfforts.length ? t(`当前模型支持：${supportedEfforts.join(' / ')}`) : t("所选模型未声明支持推理强度")) : t("选择执行 Agent 或模型后显示其支持的推理强度")}</small>
          </label>
          <label>{t("或者只跑脚本（填了就不走模型）")}<input value={form.script} onChange={(event) => patchForm({ script: event.target.value })} placeholder="python scripts/report.py" /></label>
        </div>
        <div className="two">
          <label>{t("结果投递")}
            <select value={form.deliver} onChange={(event) => patchForm({ deliver: event.target.value as CreateForm['deliver'] })}>
              <option value="none">{t(`留在任务里`)}</option>
              <option value="channel">{t(`发到渠道`)}</option>
            </select>
          </label>
          {form.deliver === 'channel' && <>
            <label>{t("渠道")}
              <select value={form.channel} onChange={(event) => patchForm({ channel: event.target.value })}>
                {['telegram', 'slack', 'email', 'webhook'].map((name) => <option key={name} value={name}>{name}</option>)}
              </select>
            </label>
            <label>{t("目标（chat id 等）")}<input required value={form.target} onChange={(event) => patchForm({ target: event.target.value })} placeholder="123456789" /></label>
          </>}
        </div>
        <label className="flex items-center gap-2 text-[13px] text-fg-2">
          <input type="checkbox" className="task-checkbox" checked={form.catchup} onChange={(event) => patchForm({ catchup: event.target.checked })} />
          {t("错过的运行要补跑（否则直接跳过）")}
        </label>
        </div>
      </EditorDialog>}

      <div className="split">
        <div className="list" role="listbox" aria-label={t("自动化任务")}>
          {visibleAutomations.map((item) => {
            const heartbeat = item.payload?.kind === 'heartbeat';
            const Icon = heartbeat ? HeartPulse : item.trigger.kind === 'event' ? FileCog : item.trigger.kind === 'interval' ? Timer
              : item.trigger.kind === 'cron' ? Repeat : item.trigger.kind === 'webhook' ? Globe : CalendarClock;
            return <button type="button" className="row" role="option" key={item.id} aria-selected={item.id === selected} onClick={() => setSelected(item.id)}>
              <span className={heartbeat ? 'ico brass' : 'ico dim'} aria-hidden="true"><Icon size={17} /></span>
              <span className="min-w-0">
                <p title={item.name}>{item.name}{heartbeat && <span className="ml-1.5 rounded-full bg-brand-soft px-1.5 py-0.5 text-[10.5px] text-brand">{t(`心跳`)}</span>}</p>
                <small title={`${describeTrigger(item.trigger)}，${describeAutomation(item).split('：')[1] ?? ''}`}>{describeTrigger(item.trigger)}，{describeAutomation(item).split('：')[1] ?? ''}</small>
              </span>
              <span className="when">
                <b>{!item.enabled || item.paused_reason ? t("已暂停") : item.next_run_at ? relativeTime(item.next_run_at) : item.trigger.kind === 'event' || item.trigger.kind === 'webhook' ? t("等事件") : '—'}</b>
                {Boolean(item.consecutive_errors) ? t(`连续出错 ${item.consecutive_errors} 次`) : ' '}
              </span>
            </button>;
          })}
          {connected && !error && !visibleAutomations.length && !loading && <div className="empty"><Repeat size={22} /><b>{automations.length ? t(`没有符合筛选条件的自动化`) : t(`还没有自动化`)}</b>{automations.length ? t("切换上方状态筛选查看其他任务。") : t("比如「每天 9 点总结邮件」，或在 Agent 的 Heartbeat 页打开心跳。")}<div className="mt-3"><button type="button" className="btn secondary h-8" onClick={startCreate}><Plus size={14} />{t("新建自动化")}</button></div></div>}
        </div>

        {current ? <aside className="detail" aria-label={t("自动化详情")}>
          <h2>{current.name}</h2>
          <div className="sub">
            {!current.enabled || current.paused_reason ? t(`已暂停${current.paused_reason ? ` · ${current.paused_reason}` : ''}`) : t("启用中")} · {describeTrigger(current.trigger)}
          </div>
          <dl>
            <div><dt>{t(`做什么`)}</dt><dd>{describeAutomation(current)}</dd></div>
            <div><dt>{t(`归属`)}</dt><dd>{current.owner_agent_id ? agentsById.get(current.owner_agent_id)?.name ?? current.owner_agent_id : t("系统")}</dd></div>
            {current.target_task_id && <div><dt>{t(`绑定会话`)}</dt><dd className="[overflow-wrap:anywhere]">{current.target_task_id}</dd></div>}
            {(current.max_runs ?? 0) > 0 && <div><dt>{t(`运行次数上限`)}</dt><dd>{t(`${current.max_runs} 次`)}</dd></div>}
            {current.end_at && <div><dt>{t(`结束时间`)}</dt><dd>{new Date(current.end_at).toLocaleString()}</dd></div>}
            {current.payload.kind === 'agent_turn' && <>
              <div><dt>{t(`模型策略`)}</dt><dd>{current.payload.model ? t(`指定：${models.find((item) => item.id === current.payload.model)?.name ?? current.payload.model}`) : t(`默认：${agentsById.get(current.payload.agent_id || current.owner_agent_id || '')?.name ?? 'Atlas 当前配置'}`)}</dd></div>
              <div><dt>{t(`推理强度策略`)}</dt><dd>{current.payload.reasoning_effort ? t(`指定：${current.payload.reasoning_effort}`) : t(`默认：${agentsById.get(current.payload.agent_id || current.owner_agent_id || '')?.reasoning_effort ?? '执行 Agent / Atlas 当前配置'}`)}</dd></div>
            </>}
            <div><dt>{t(`下次运行`)}</dt><dd>{current.enabled && !current.paused_reason && current.next_run_at ? `${new Date(current.next_run_at).toLocaleString()}（${relativeTime(current.next_run_at)}）` : t("未排期")}</dd></div>
            <div><dt>{t(`上次运行`)}</dt><dd>{current.last_run_at ? `${new Date(current.last_run_at).toLocaleString()}（${relativeTime(current.last_run_at)}）` : t("还没运行过")}</dd></div>
            {current.payload.execution_mode === 'worktree' && current.payload.worktree_path && <div><dt>{t(`最近工作树`)}</dt><dd className="[overflow-wrap:anywhere]">{current.payload.worktree_branch} · {current.payload.worktree_path}</dd></div>}
            {Boolean(current.consecutive_errors) && <div><dt>{t(`连续出错`)}</dt><dd>{t(`${current.consecutive_errors} 次（到阈值会自动停用）`)}</dd></div>}
          </dl>

          {current.trigger.kind === 'webhook' && <section className="mt-3 rounded-xl bg-sunken p-3 ring-1 ring-line" aria-label={t("Webhook 入站路由")}>
            <h3 className="m-0 text-[12.5px] font-semibold text-fg-2">{t(`外部 Webhook 入站`)}</h3>
            <p className="mb-0 mt-1.5 text-[11.5px] leading-relaxed text-fg-3 [overflow-wrap:anywhere]">{t("POST JSON 并设置")} <code className="rounded bg-code px-1 py-0.5 font-mono text-[11px] text-fg-2">X-Atlas-Timestamp</code>{t("（Unix 秒）与")} <code className="rounded bg-code px-1 py-0.5 font-mono text-[11px] text-fg-2">{t(`X-Atlas-Signature: sha256=<HMAC-SHA256(secret, timestamp + "." + 原始请求体)>`)}</code>{t("。请求最多 256 KiB，时间戳需在 5 分钟内；签名仅可用一次。密钥仅在生成时显示，请安全保存。")}</p>
            <code className="mt-1 block [overflow-wrap:anywhere] rounded-md bg-code px-1.5 py-0.5 font-mono text-[11px] text-fg-2">{apiBaseUrl.replace(/\/$/, '')}/api/automations/{encodeURIComponent(current.id)}/webhook</code>
            <button type="button" className="btn ghost h-8 mt-2" onClick={() => { void navigator.clipboard?.writeText(`${apiBaseUrl.replace(/\/$/, '')}/api/automations/${encodeURIComponent(current.id)}/webhook`).then(() => onToast(t("Webhook 地址已复制"))); }}><Copy size={13} />{t("复制地址")}</button>
            {webhookCredential?.id === current.id && <div className="mt-2">
              <label className="block text-[11px] text-fg-3">{t("新密钥（本次可见）")}<input readOnly value={webhookCredential.secret} className="mt-1 h-9 w-full select-all rounded-lg bg-sunken px-2 font-mono text-[12px] text-fg ring-1 ring-line outline-none focus:ring-brand" onFocus={(event) => event.currentTarget.select()} /></label>
              <p className="mb-0 mt-1 [overflow-wrap:anywhere] text-[11px] text-fg-3">{t(`复制请求地址：${webhookCredential.url}`)}</p>
            </div>}
            <button type="button" className="btn ghost h-8 mt-2" disabled={busy || !connected} onClick={() => void act(async () => {
              const result = await automationsApi.rotateWebhookSecret(apiBaseUrl, current.id);
              setWebhookCredential({ id: current.id, secret: result.secret, url: `${apiBaseUrl.replace(/\/$/, '')}${result.url}` });
              await navigator.clipboard?.writeText(result.secret);
            }, 'Webhook 密钥已轮换并复制到剪贴板')}><RefreshCw size={13} />{webhookCredential?.id === current.id ? t("重新轮换密钥") : t("生成 / 轮换密钥")}</button>
          </section>}

          {editable(current) ? <>
            <RunHistoryList key={current.id} runs={runs[current.id] ?? []} engineStarted={engineStarted === true} onOpenConversation={onOpenConversation} />
            <div className="btns">
              <button type="button" className="btn h-8" disabled={busy || !engineStarted} onClick={() => void act(() => runAutomationNow(current.id), '已开始运行')}><Play size={14} />{t("立即运行")}</button>
              <button type="button" className="btn ghost h-8" disabled={busy} onClick={() => void act(() => current.enabled && !current.paused_reason ? pauseAutomation(current.id) : resumeAutomation(current.id), current.enabled && !current.paused_reason ? '已暂停' : '已恢复')}>
                {current.enabled && !current.paused_reason ? <Pause size={14} /> : <Play size={14} />}{current.enabled && !current.paused_reason ? t("暂停") : t("恢复")}
              </button>
              <button type="button" className="btn ghost h-8" disabled={busy} onClick={() => {
                const payload = current.payload ?? {};
                setForm(Object.assign({}, EMPTY_FORM, {
                  name: current.name, owner: current.owner_agent_id ?? '', kind: current.trigger.kind,
                  cron: current.trigger.cron_expr ?? EMPTY_FORM.cron, everyHours: String((current.trigger.every_seconds ?? 3600) / 3600),
                  at: current.trigger.at ?? '', path: current.trigger.event_path ?? '', glob: current.trigger.event_glob ?? '',
                  message: payload.message ?? '', agent: payload.agent_id ?? '', script: payload.script ?? '',
                  model: payload.model ?? '', reasoningEffort: payload.reasoning_effort ?? '',
                  executionMode: payload.execution_mode ?? 'local', baseDirectory: payload.base_directory ?? '',
                  cleanupPolicy: payload.cleanup_policy ?? 'keep',
                  targetTaskId: current.target_task_id ?? '', maxRuns: current.max_runs ? String(current.max_runs) : '',
                  endAt: current.end_at ?? '',
                }));
                setEditorError(''); setEditingId(current.id); setCreating(true);
              }}>{t("编辑")}</button>
              <button type="button" className={`btn h-8 ${confirmDelete ? 'danger' : 'ghost'}`} disabled={busy}
                onClick={() => { if (!confirmDelete) { setConfirmDelete(true); return; } void inspectDelete(current.id); }}>
                <Trash2 size={14} />{confirmDelete ? t("确认删除") : t("删除")}
              </button>
            </div>
          </> : <p className="mb-0 mt-4 rounded-xl bg-sunken px-3.5 py-2.5 text-[12.5px] leading-relaxed text-fg-3 ring-1 ring-line">
            {t("这是心跳条目（payload.kind=heartbeat）：由")} <b className="text-fg-2">{agentsById.get(current.payload?.agent_id ?? '')?.name ?? current.payload?.agent_id ?? 'Agent'}</b> {t("的心跳配置生成，这里只读。要改间隔或活跃时间，去 Agents → 它 → Heartbeat。")}
          </p>}
        </aside> : <div />}
      </div>
    </>}
    {deleteImpact && <div role="dialog" aria-modal="true" aria-label={t("删除自动化及关联会话")} className="fixed inset-0 z-50 grid place-items-center bg-black/40 p-4">
      <section className="card-surface grid max-h-[80vh] w-full max-w-2xl gap-3 overflow-auto scroll-contain rounded-2xl p-5">
        <h2 className="m-0 text-[16px]">{t(`删除「${deleteImpact.automation_name}」`)}</h2>
        <p className="m-0 text-[13px]">{t(`此自动化有 ${deleteImpact.run_count} 条运行记录，关联 ${deleteImpact.conversations.length} 个会话。运行记录留在收件箱中，删除计划不会删除会话或运行记录。`)}</p>
        <ul className="m-0 grid gap-1 p-0 text-[12.5px]">
          {deleteImpact.conversations.map((conversation) => <li className="list-none rounded bg-sunken px-3 py-2" key={conversation.id}>
            <strong>{conversation.title}</strong> · {conversation.status === 'available' ? (conversation.archived ? t("已归档") : t("可归档")) : conversation.status === 'missing' ? t("会话已不存在") : t("会话信息暂不可读取")} · {conversation.run_count} {t("条运行")}
            <small className="block [overflow-wrap:anywhere] text-fg-3">{t(`${conversation.id} · 运行记录：${conversation.runs.join(', ') || '尚无已完成运行'}`)}</small>
          </li>)}
          {!deleteImpact.conversations.length && <li className="list-none text-fg-3">{t(`没有找到关联会话；运行收件箱记录仍会保留。`)}</li>}
        </ul>
        <fieldset className="grid gap-2 rounded-lg bg-sunken p-3 text-[12.5px] ring-1 ring-line">
          <legend>{t(`删除后的会话处理`)}</legend>
          <label className="flex gap-2"><input type="radio" checked={deleteConversationPolicy === 'archive'} onChange={() => setDeleteConversationPolicy('archive')} />{t("归档所有可访问的关联会话；缺失或不可访问的会话会保留其运行记录关联。")}</label>
          <label className="flex gap-2"><input type="radio" checked={deleteConversationPolicy === 'keep'} onChange={() => setDeleteConversationPolicy('keep')} />{t("保留所有关联会话，运行记录仍保留与本自动化的关联。")}</label>
        </fieldset>
        <div className="flex justify-end gap-2"><button type="button" className="btn ghost h-8" disabled={busy} onClick={() => { setDeleteImpact(null); setConfirmDelete(false); }}>{t(`取消`)}</button><button type="button" className="btn danger h-8" disabled={busy} onClick={() => void confirmDeleteAutomation()}>{busy ? t("处理中…") : t("确认处理会话并删除计划")}</button></div>
      </section>
    </div>}
  </div></div>;
}
