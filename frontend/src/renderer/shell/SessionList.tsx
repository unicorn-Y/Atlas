import { localizeTable, t } from '../services/i18n';
/**
 * Reusable session-list surface and the pure helpers shared by the sidebar.
 *
 * The sidebar itself owns the rich, draggable task list. This module provides
 * the same search/filter/badge semantics as small pure functions so both the
 * sidebar and the search dialog (and tests) agree on what "running", "unread"
 * or "in this workspace" means, plus the global active-task status bar that
 * sits above the list.
 */
import { useEffect, useMemo, useState } from 'react';
import { Bot, CalendarClock, ListChecks, MessageSquare, ShieldQuestion } from 'lucide-react';
import type { ConversationSummary } from '@atlas/backend-adapter';
import { api } from '../services/api';
import { cn } from '../ui/cn';

export type SessionStatusFilter = 'all' | 'running' | 'waiting' | 'completed' | 'failed' | 'unread' | 'archived' | 'worktree';

export const SESSION_STATUS_LABELS: Record<SessionStatusFilter, string> = localizeTable({
  all: '全部会话', running: '运行中', waiting: '等待中', completed: '已完成', failed: '失败',
  unread: '未读', archived: '已归档', worktree: '工作树',
});

/** The sidebar waits this long after the last keystroke before hitting the FTS endpoint. */
export const SESSION_SEARCH_DEBOUNCE_MS = 300;

export const conversationWorkspace = (conversation: ConversationSummary): string => {
  const worktree = typeof conversation.worktree_path === 'string' ? conversation.worktree_path : '';
  const workspace = typeof conversation.workspace === 'string' ? conversation.workspace : '';
  return worktree || workspace;
};

export const normalizeSessionQuery = (value?: string | null): string => (value ?? '').trim().toLocaleLowerCase();

/** Compact relative timestamp for a session row; empty when the backend gave no usable time. */
export function relativeSessionTime(value?: string | null, now: number = Date.now()): string {
  if (!value) return '';
  const normalized = /[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`;
  const time = new Date(normalized).getTime();
  if (!Number.isFinite(time)) return '';
  const diff = Math.max(0, now - time);
  const minute = 60_000;
  if (diff < minute) return t("刚刚");
  if (diff < 60 * minute) return t(`${Math.floor(diff / minute)} 分钟前`);
  if (diff < 24 * 60 * minute) return t(`${Math.floor(diff / (60 * minute))} 小时前`);
  if (diff < 7 * 24 * 60 * minute) return t(`${Math.floor(diff / (24 * 60 * minute))} 天前`);
  if (diff < 30 * 24 * 60 * minute) return t(`${Math.floor(diff / (7 * 24 * 60 * minute))} 周前`);
  if (diff < 365 * 24 * 60 * minute) return t(`${Math.floor(diff / (30 * 24 * 60 * minute))} 个月前`);
  return t(`${Math.floor(diff / (365 * 24 * 60 * minute))} 年前`);
}

export interface SessionFilterContext {
  archived?: boolean;
  running?: boolean;
  unread?: boolean;
  waiting?: boolean;
  completed?: boolean;
  failed?: boolean;
  activityStatus?: string;
}

export interface SessionFilterOptions {
  query?: string;
  /** Conversation ids whose transcript matched the FTS query. */
  contentMatches?: readonly string[] | null;
  status?: SessionStatusFilter;
  workspace?: string;
  labels?: readonly string[];
  labelFilter?: string;
  /** Project names, label names and other display-only terms that should match the query. */
  extraText?: readonly string[];
}

/**
 * One predicate for the whole sidebar. Field order matters: archive handling is
 * decided before the status-specific checks so an archived row never leaks into
 * the default list, and the workspace filter applies to every status.
 */
export function sessionMatches(conversation: ConversationSummary, options: SessionFilterOptions = {}, context: SessionFilterContext = {}): boolean {
  const status = options.status ?? 'all';
  const query = normalizeSessionQuery(options.query);
  if (query) {
    const text = [
      conversation.title ?? '', conversation.id, conversationWorkspace(conversation),
      conversation.worktree_branch ?? '', conversation.base_branch ?? '',
      ...(options.labels ?? []), ...(options.extraText ?? []),
    ].join('\n').toLocaleLowerCase();
    const contentHit = options.contentMatches ? options.contentMatches.includes(conversation.id) : false;
    if (!text.includes(query) && !contentHit) return false;
  }
  if (options.workspace && conversationWorkspace(conversation) !== options.workspace) return false;
  const archived = context.archived ?? Boolean(conversation.archived);
  if (status === 'archived') return archived;
  if (archived) return false;
  const activity = (context.activityStatus ?? '').toLocaleLowerCase();
  const running = context.running ?? ['running', 'queued', 'starting'].includes(activity);
  const waiting = context.waiting ?? false;
  const unread = context.unread ?? false;
  const completed = context.completed ?? ['completed', 'succeeded', 'success'].includes(activity);
  const failed = context.failed ?? ['failed', 'error'].includes(activity);
  switch (status) {
    case 'running': if (!running) return false; break;
    case 'waiting': if (!waiting) return false; break;
    case 'unread': if (!unread) return false; break;
    case 'completed': if (!completed) return false; break;
    case 'failed': if (!failed) return false; break;
    case 'worktree': if (!(conversation.worktree_path || conversation.worktree_branch || conversation.base_branch)) return false; break;
    default: break;
  }
  if (options.labelFilter && !(options.labels ?? []).includes(options.labelFilter)) return false;
  return true;
}

export interface WorkspaceOption { path: string; count: number }

function optionList(paths: string[]): WorkspaceOption[] {
  const counts = new Map<string, number>();
  for (const path of paths) {
    if (!path) continue;
    counts.set(path, (counts.get(path) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([path, count]) => ({ path, count }))
    .sort((a, b) => b.count - a.count || a.path.localeCompare(b.path, 'zh-CN'));
}

/** Distinct workspaces among the loaded conversations, most-used first. */
export function workspaceFilterOptions(conversations: readonly ConversationSummary[]): WorkspaceOption[] {
  return optionList(conversations.map(conversationWorkspace));
}

/**
 * Workspace switcher options use the base `workspace`, never a conversation's
 * worktree path: switching the working directory into a worktree would detach
 * it from the branch the conversation is managing.
 */
export function switchableWorkspaceOptions(conversations: readonly ConversationSummary[]): WorkspaceOption[] {
  return optionList(conversations.map((conversation) => typeof conversation.workspace === 'string' ? conversation.workspace : ''));
}

export type SessionBadgeKind = 'waiting' | 'running' | 'failed' | 'completed' | 'unread';

export interface SessionBadge { kind: SessionBadgeKind; label: string; short: string; tone: 'brand' | 'danger' | 'ok' | 'muted' }

/** The primary status marker, mirroring the rule the sidebar row uses for its dot. */
export function primarySessionBadge(context: SessionFilterContext): SessionBadge | null {
  if (context.waiting) return { kind: 'waiting', label: t("等待输入或审批"), short: '等待', tone: 'brand' };
  if (context.running) return { kind: 'running', label: t("正在运行"), short: '运行中', tone: 'brand' };
  if (context.failed) return { kind: 'failed', label: t("运行失败"), short: '失败', tone: 'danger' };
  if (context.completed) return { kind: 'completed', label: t("已完成"), short: '完成', tone: 'ok' };
  if (context.unread) return { kind: 'unread', label: t("有新结果"), short: '未读', tone: 'ok' };
  return null;
}

export function sessionBadges(context: SessionFilterContext): SessionBadge[] {
  const badges: SessionBadge[] = [];
  const primary = primarySessionBadge(context);
  if (primary) badges.push(primary);
  if (context.unread && primary && primary.kind !== 'unread') {
    badges.push({ kind: 'unread', label: t("有新结果"), short: '未读', tone: 'ok' });
  }
  return badges;
}

export interface SessionSearchHit {
  id: string | number;
  conversation_id: string;
  content: string;
  snippet?: string;
  title?: string;
  role?: string;
}

export interface SessionSearchResult {
  contentHits: SessionSearchHit[];
  matchedIds: string[];
  pageIds: string[];
  errors: string[];
}

export interface SessionSearchOptions {
  workspace?: string;
  status?: SessionStatusFilter;
  limit?: number;
}

/**
 * Both read-only surfaces the sidebar talks to. `/api/search` is the SQLite
 * FTS transcript search; `/api/conversations` is the paginated summary list
 * (it accepts q/offset/limit/workspace/archived/pinned).
 */
export function sessionSearchUrls(apiBaseUrl: string, query: string, options: SessionSearchOptions = {}): { content: string; page: string } {
  const limit = options.limit ?? 100;
  const normalized = normalizeSessionQuery(query);
  const content = `${apiBaseUrl}/api/search?limit=${limit}&q=${encodeURIComponent(normalized)}`;
  const params = new URLSearchParams({ limit: String(Math.min(limit, 100)), q: normalized });
  if (options.workspace) params.set('workspace', options.workspace);
  if (options.status === 'archived') params.set('archived', 'true');
  return { content, page: `${apiBaseUrl}/api/conversations?${params.toString()}` };
}

/** Search titles + transcripts, degrading to whichever endpoint still answers. */
export async function searchSessions(apiBaseUrl: string, query: string, options: SessionSearchOptions = {}): Promise<SessionSearchResult> {
  const normalized = normalizeSessionQuery(query);
  if (!normalized) return { contentHits: [], matchedIds: [], pageIds: [], errors: [] };
  const urls = sessionSearchUrls(apiBaseUrl, normalized, options);
  const [content, page] = await Promise.allSettled([
    api<SessionSearchHit[]>(apiBaseUrl, urls.content.slice(apiBaseUrl.length)),
    api<ConversationSummary[]>(apiBaseUrl, urls.page.slice(apiBaseUrl.length)),
  ]);
  const errors: string[] = [];
  const contentHits = content.status === 'fulfilled' && Array.isArray(content.value) ? content.value : [];
  if (content.status === 'rejected') errors.push('search');
  const pageRows = page.status === 'fulfilled' && Array.isArray(page.value) ? page.value : [];
  if (page.status === 'rejected') errors.push('conversations');
  return {
    contentHits,
    matchedIds: [...new Set([...contentHits.map((row) => row.conversation_id), ...pageRows.map((row) => row.id)])],
    pageIds: pageRows.map((row) => row.id),
    errors,
  };
}

export type ActiveTaskKind = 'subagents' | 'jobs' | 'approvals' | 'schedules';

/** Cross-panel navigation contract consumed by App (`atlas:navigate`). */
export type AtlasNavigateDetail =
  | { target: 'chat-turn'; conversationId?: string; turnNumber?: number }
  | { target: 'file'; path: string; line?: number; column?: number };

export interface AtlasNavigateDeps {
  openTurn: (conversationId?: string, turnNumber?: number) => void;
  openFile: (path: string, line?: number, column?: number) => void;
}

/** Validate and route an `atlas:navigate` detail; returns false when nothing was routed. */
export function routeAtlasNavigate(detail: unknown, deps: AtlasNavigateDeps): boolean {
  if (!detail || typeof detail !== 'object') return false;
  const value = detail as Record<string, unknown>;
  if (value.target === 'chat-turn') {
    const conversationId = typeof value.conversationId === 'string' && value.conversationId ? value.conversationId : undefined;
    const turn = Number(value.turnNumber);
    deps.openTurn(conversationId, Number.isInteger(turn) && turn > 0 ? turn : undefined);
    return true;
  }
  if (value.target === 'file') {
    if (typeof value.path !== 'string' || !value.path) return false;
    const line = Number(value.line);
    const column = Number(value.column);
    deps.openFile(value.path, Number.isInteger(line) && line > 0 ? line : undefined, Number.isInteger(column) && column > 0 ? column : undefined);
    return true;
  }
  return false;
}

export interface DiagnosticTask { id?: string; kind?: string; status?: string; name?: string }
export interface ApprovalSummaryPayload { count?: number; pending?: unknown[] }
export interface ScheduleSummaryEntry { id?: string; status?: string; runs?: Array<{ status?: string }> }
export interface ScheduleSummaryPayload { count?: number; active_count?: number; tasks?: ScheduleSummaryEntry[] }
/** `/api/terminal-pty/jobs` is the only read-only surface over the Wave 6 JobEngine ledger. */
export interface JobListPayload { available?: boolean; jobs?: Array<{ state?: string; status?: string }>; reason?: string }

export interface ActiveTaskSummary {
  runningSubagents: number;
  backgroundJobs: number;
  pendingApprovals: number;
  activeSchedules: number;
  failedSchedules: number;
  total: number;
  /** Sources that could not be read; the UI shows a degraded badge instead of guessing. */
  unavailable: string[];
}

export const EMPTY_ACTIVE_TASK_SUMMARY: ActiveTaskSummary = {
  runningSubagents: 0, backgroundJobs: 0, pendingApprovals: 0, activeSchedules: 0, failedSchedules: 0, total: 0, unavailable: [],
};

const ACTIVE_JOB_STATES = new Set(['running', 'queued', 'starting', 'active', 'waiting']);

/** Aggregate the three read-only endpoints into the badges the sidebar shows. */
export function summarizeActiveTasks(input: {
  tasks?: readonly DiagnosticTask[];
  approvals?: ApprovalSummaryPayload | null;
  schedules?: ScheduleSummaryPayload | null;
  jobs?: JobListPayload | null;
}): ActiveTaskSummary {
  const tasks = input.tasks ?? [];
  const runningSubagents = tasks.filter((task) => task.kind === '子 agent' && ACTIVE_JOB_STATES.has(String(task.status ?? '').toLocaleLowerCase())).length;
  // Prefer the JobEngine ledger; older backends without the route fall back to diagnostics processes.
  const jobRows = input.jobs && input.jobs.available !== false && Array.isArray(input.jobs.jobs) ? input.jobs.jobs : null;
  const backgroundJobs = jobRows
    ? jobRows.filter((job) => ACTIVE_JOB_STATES.has(String(job.state ?? job.status ?? '').toLocaleLowerCase())).length
    : tasks.filter((task) => ['后台进程', '后台 Job', '后台任务'].includes(String(task.kind ?? ''))
      && ACTIVE_JOB_STATES.has(String(task.status ?? '').toLocaleLowerCase())).length;
  const pendingApprovals = Number.isFinite(Number(input.approvals?.count))
    ? Number(input.approvals?.count)
    : Array.isArray(input.approvals?.pending) ? input.approvals.pending.length : 0;
  const scheduleTasks = input.schedules?.tasks ?? [];
  const activeSchedules = Number.isFinite(Number(input.schedules?.active_count))
    ? Number(input.schedules?.active_count)
    : scheduleTasks.filter((task) => String(task.status ?? 'active') === 'active').length;
  const failedSchedules = scheduleTasks.filter((task) => (task.runs ?? []).slice(-1).some((run) => ['failed', 'error'].includes(String(run.status ?? '').toLocaleLowerCase()))).length;
  const total = runningSubagents + backgroundJobs + pendingApprovals + activeSchedules;
  return { runningSubagents, backgroundJobs, pendingApprovals, activeSchedules, failedSchedules, total, unavailable: [] };
}

interface TaskChipProps {
  icon: typeof Bot;
  label: string;
  count: number;
  tone?: 'brand' | 'danger' | 'neutral';
  onClick?: () => void;
  title?: string;
}

function TaskChip({ icon: Icon, label, count, tone = 'neutral', onClick, title }: TaskChipProps) {
  return <button type="button" disabled={!onClick} onClick={onClick} title={title ?? `${label} ${count}`}
    aria-label={`${label} ${count}${onClick ? '，点击查看' : ''}`}
    className={cn('inline-flex h-6 shrink-0 items-center gap-1 rounded-md px-1.5 text-[11px] font-medium tabular-nums pressable',
      tone === 'brand' ? 'bg-brand-soft text-brand hover:bg-brand/20' : tone === 'danger' ? 'bg-danger-soft text-danger hover:bg-danger/20' : 'bg-sunken text-fg-2 hover:bg-hover',
      !onClick && 'cursor-default')}>
    <Icon size={11} strokeWidth={1.75} aria-hidden="true" />{count > 99 ? '99+' : count}<span className="hidden xl:inline">{label}</span>
  </button>;
}

export interface ActiveTasksBarProps {
  apiBaseUrl?: string;
  connected?: boolean;
  onNavigate?: (kind: ActiveTaskKind) => void;
  pollMs?: number;
  className?: string;
}

/**
 * Aggregate shown while there is work to surface or a source needs attention. Polling is
 * deliberately boring (10s, no overlapping ticks) and every source degrades
 * independently: one failing endpoint leaves the other counts untouched.
 */
export function ActiveTasksBar({ apiBaseUrl, connected = true, onNavigate, pollMs = 10_000, className }: ActiveTasksBarProps) {
  const [summary, setSummary] = useState<ActiveTaskSummary>(EMPTY_ACTIVE_TASK_SUMMARY);
  const [unavailable, setUnavailable] = useState<string[]>([]);
  const [refreshing, setRefreshing] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!apiBaseUrl) return;
    let stopped = false;
    let timer = 0;
    const load = async () => {
      const errors: string[] = [];
      const [tasks, approvals, schedules, jobs] = await Promise.all([
        api<{ tasks?: DiagnosticTask[] }>(apiBaseUrl, '/api/diagnostics/tasks').catch(() => { errors.push('tasks'); return null; }),
        connected ? api<ApprovalSummaryPayload>(apiBaseUrl, '/api/approvals').catch(() => { errors.push('approvals'); return null; }) : Promise.resolve(null),
        api<ScheduleSummaryPayload>(apiBaseUrl, '/api/schedules').catch(() => { errors.push('schedules'); return null; }),
        api<JobListPayload>(apiBaseUrl, '/api/terminal-pty/jobs').catch(() => null),
      ]);
      if (stopped) return;
      setSummary(summarizeActiveTasks({ tasks: tasks?.tasks, approvals, schedules, jobs }));
      setUnavailable(errors);
      setRefreshing(false);
      timer = window.setTimeout(load, Math.max(2_000, pollMs));
    };
    void load();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [apiBaseUrl, connected, pollMs, attempt]);

  const counts = useMemo(() => summary, [summary]);
  const degraded = unavailable.length > 0;
  const quiet = counts.total === 0 && !counts.failedSchedules && !degraded;
  return <section aria-label={t("全局活跃任务")} title={degraded ? `部分任务状态不可用：${unavailable.join('、')}` : '运行中的子代理、后台任务、待决审批与定时任务'}
    className={cn(quiet ? 'sr-only' : 'scroll-contain mx-1 mb-1.5 flex h-7 items-center gap-1.5 overflow-x-auto rounded-lg bg-sunken px-2.5 text-[12px] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden', className)}>
    <span className="flex shrink-0 items-center gap-1.5" aria-live="polite">
      <i aria-hidden="true" className={cn('size-1.5 shrink-0 rounded-full',
        degraded ? 'bg-warn' : counts.total === 0 ? 'bg-fg-3' : 'bg-brand', refreshing && 'motion-safe:animate-pulse')} />
      <span className="text-fg-2">{counts.total === 0 && !degraded ? t("空闲") : counts.total === 0 ? t("状态未知") : t("活跃")}</span>
    </span>
    {counts.runningSubagents > 0 && <TaskChip icon={Bot} label={t("子代理")} count={counts.runningSubagents} tone="brand" onClick={onNavigate ? () => onNavigate('subagents') : undefined} title={t(`${counts.runningSubagents} 个子代理运行中`)} />}
    {counts.backgroundJobs > 0 && <TaskChip icon={ListChecks} label={t("后台任务")} count={counts.backgroundJobs} onClick={onNavigate ? () => onNavigate('jobs') : undefined} title={t(`${counts.backgroundJobs} 个后台任务运行中`)} />}
    {counts.pendingApprovals > 0 && <TaskChip icon={ShieldQuestion} label={t("待审批")} count={counts.pendingApprovals} tone="danger" onClick={onNavigate ? () => onNavigate('approvals') : undefined} title={t(`${counts.pendingApprovals} 个审批等待决定`)} />}
    {counts.activeSchedules > 0 && <TaskChip icon={CalendarClock} label={t("计划任务")} count={counts.activeSchedules} tone={counts.failedSchedules > 0 ? 'danger' : 'neutral'} onClick={onNavigate ? () => onNavigate('schedules') : undefined} title={t(`${counts.activeSchedules} 个计划任务启用${counts.failedSchedules ? `，${counts.failedSchedules} 个最近失败` : ''}`)} />}
    {counts.failedSchedules > 0 && <span className="shrink-0 rounded bg-danger-soft px-1.5 text-[11px] tabular-nums text-danger">{t(`${counts.failedSchedules} 失败`)}</span>}
    {degraded && <button type="button" onClick={() => { setRefreshing(true); setAttempt((value) => value + 1); }} title={t(`以下来源不可用：${unavailable.join('、')}；点击立即重试`)}
      className="pressable ml-auto shrink-0 rounded px-1 text-[11px] text-fg-3 hover:text-fg" aria-label={t(`部分任务状态不可用（${unavailable.join('、')}）`)}>{t("降级")}</button>}
  </section>;
}

export interface SessionListProps {
  conversations: readonly ConversationSummary[];
  activeId?: string;
  running?: readonly string[];
  unread?: readonly string[];
  waiting?: readonly string[];
  activityStatus?: Readonly<Record<string, string>>;
  onOpen: (conversation: ConversationSummary) => void;
  emptyText?: string;
  loading?: boolean;
  maxHeight?: string;
  showBadges?: boolean;
}

/** Compact flat list used by the mobile/search dialog; the main sidebar keeps its rich rows. */
export function SessionList({ conversations, activeId, running = [], unread = [], waiting = [], activityStatus = {}, onOpen, emptyText = t("没有匹配的会话。"), loading = false, maxHeight = 'min(55vh,420px)', showBadges = true }: SessionListProps) {
  if (!conversations.length) {
    return <p className="m-0 px-2 py-3 text-[12px] text-fg-3">{loading ? t("正在加载…") : emptyText}</p>;
  }
  return <div className="scroll-contain overflow-auto" style={{ maxHeight }}>
    {conversations.map((conversation) => {
      const context: SessionFilterContext = {
        archived: Boolean(conversation.archived),
        running: running.includes(conversation.id),
        unread: unread.includes(conversation.id),
        waiting: waiting.includes(conversation.id),
        activityStatus: activityStatus[conversation.id],
      };
      const badges = showBadges ? sessionBadges(context) : [];
      const title = conversation.title || t("新对话");
      const stamp = conversation.updated_at;
      const relative = relativeSessionTime(stamp);
      return <button key={conversation.id} type="button" onClick={() => onOpen(conversation)}
        aria-current={conversation.id === activeId ? 'page' : undefined}
        className={cn('flex h-8 w-full min-w-0 items-center gap-2 rounded-lg px-2.5 text-left text-[13px] text-fg-2 hover:bg-hover hover:text-fg', conversation.id === activeId && 'bg-selected text-fg')}>
        <MessageSquare size={14} strokeWidth={1.75} className="shrink-0 text-fg-3" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate text-[13px]" title={title}>{title}</span>
        {relative && <time className="shrink-0 tabular-nums text-[11.5px] text-fg-3" dateTime={stamp}>{relative}</time>}
        {badges.map((badge) => <span key={badge.kind} className={cn('shrink-0 whitespace-nowrap rounded px-1 text-[10px] tabular-nums',
          badge.tone === 'brand' ? 'bg-brand-soft text-brand' : badge.tone === 'danger' ? 'bg-danger-soft text-danger' : 'bg-ok-soft text-ok')}>{badge.short}</span>)}
      </button>;
    })}
  </div>;
}