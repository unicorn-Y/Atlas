import { t } from '../services/i18n';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode, type MutableRefObject } from 'react';
import { Virtuoso, type StateSnapshot, type VirtuosoHandle } from 'react-virtuoso';
import { ArrowDown, BookOpenText, History, ListChecks, Search } from 'lucide-react';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import { useAtlasStore } from '../store/useAtlasStore';
import { useConversationProjectionFeed } from '../store/useConversationProjection';
import { TimelineRow } from './ConversationActivity';
import { ConversationNodeRenderer } from './conversation/ConversationNodeRenderer';
import ConversationMessage from './ConversationMessage';
import Mark from './Mark';
import { aggregateJournalHooksByTurn, attachHistoryResult, historyStep, todoEditNotice, type SessionJournalRow, type Step, type TimelineItem } from './timeline';
import { extractSentMedia, messageText, type SentMediaItem } from './media/SentMediaGallery';
import TurnHookSummary from './hooks/TurnHookSummary';
import { api } from '../services/api';
import { structuredComponent } from './StructuredComponentCard';
import { isTodoEdit } from './runInsights';
import { Button } from '../ui/Button';
import { loadBindings, matchShortcut } from '../services/shortcuts';
import { clearConversationHighlights, ConversationSearch, findConversationMatches, highlightConversationRow } from './conversation-search/ConversationSearch';
import type { ConversationSearchRow } from './conversation-search/ConversationSearch';
import type { InspectorTab } from '../shell/Inspector';
import type { AgentEvent } from '../../types/runtime';
import { settingsForMode, ThreadClassGroup, ThreadPresentationControls, THREAD_CLASSES, useThreadPresentationSettings, type ThreadClassId, type ThreadPresentationMode } from './ThreadPresentation';
import ComputerUseTrail from './ComputerUseTrail';
import ConversationTrajectory from './ConversationTrajectory';
import FeedbackHost from './message-actions/FeedbackHost';
import { ConversationSlotOutlet } from '../shell/slots';
import { transcriptWindowStart, TRANSCRIPT_WINDOW_BUDGET } from './renderWeight';

/** Bounded LRU of virtual list snapshots; pane/workspace churn must not retain every transcript forever. */
export class BoundedScrollStateCache<T> {
  private readonly states = new Map<string, T>();
  constructor(private readonly capacity = 50) {}
  get size(): number { return this.states.size; }
  has(key: string): boolean { return this.states.has(key); }
  get(key: string): T | undefined {
    const value = this.states.get(key);
    if (value === undefined) return undefined;
    this.states.delete(key);
    this.states.set(key, value);
    return value;
  }
  set(key: string, value: T): void {
    this.states.delete(key);
    this.states.set(key, value);
    while (this.states.size > Math.max(1, this.capacity)) {
      const oldest = this.states.keys().next().value;
      if (oldest === undefined) break;
      this.states.delete(oldest);
    }
  }
  delete(key: string): void { this.states.delete(key); }
}
export function createScrollStateKey(workspace: string, pane: string, session: string, view: string): string {
  return JSON.stringify([JSON.stringify([workspace, pane, view]), session || 'draft']);
}
const savedScrollStates = new BoundedScrollStateCache<StateSnapshot>();
function saveScrollSnapshot(key: string, state: StateSnapshot): void { savedScrollStates.set(key, state); }
function readScrollSnapshot(key: string): StateSnapshot | undefined { return savedScrollStates.get(key); }
/** 向上翻页会在头部插入行；每个会话记住已插入多少行，滚动锚点和恢复的存档才不会错位。 */
const INITIAL_ITEM_INDEX = 1_000_000;

const EMPTY_EVENTS: AgentEvent[] = [];
/** 长会话按块懒渲染：每次先挂最近这么多条历史，往上翻再分块补 80 条。 */
const HISTORY_RENDER_CHUNK = 80;

/** 合并后的列表行：历史消息 + 实时时间线 + 头尾占位，交给一个 Virtuoso 实例统一虚拟化。 */
type ThreadRow =
  | { kind: 'load-earlier'; id: string }
  | { kind: 'history-chunk'; id: string; count: number }
  | { kind: 'truncated'; id: string; count: number }
  | { kind: 'history'; id: string; message: ConversationMessageData; continued?: boolean; text?: string; media?: SentMediaItem[] }
  | { kind: 'unreadable'; id: string; messageType: string }
  | { kind: 'subtask'; id: string; activity: Record<string, unknown> }
  | { kind: 'recap'; id: string; summary: string; createdAt: string }
  | { kind: 'empty'; id: string }
  | { kind: 'timeline'; id: string; item: TimelineItem; firstInTurn: boolean; last: boolean; /** Media the live prompt carried; only set for the run's own user row. */ media?: SentMediaItem[] };

type ThreadDisplayRow =
  | { kind: 'row'; id: string; row: ThreadRow }
  | { kind: 'category'; id: string; classId: ThreadClassId; rows: ThreadRow[]; grouped: boolean };

function timelineClass(item: TimelineItem): ThreadClassId {
  switch (item.kind) {
    case 'user': case 'reply': return 'messages';
    case 'reasoning': return 'model';
    case 'steps': case 'group': return 'tools';
    case 'approval': case 'question': case 'trust': case 'foreground': case 'handoff': return 'approvals';
    case 'plan': return 'plans';
    case 'checks': case 'review': case 'lsp': return 'checks';
    case 'component': return 'messages';
    case 'extension': return 'messages';
    case 'hooks': return 'status';
    case 'artifact': case 'done': return 'files';
    case 'cancelled': case 'notice': case 'failed': return 'status';
  }
}

function pendingInteraction(row: ThreadRow, answers: Record<string, string | undefined>): boolean {
  if (row.kind !== 'timeline') return false;
  const item = row.item;
  switch (item.kind) {
    case 'foreground':
    case 'handoff':
    case 'approval':
      return true;
    case 'question':
    case 'plan':
    case 'trust': {
      const eventId = String(item.event.data.event_id ?? item.event.id);
      return answers[eventId] === undefined;
    }
    default:
      return false;
  }
}

function hasPendingRunInteraction(events: readonly AgentEvent[], answers: Record<string, string | undefined>): boolean {
  const pending = new Set<string>();
  for (const event of events) {
    const interactionId = typeof event.data.approval_id === 'string' ? event.data.approval_id : event.id;
    if (event.type === 'approval.required' || event.type === 'input.required' || event.type === 'run.plan.proposed'
      || event.type === 'rules.trust_required' || event.type === 'computer.foreground_required' || event.type === 'browser.handoff_required') {
      if ((event.type !== 'input.required' && event.type !== 'run.plan.proposed' && event.type !== 'rules.trust_required')
        || answers[event.id] === undefined) pending.add(interactionId);
    } else if (event.type === 'approval.responded') {
      const responded = typeof event.data.approval_id === 'string' ? event.data.approval_id
        : typeof event.data.event_id === 'string' ? event.data.event_id : event.id;
      pending.delete(responded);
    } else if (event.type === 'computer.foreground_resumed' || event.type === 'computer.foreground_denied' || event.type === 'browser.handoff_resolved') {
      pending.clear();
    } else if (event.type === 'run.completed' || event.type === 'run.failed' || event.type === 'run.cancelled') pending.clear();
  }
  return pending.size > 0;
}

function presentRows(rows: ThreadRow[], settings: ReturnType<typeof useThreadPresentationSettings>[0], answers: Record<string, string | undefined>): ThreadDisplayRow[] {
  const visible = rows.filter((row) => {
    if (row.kind !== 'timeline') return true;
    const classId = timelineClass(row.item);
    return settings.show[classId] || pendingInteraction(row, answers);
  });
  const output: ThreadDisplayRow[] = [];
  let group: ThreadRow[] = [];
  let groupClass: ThreadClassId | null = null;
  const flush = () => {
    if (!group.length || !groupClass) return;
    output.push({ kind: 'category', id: `category-${groupClass}-${group[0].id}`, classId: groupClass, rows: group, grouped: true });
    group = [];
    groupClass = null;
  };
  for (const row of visible) {
    if (row.kind !== 'timeline') {
      flush();
      output.push({ kind: 'row', id: row.id, row });
      continue;
    }
    const isPending = pendingInteraction(row, answers);
    if (isPending) {
      flush();
      output.push({ kind: 'row', id: row.id, row });
      continue;
    }
    const classId = timelineClass(row.item);
    if (settings.groupByClass) {
      if (groupClass !== classId) flush();
      groupClass = classId;
      group.push(row);
    } else if (settings.collapsed[classId]) {
      flush();
      output.push({ kind: 'category', id: `category-${classId}-${row.id}`, classId, rows: [row], grouped: false });
    } else {
      flush();
      output.push({ kind: 'row', id: row.id, row });
    }
  }
  flush();
  return output;
}

const OMIT_SEARCH_KEYS = new Set(['id', 'kind', 'timestamp', 'startedAt', 'endedAt', 'imagePreview', 'preview']);

function collectSearchText(value: unknown, output: string[], key = '') {
  if (OMIT_SEARCH_KEYS.has(key)) return;
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
    const text = String(value).trim();
    if (text) output.push(text);
    return;
  }
  if (Array.isArray(value)) {
    for (const item of value) collectSearchText(item, output);
    return;
  }
  if (!value || typeof value !== 'object') return;
  for (const [childKey, child] of Object.entries(value)) collectSearchText(child, output, childKey);
}

function searchTextForRow(row: ThreadRow): string {
  if (row.kind === 'history') return row.text ?? (typeof row.message.content === 'string' ? row.message.content : '');
  if (row.kind !== 'timeline') return '';
  const values: string[] = [];
  collectSearchText(row.item, values);
  return values.join('\n');
}

function placeThreadRect(parent: HTMLDivElement, rect: DOMRect, offset: number): boolean {
  const delta = rect.top - parent.getBoundingClientRect().top - offset;
  const to = Math.max(0, Math.min(parent.scrollHeight - parent.clientHeight, parent.scrollTop + delta));
  if (Math.abs(to - parent.scrollTop) <= 2) return true;
  parent.scrollTop = to;
  return false;
}

/** Wait for Virtuoso to mount and measure the destination after paging or changing views. */
function revealThreadRow(handle: VirtuosoHandle, parent: HTMLDivElement, index: number, rowId: string,
  place: (root: HTMLElement) => boolean, onSettled: () => void) {
  let frame = 0;
  let attempts = 0;
  let steady = 0;
  const selector = '[data-thread-row="' + CSS.escape(rowId) + '"]';
  const locate = () => {
    const root = parent.querySelector<HTMLElement>(selector);
    steady = root && place(root) ? steady + 1 : 0;
    if ((steady >= 5 && attempts >= 12) || attempts >= 90) { onSettled(); return; }
    if (!root && attempts % 12 === 0) handle.scrollToIndex({ index, align: 'center', behavior: 'auto' });
    attempts++;
    frame = requestAnimationFrame(locate);
  };
  frame = requestAnimationFrame(locate);
  return () => cancelAnimationFrame(frame);
}

/** Keep the end in view while the virtual list measures newly mounted rows. */
function settleThreadBottom(parent: HTMLDivElement) {
  let frame = 0;
  let attempts = 0;
  let steady = 0;
  let height = -1;
  const input = new AbortController();
  const release = () => { cancelAnimationFrame(frame); input.abort(); };
  for (const type of ['wheel', 'pointerdown', 'keydown']) parent.addEventListener(type, release, { signal: input.signal });
  const place = () => {
    const nextHeight = parent.scrollHeight;
    parent.scrollTop = nextHeight;
    steady = nextHeight === height ? steady + 1 : 0;
    height = nextHeight;
    if (attempts++ < 36 && (attempts < 12 || steady < 5)) frame = requestAnimationFrame(place);
    else release();
  };
  frame = requestAnimationFrame(place);
  return release;
}

export interface MessageThreadProps {
  /** 历史消息（已按分叉备注排好序、去掉当前运行那一轮）。 */
  history: ConversationMessageData[];
  componentSelections?: Record<string, string>;
  username: string;
  /** 允许改写历史（运行已结束）时，历史消息的悬浮操作按钮。 */
  historyActions: (message: ConversationMessageData) => ReactNode;
  /** 空会话的占位（「这次要做什么？」）；条件由 App 判断，null 表示不显示。 */
  emptyState: ReactNode;
  /** 底部区域：重试提示、错误提示等，跟随在时间线后面。 */
  footerNote: ReactNode;
  /** 滚动容器 ref，交给 App 的 TimelineNav 等复用。 */
  threadRef: MutableRefObject<HTMLDivElement | null>;
  /** 任务面板跳转。 */
  setTab: (tab: InspectorTab) => void;
  /** X2 交接卡「在浏览器面板打开」：带网址打开浏览器面板。 */
  onOpenBrowser?: (url: string) => void;
  focusMode?: boolean;
  focusSummary?: string;
  tuiFullscreen?: boolean;
  onToast?: (message: string) => void;
  /** Inline images can add an annotation-composited PNG back to the composer. */
  onAttachAnnotatedImage?: (pngDataUrl: string) => void | boolean;
}

export default function MessageThread({ history: historyProp, componentSelections = {}, username, historyActions, emptyState, footerNote, threadRef, setTab, onOpenBrowser, focusMode = false, focusSummary = '', tuiFullscreen = false, onToast, onAttachAnnotatedImage }: MessageThreadProps) {
  const [conversationView, setConversationView] = useState<'chat' | 'trajectory'>('chat');
  // 窄选择器：只有当前会话的运行事件/正文变化才重渲染这里，别的会话流式输出不打扰。
  const conversationId = useAtlasStore((state) => state.activeConversationId);
  const workspaceKey = useAtlasStore((state) => state.conversations.find((item) => item.id === state.activeConversationId)?.workspace ?? state.draftWorkspace ?? '');
  const activeRunId = useAtlasStore((state) => state.activeRunId);
  const activeRun = useAtlasStore((state) => state.runs.find((run) => run.id === state.activeRunId));
  // The conversation projection is the render input for the transcript: the feed writes the
  // snapshot on conversation switch/history load, appendEvent folds later WS events as deltas.
  const projection = useConversationProjectionFeed({ conversationId, messages: historyProp, run: activeRun });
  const projectedHistory = useMemo(
    () => projection.messages.map((entry) => entry.message),
    [projection.messages],
  );
  // Until the first snapshot (first render of a conversation) fall back to the caller's history.
  const history = projection.hasSnapshot ? projectedHistory : historyProp;
  // The live run's own user row echoes the media captured in runPrompts, using the same gallery as history.
  const livePromptMedia = useAtlasStore((state) => state.activeRunId ? state.runPrompts[state.activeRunId]?.media : undefined);
  const liveSentMedia = useMemo(
    () => livePromptMedia?.length ? extractSentMedia([], { images: livePromptMedia }) : [],
    [livePromptMedia],
  );
  const events = activeRun?.events ?? EMPTY_EVENTS;
  const truncatedCount = activeRun?.eventsTruncated ? (activeRun.droppedEventCount ?? 0) : 0;
  const runStatus = activeRun?.status;
  const working = useAtlasStore((state) => state.busy && !state.paused);
  const maintenanceBusy = useAtlasStore((state) => state.backendStarting || state.initBusy || state.initApplying);
  const answers = useAtlasStore((state) => state.answers);
  const apiBaseUrl = useAtlasStore((state) => state.apiBaseUrl);
  const connected = useAtlasStore((state) => state.connected);
  const profiles = useAtlasStore((state) => state.profiles);
  const hasEarlier = useAtlasStore((state) => state.messagesHasEarlier[conversationId] ?? false);
  const loadingEarlier = useAtlasStore((state) => state.loadingEarlierConversationId === conversationId);
  const loading = useAtlasStore((state) => state.loadingMessagesConversationId === conversationId && Boolean(conversationId));
  const loadEarlier = useAtlasStore((state) => state.loadEarlier);

  // Hook executions are streamed live; the durable journal is what a reopened
  // conversation reads. Load it beside the stored messages and aggregate it
  // per turn for the history footer.
  const [historyHookRows, setHistoryHookRows] = useState<SessionJournalRow[]>([]);
  useEffect(() => {
    let cancelled = false;
    setHistoryHookRows([]);
    if (!conversationId || !apiBaseUrl) return () => { cancelled = true; };
    void api<SessionJournalRow[]>(
      apiBaseUrl,
      `/api/conversations/${encodeURIComponent(conversationId)}/session-events?kind=hook.ran&limit=200`,
    ).then((rows) => {
      if (!cancelled) setHistoryHookRows(Array.isArray(rows) ? rows : []);
    }).catch(() => {
      // History decoration must never break the transcript.
      if (!cancelled) setHistoryHookRows([]);
    });
    return () => { cancelled = true; };
  }, [apiBaseUrl, conversationId]);
  const historyHookAggregates = useMemo(() => {
    const older = historyHookRows.filter((row) => {
      const payload = row.payload && typeof row.payload === 'object' && !Array.isArray(row.payload)
        ? row.payload as Record<string, unknown> : {};
      // The active run renders its own live anchor; its journal rows must not
      // duplicate it in the history section.
      const turn = String(payload.turn_id ?? payload.run_id ?? '');
      return !activeRunId || turn !== activeRunId;
    });
    return aggregateJournalHooksByTurn(older);
  }, [activeRunId, historyHookRows]);

  const [scrollParent, setScrollParent] = useState<HTMLDivElement | null>(null);
  const [scrollSpeed, setScrollSpeed] = useState(() => {
    try {
      const value = Number(localStorage.getItem('atlas.preference.scroll-speed'));
      return Number.isFinite(value) && value >= 0.25 && value <= 3 ? value : 1;
    } catch { return 1; }
  });
  const [presentation, setPresentation] = useThreadPresentationSettings();
  const [searchOpen, setSearchOpen] = useState(false);
  const [atLatest, setAtLatest] = useState(true);
  const positionedListRef = useRef('');
  const releaseLatestRef = useRef<(() => void) | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [activeSearchKey, setActiveSearchKey] = useState<string | null>(null);
  const [searchHistoryLoading, setSearchHistoryLoading] = useState(false);
  const [searchHistoryIncomplete, setSearchHistoryIncomplete] = useState(false);
  const [externalJump, setExternalJump] = useState<{ conversationId: string; rowId: string } | null>(null);
  const virtuosoRef = useRef<VirtuosoHandle>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const searchButtonRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const historyLoadAttemptRef = useRef<string | null>(null);
  const searchTargetRef = useRef('');
  const paneKey = typeof scrollParent?.closest === 'function' ? scrollParent.closest<HTMLElement>('[data-pane-id]')?.dataset.paneId ?? 'main' : 'main';
  const scrollView = JSON.stringify([conversationView, searchOpen ? 'search' : JSON.stringify(presentation)]);
  const scrollStateKey = createScrollStateKey(workspaceKey, paneKey, conversationId, scrollView);
  const previousScrollIdentity = useRef({ conversationId, workspaceKey, paneKey, scrollView });
  const [scrollRestoreRevision, setScrollRestoreRevision] = useState(0);
  useLayoutEffect(() => {
    const previous = previousScrollIdentity.current;
    if (!previous.conversationId && conversationId && previous.workspaceKey === workspaceKey && previous.paneKey === paneKey) {
      const draftKey = createScrollStateKey(previous.workspaceKey, previous.paneKey, '', previous.scrollView);
      const conversationKey = createScrollStateKey(workspaceKey, paneKey, conversationId, scrollView);
      const draftState = savedScrollStates.get(draftKey);
      if (draftState && !savedScrollStates.has(conversationKey)) {
        saveScrollSnapshot(conversationKey, draftState);
        savedScrollStates.delete(draftKey);
        setScrollRestoreRevision((revision) => revision + 1);
      }
    }
    previousScrollIdentity.current = { conversationId, workspaceKey, paneKey, scrollView };
  }, [conversationId, paneKey, scrollView, workspaceKey]);
  const lastAnnouncedReplyRef = useRef<{ conversationId: string; eventId: string } | null>(null);
  const [screenReaderAnnouncement, setScreenReaderAnnouncement] = useState('');
  const previousList = useRef({ key: '', firstHistoryId: '', anchorIndex: 0, firstItemIndex: INITIAL_ITEM_INDEX });
  const bindScrollParent = useCallback((element: HTMLDivElement | null) => {
    threadRef.current = element;
    setScrollParent(element);
  }, [threadRef]);

  useEffect(() => {
    const onSpeed = (event: Event) => {
      const value = (event as CustomEvent<unknown>).detail;
      if (typeof value === 'number' && Number.isFinite(value)) setScrollSpeed(Math.min(3, Math.max(0.25, value)));
    };
    window.addEventListener('atlas:scroll-speed', onSpeed);
    return () => window.removeEventListener('atlas:scroll-speed', onSpeed);
  }, []);

  useEffect(() => {
    if (!scrollParent || scrollSpeed === 1) return;
    const onWheel = (event: WheelEvent) => {
      // Keep browser zoom and horizontal/modified gestures native; normalize legacy line/page wheels.
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.deltaY === 0) return;
      const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16
        : event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? scrollParent.clientHeight : 1;
      event.preventDefault();
      scrollParent.scrollBy({ top: event.deltaY * unit * scrollSpeed, behavior: 'auto' });
    };
    scrollParent.addEventListener('wheel', onWheel, { passive: false });
    return () => scrollParent.removeEventListener('wheel', onWheel);
  }, [scrollParent, scrollSpeed]);

  useEffect(() => {
    const onMessage = (event: Event) => {
      const detail = (event as CustomEvent<{ conversationId?: string; messageId?: string }>).detail;
      if (detail?.conversationId && detail.messageId) setExternalJump({ conversationId: detail.conversationId, rowId: 'h-' + detail.messageId });
    };
    const onRow = (event: Event) => {
      const detail = (event as CustomEvent<{ conversationId?: string; rowId?: string }>).detail;
      if (detail?.conversationId && detail.rowId) setExternalJump({ conversationId: detail.conversationId, rowId: detail.rowId });
    };
    window.addEventListener('atlas:jump-message', onMessage);
    window.addEventListener('atlas:jump-thread-row', onRow);
    return () => {
      window.removeEventListener('atlas:jump-message', onMessage);
      window.removeEventListener('atlas:jump-thread-row', onRow);
    };
  }, []);

  // The projection already holds the normalized timeline; this memo only applies the focus-mode
  // compaction on top. Deltas update projection.timeline, never this component's render pass.
  const timelineItems = useMemo<readonly TimelineItem[]>(() => {
    const items = projection.timeline;
    if (!focusMode || !working) return focusMode ? [] : items;
    const compact: TimelineItem[] = items.filter((item) => item.kind === 'user' || item.kind === 'reply');
    const userIndex = compact.reduce((found, item, index) => item.kind === 'user' ? index : found, -1);
    const insertAt = compact.findIndex((item, index) => index > userIndex && item.kind === 'reply');
    compact.splice(insertAt < 0 ? compact.length : insertAt, 0, { kind: 'notice', id: 'focus-summary', tone: 'switch', text: focusSummary || t("正在处理当前请求") });
    return compact;
  }, [focusMode, focusSummary, projection.timeline, working]);
  // The placeholder only covers the gap before anything streams; once thinking text arrives the
  // reasoning row takes over (keeping both stacked them on top of each other).
  const hasPendingInteraction = runStatus === 'waiting' || hasPendingRunInteraction(events, answers);
  const thinking = working && !maintenanceBusy && !hasPendingInteraction && !events.some((event) => event.type === 'message.delta' || event.type === 'tool.started' || event.type === 'tool.preparing'
    || (event.type === 'run.status' && event.data.status === 'reasoning' && typeof event.data.text === 'string' && event.data.text.trim().length > 0));

  // TimelineRow 需要的 store：动作函数恒定，响应式字段（answers/profiles）单独订阅后合入。
  const activityStore = useMemo(() => ({ ...useAtlasStore.getState(), answers, profiles }), [answers, profiles]);

  // 长会话不一次构造/渲染全部历史行：每个会话记住自己的渲染预算，默认最近 80 条；
  // 搜索和外部跳转需要全量时自动放宽，用户也可以点“显示更早”按 80 条补一档。
  const historyBudgetByConversation = useRef(new Map<string, number>());
  const historyBudget = historyBudgetByConversation.current.get(conversationId) ?? HISTORY_RENDER_CHUNK;
  const [, setHistoryBudgetVersion] = useState(0);
  const growHistoryBudget = useCallback((next: number) => {
    const current = historyBudgetByConversation.current.get(conversationId) ?? HISTORY_RENDER_CHUNK;
    if (next <= current) return;
    historyBudgetByConversation.current.set(conversationId, next);
    setHistoryBudgetVersion((version) => version + 1);
  }, [conversationId]);
  const countHidden = focusMode ? 0 : Math.max(0, history.length - historyBudget);
  const renderWeightBudget = TRANSCRIPT_WINDOW_BUDGET * Math.max(1, Math.ceil(historyBudget / HISTORY_RENDER_CHUNK));
  const weightHidden = focusMode ? 0 : transcriptWindowStart(history, renderWeightBudget);
  const hiddenHistoryCount = Math.max(countHidden, weightHidden);
  const visibleHistory = useMemo(
    () => hiddenHistoryCount > 0 ? history.slice(hiddenHistoryCount) : history,
    [hiddenHistoryCount, history],
  );
  useEffect(() => {
    const jumpTarget = externalJump?.conversationId === conversationId ? externalJump.rowId : '';
    if (!searchOpen && !jumpTarget) return;
    if (searchOpen || history.some((message) => 'h-' + message.id === jumpTarget)) growHistoryBudget(history.length);
  }, [conversationId, externalJump, growHistoryBudget, history, searchOpen]);

  const selectedComponents = useMemo(() => {
    const selections = new Map<string, string>(Object.entries(componentSelections));
    for (const message of history) {
      if (!message || typeof message !== 'object' || message.role !== 'user' || typeof message.content !== 'string') continue;
      const match = /^结构化卡片 \[([^\]]+)\]「[^」]*」选择：([^\n]+)/.exec(message.content);
      if (match) selections.set(match[1], match[2]);
    }
    return selections;
  }, [componentSelections, history]);

  const historyRows = useMemo<ThreadRow[]>(() => {
    const rows: ThreadRow[] = [];
    if (hasEarlier && !focusMode) rows.push({ kind: 'load-earlier', id: 'load-earlier' });
    if (truncatedCount > 0 && !focusMode) rows.push({ kind: 'truncated', id: 'truncated', count: truncatedCount });
    if (hiddenHistoryCount > 0 && !focusMode) rows.push({ kind: 'history-chunk', id: 'history-chunk', count: hiddenHistoryCount });
    // Stored turns: text replies stay messages; tool calls and their results fold into the same
    // compact step track the live view uses, so reopened chats don't show empty "Atlas" headers.
    let historyHeaded = false;
    let pending: Step[] = [];
    const stepsById = new Map<string, Step>();
    const componentRows = new Map<string, number>();
    const flushSteps = () => {
      if (!pending.length) return;
      const id = `hs-${pending[0].id}`;
      rows.push({ kind: 'timeline', id, item: { kind: 'steps', id, steps: pending }, firstInTurn: !historyHeaded, last: false });
      historyHeaded = true;
      pending = [];
    };
    // History keeps no thinking timestamps; the gap since the previous message (the model call that
    // produced this reply) stands in for "思考 · 持续了 N 秒".
    let previousAt = '';
    for (const [messageIndex, message] of visibleHistory.entries()) {
      if (!message || typeof message !== 'object') {
        flushSteps();
        rows.push({ kind: 'unreadable', id: `unreadable-row-${messageIndex}`, messageType: '未知' });
        continue;
      }
      const unreadableId = `unreadable-${String(message.id ?? `row-${messageIndex}`)}`;
      const metadata = (message.metadata && typeof message.metadata === 'object' ? message.metadata : {}) as Record<string, unknown>;
      const createdAt = message.created_at ?? '';
      const startedAt = previousAt;
      previousAt = createdAt || previousAt;
      const rawContent: unknown = message.content;
      const textContent = messageText(rawContent);
      // Multimodal user turns keep their prompt in text blocks and their images in
      // image_url blocks. Treat that shape as readable instead of dropping the row.
      const sentMedia = message.role === 'user' ? extractSentMedia(rawContent, metadata) : [];
      if (typeof rawContent !== 'string') {
        const readableUserMedia = message.role === 'user' && Array.isArray(rawContent) && Boolean(textContent || sentMedia.length);
        if (!readableUserMedia) {
          flushSteps();
          rows.push({ kind: 'unreadable', id: unreadableId, messageType: String(message.role || '未知') });
          continue;
        }
      }
      if (message.role === 'system' && metadata.display_kind === 'subtask_activity') {
        flushSteps();
        const activity = metadata.activity;
        if (activity && typeof activity === 'object' && !Array.isArray(activity)) {
          const id = `subtask-${message.id}`;
          rows.push({ kind: 'subtask', id, activity: activity as Record<string, unknown> });
          historyHeaded = true;
        } else {
          rows.push({ kind: 'unreadable', id: unreadableId, messageType: 'system:subtask_activity' });
        }
        continue;
      }
      if (message.role === 'system' && metadata.display_kind === 'auto_recap') {
        flushSteps();
        rows.push({ kind: 'recap', id: message.id, summary: message.content, createdAt });
        historyHeaded = true;
        continue;
      }
      if (message.role === 'system' && metadata.display_kind === 'structured_component') {
        flushSteps();
        const componentData = metadata.component;
        if (!componentData || typeof componentData !== 'object' || Array.isArray(componentData)) {
          rows.push({ kind: 'unreadable', id: unreadableId, messageType: 'system:structured_component' });
          continue;
        }
        const event: AgentEvent = { id: message.id, runId: String(metadata.run_id ?? ''), sequence: Number(metadata.sequence ?? 0), type: 'component.push', timestamp: createdAt, data: componentData as Record<string, unknown> };
        const component = structuredComponent(event);
        if (!component) {
          rows.push({ kind: 'unreadable', id: unreadableId, messageType: 'system:structured_component' });
          continue;
        }
        component.selectedLabel = selectedComponents.get(component.id);
        const item: TimelineItem = { kind: 'component', id: message.id, component };
        const prior = componentRows.get(component.id);
        if (prior === undefined) {
          componentRows.set(component.id, rows.length);
          rows.push({ kind: 'timeline', id: `hc-${component.id}`, item, firstInTurn: !historyHeaded, last: false });
        } else {
          rows[prior] = { kind: 'timeline', id: `hc-${component.id}`, item, firstInTurn: false, last: false };
        }
        historyHeaded = true;
        continue;
      }
      if (message.role === 'system' && metadata.display_kind === 'agent_canvas') continue;
      if (message.role === 'tool') {
        const step = stepsById.get(String(metadata.tool_call_id ?? ''));
        if (step) attachHistoryResult(step, message.content, metadata, createdAt);
        else {
          flushSteps();
          rows.push({ kind: 'unreadable', id: unreadableId, messageType: 'tool' });
        }
        continue;
      }
      if (message.role !== 'user' && message.role !== 'assistant' && message.role !== 'system') {
        flushSteps();
        rows.push({ kind: 'unreadable', id: unreadableId, messageType: String(message.role || '未知') });
        continue;
      }
      if (message.role === 'assistant') {
        const calls = Array.isArray(metadata.tool_calls) ? metadata.tool_calls : [];
        const reasoning = typeof metadata.reasoning === 'string' ? metadata.reasoning
          : typeof metadata.reasoning_content === 'string' ? metadata.reasoning_content : '';
        if (reasoning.trim()) {
          flushSteps();
          const id = `hr-${message.id}`;
          rows.push({ kind: 'timeline', id, item: { kind: 'reasoning', id, text: reasoning, eventCount: 1, truncated: false, source: 'history',
            ...(startedAt && createdAt ? { startedAt, endedAt: createdAt } : {}) }, firstInTurn: !historyHeaded, last: false });
          historyHeaded = true;
        }
        if (message.content.trim()) {
          flushSteps();
          rows.push({ kind: 'history', id: `h-${message.id}`, message, continued: historyHeaded });
          historyHeaded = true;
        }
        for (const call of calls) {
          const step = historyStep(call, createdAt);
          if (!step) continue;
          pending.push(step);
          stepsById.set(step.id, step);
        }
        continue;
      }
      flushSteps();
      if (message.role === 'user') historyHeaded = false;
      rows.push({ kind: 'history', id: `h-${message.id}`, message,
        ...(typeof rawContent === 'string' ? {} : { text: textContent }),
        ...(sentMedia.length ? { media: sentMedia } : {}) });
    }
    flushSteps();
    // Durable hook history lives in the session journal, not in messages. One
    // footer anchor per recorded turn keeps a reopened chat readable; the
    // active run (if any) is streamed live and excluded above.
    if (history.length && historyHookAggregates.length) {
      for (const [index, aggregate] of historyHookAggregates.entries()) {
        const id = `history-hooks-${index}`;
        rows.push({ kind: 'timeline', id, item: { kind: 'hooks', id, aggregate }, firstInTurn: false, last: false });
      }
    }
    return rows;
  }, [visibleHistory, hiddenHistoryCount, hasEarlier, truncatedCount, focusMode, selectedComponents,
    history.length, historyHookAggregates]);

  // Streaming deltas only change `timelineItems`; the stored history rows are reused instead of
  // rebuilding the whole 200+ turn transcript on every token.
  const timelineRows = useMemo<ThreadRow[]>(() => {
    const rows: ThreadRow[] = [];
    // Each Atlas turn shows its header once; later steps and replies in the same turn hang beneath it.
    let headed = false;
    for (let index = 0; index < timelineItems.length; index++) {
      const original = timelineItems[index];
      const item: TimelineItem = original.kind === 'component' && selectedComponents.has(original.component.id)
        ? { ...original, component: { ...original.component, selectedLabel: selectedComponents.get(original.component.id) } }
        : original;
      if (item.kind === 'user') headed = false;
      const firstInTurn = item.kind !== 'user' && !headed;
      if (item.kind !== 'user') headed = true;
      const media = item.kind === 'user' && !item.steered && liveSentMedia.length ? liveSentMedia : undefined;
      rows.push({ kind: 'timeline', id: `t-${item.id}`, item, firstInTurn, last: index === timelineItems.length - 1, ...(media ? { media } : {}) });
    }
    return rows;
  }, [liveSentMedia, selectedComponents, timelineItems]);

  const rows = useMemo<ThreadRow[]>(() => {
    const output = [...historyRows];
    if (!history.length && !timelineItems.length && !loading && emptyState) output.push({ kind: 'empty', id: 'empty' });
    output.push(...timelineRows);
    return output;
  }, [emptyState, history.length, historyRows, loading, timelineItems.length, timelineRows]);

  const hasReasoning = rows.some((row) => row.kind === 'timeline' && row.item.kind === 'reasoning' && row.item.text.trim().length > 0);

  const displayRows = useMemo(() => searchOpen
    ? rows.map((row) => ({ kind: 'row' as const, id: row.id, row }))
    : presentRows(rows, presentation, answers), [answers, presentation, rows, searchOpen]);
  useEffect(() => {
    if (!externalJump || externalJump.conversationId !== conversationId) return;
    if (conversationView === 'trajectory') {
      setConversationView('chat');
      return;
    }
    const index = displayRows.findIndex((entry) => entry.kind === 'row'
      ? entry.id === externalJump.rowId
      : entry.rows.some((row) => row.id === externalJump.rowId));
    const handle = virtuosoRef.current;
    if (index < 0 || !handle || !scrollParent) return;
    return revealThreadRow(handle, scrollParent, index, externalJump.rowId, (root) => {
      const details = root.closest('details[data-timeline-class]') as HTMLDetailsElement | null;
      if (details) details.open = true;
      const message = root.firstElementChild;
      if (!(message instanceof HTMLElement)) return false;
      const area = scrollParent.getBoundingClientRect();
      const rect = message.getBoundingClientRect();
      if (!rect.height) return false;
      const offset = Math.max(16, (area.height - rect.height) / 2);
      return placeThreadRect(scrollParent, rect, offset);
    }, () => setExternalJump(null));
  }, [conversationId, conversationView, displayRows, externalJump, scrollParent]);
  const latestCompletedEvent = useMemo(() => [...events].reverse().find((event) => event.type === 'message.completed'), [events]);

  useEffect(() => {
    const previous = lastAnnouncedReplyRef.current;
    if (!previous || previous.conversationId !== conversationId) {
      lastAnnouncedReplyRef.current = { conversationId, eventId: latestCompletedEvent?.id ?? '' };
      setScreenReaderAnnouncement('');
      return;
    }
    if (latestCompletedEvent?.id && latestCompletedEvent.id !== previous.eventId) {
      lastAnnouncedReplyRef.current = { conversationId, eventId: latestCompletedEvent.id };
      setScreenReaderAnnouncement(typeof latestCompletedEvent.data.content === 'string' ? latestCompletedEvent.data.content : '已收到回复');
    }
  }, [conversationId, latestCompletedEvent]);

  const searchableRows = useMemo<ConversationSearchRow[]>(() => rows.flatMap((row) => {
    if (row.kind !== 'history' && row.kind !== 'timeline') return [];
    return [{ id: row.id, text: searchTextForRow(row) }];
  }), [rows]);
  const searchMatches = useMemo(() => findConversationMatches(searchableRows, searchQuery), [searchableRows, searchQuery]);
  const activeSearchIndex = activeSearchKey ? searchMatches.findIndex((match) => match.key === activeSearchKey) : -1;
  const activeSearchMatch = searchMatches[activeSearchIndex >= 0 ? activeSearchIndex : 0];

  const saveScrollState = useCallback(() => {
    virtuosoRef.current?.getState((state) => { saveScrollSnapshot(scrollStateKey, state); });
  }, [scrollStateKey]);
  useEffect(() => {
    const handle = virtuosoRef.current;
    return () => {
      try { handle?.getState((state) => { saveScrollSnapshot(scrollStateKey, state); }); }
      catch { /* The list has already been released. */ }
    };
  }, [scrollStateKey, conversationView, loading, scrollParent]);

  const closeSearch = useCallback(() => {
    setSearchOpen(false);
    setSearchQuery('');
    setActiveSearchKey(null);
    historyLoadAttemptRef.current = null;
    clearConversationHighlights();
    requestAnimationFrame(() => {
      const previous = previousFocusRef.current;
      (previous?.isConnected ? previous : searchButtonRef.current)?.focus({ preventScroll: true });
    });
  }, []);

  const openSearch = useCallback(() => {
    if (!searchOpen) {
      previousFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      saveScrollState();
      setSearchOpen(true);
    }
    setConversationView('chat');
    requestAnimationFrame(() => searchInputRef.current?.focus());
  }, [saveScrollState, searchOpen]);

  const moveSearch = useCallback((direction: number) => {
    if (!searchMatches.length) return;
    const current = Math.max(0, activeSearchIndex);
    setActiveSearchKey(searchMatches[(current + direction + searchMatches.length) % searchMatches.length].key);
  }, [activeSearchIndex, searchMatches]);

  useEffect(() => {
    setSearchOpen(false);
    setSearchQuery('');
    setActiveSearchKey(null);
    setSearchHistoryLoading(false);
    setSearchHistoryIncomplete(false);
    historyLoadAttemptRef.current = null;
    setConversationView('chat');
    setAtLatest(true);
    return clearConversationHighlights;
  }, [conversationId]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target instanceof HTMLElement ? event.target : null;
      if (target?.closest('[data-shortcut-recorder], [role=dialog], [role=menu]')) return;
      const isSearchShortcut = (event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === 'f';
      if (!isSearchShortcut || event.defaultPrevented || event.isComposing || matchShortcut(event, loadBindings())) return;
      event.preventDefault();
      openSearch();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [openSearch]);

  // Searching the whole conversation intentionally pages older history in through the store's existing API.
  useEffect(() => {
    if (!searchOpen || !searchQuery.trim() || !conversationId || !hasEarlier || loading || loadingEarlier) {
      if (!searchQuery.trim() || !searchOpen) {
        if (searchHistoryLoading) setSearchHistoryLoading(false);
        if (searchHistoryIncomplete) setSearchHistoryIncomplete(false);
      }
      return;
    }
    const oldestId = history[0]?.id ?? '';
    const attemptKey = `${conversationId}:${oldestId}`;
    if (historyLoadAttemptRef.current === attemptKey) return;
    historyLoadAttemptRef.current = attemptKey;
    setSearchHistoryLoading(true);
    void loadEarlier(conversationId).then(() => {
      const state = useAtlasStore.getState();
      if (state.activeConversationId !== conversationId) return;
      const nextOldestId = state.conversationMessages[conversationId]?.[0]?.id ?? '';
      const failedToAdvance = nextOldestId === oldestId && state.messagesHasEarlier[conversationId] !== false;
      setSearchHistoryLoading(false);
      setSearchHistoryIncomplete(failedToAdvance);
    });
  }, [conversationId, hasEarlier, history, loadEarlier, loading, loadingEarlier, searchHistoryIncomplete, searchHistoryLoading, searchOpen, searchQuery]);

  useEffect(() => {
    if (!searchOpen || !searchQuery.trim() || !activeSearchMatch) {
      clearConversationHighlights();
      searchTargetRef.current = '';
      return;
    }
    const targetSignature = conversationId + ':' + searchQuery + ':' + activeSearchMatch.key;
    const handle = virtuosoRef.current;
    if (searchTargetRef.current === targetSignature || !handle || !scrollParent) return;
    const index = rows.findIndex((row) => row.id === activeSearchMatch.rowId);
    if (index < 0) return;
    return revealThreadRow(handle, scrollParent, index, activeSearchMatch.rowId, (root) => {
      const content = root.querySelector<HTMLElement>('[data-message-content]') ?? root;
      const range = highlightConversationRow(content, searchQuery, activeSearchMatch.occurrence);
      for (let details = range?.startContainer.parentElement?.closest('details'); details && root.contains(details); details = details.parentElement?.closest('details')) {
        details.open = true;
      }
      const area = scrollParent.getBoundingClientRect();
      const rect = range?.getBoundingClientRect() ?? root.firstElementChild?.getBoundingClientRect();
      if (!rect?.height) return false;
      return placeThreadRect(scrollParent, rect, Math.min(96, area.height * 0.2));
    }, () => { searchTargetRef.current = targetSignature; });
  }, [activeSearchMatch, conversationId, rows, scrollParent, searchOpen, searchQuery]);

  const context = useMemo(() => ({ events, store: activityStore, username, setTab, busy: working, onOpenBrowser }), [events, activityStore, username, setTab, working, onOpenBrowser]);

  // When paging backwards, Virtuoso keeps its anchor if the first logical index
  // decreases by the number of rendered rows prepended. A new reply is an append.
  const firstHistoryId = displayRows.find((entry) => entry.kind === 'row' && entry.row.kind === 'history')?.id ?? '';
  const anchorIndex = displayRows.findIndex((entry) => entry.id === firstHistoryId);
  const priorList = previousList.current;
  let firstItemIndex = priorList.key === scrollStateKey ? priorList.firstItemIndex : INITIAL_ITEM_INDEX;
  let prepended = false;
  if (priorList.key === scrollStateKey && priorList.firstHistoryId && priorList.firstHistoryId !== firstHistoryId) {
    const oldAnchor = displayRows.findIndex((entry) => entry.id === priorList.firstHistoryId);
    if (oldAnchor > priorList.anchorIndex) {
      firstItemIndex -= oldAnchor - priorList.anchorIndex;
      prepended = true;
    }
  }
  previousList.current = { key: scrollStateKey, firstHistoryId, anchorIndex, firstItemIndex };

  const startReached = useCallback(() => {
    // 本地还有未展开的历史块时先让用户按块展开，避免一次把整段会话全拉回来。
    if (hiddenHistoryCount > 0 || searchOpen) return;
    const state = useAtlasStore.getState();
    if (state.loadingEarlierConversationId || state.messagesHasEarlier[conversationId] === false) return;
    if (!state.conversationMessages[conversationId]?.length) return;
    void state.loadEarlier(conversationId).then(() => growHistoryBudget(Number.MAX_SAFE_INTEGER));
  }, [conversationId, growHistoryBudget, hiddenHistoryCount, searchOpen]);

  const renderRow = useCallback((row: ThreadRow) => {
    switch (row.kind) {
      case 'load-earlier':
        return <div className="flex justify-center py-2">
          {loadingEarlier
            ? <span className="flex items-center gap-2 text-[12.5px] text-fg-2">{t(`正在载入更早的消息…`)}</span>
            : <Button size="sm" variant="ghost" className="tabular-nums" onClick={() => void loadEarlier(conversationId).then(() => growHistoryBudget(Number.MAX_SAFE_INTEGER))}><History size={14} />{t("载入更早的消息")}</Button>}
        </div>;
      case 'history-chunk':
        return <div className="flex justify-center py-2">
          <Button size="sm" variant="ghost" className="tabular-nums" onClick={() => growHistoryBudget(historyBudget + HISTORY_RENDER_CHUNK)}>
            <History size={14} />{t("显示更早的")} {Math.min(row.count, HISTORY_RENDER_CHUNK)} {t("条消息（还有")} {row.count} {t("条）")}
          </Button>
        </div>;
      case 'truncated':
        return <div className="my-3 flex items-center gap-2 text-[12.5px] tabular-nums text-fg-2" role="note">
          <History size={13} className="shrink-0 text-fg-2" />{t("已折叠早期事件（")}{row.count} {t("条）")}
        </div>;
      case 'history':
        if (row.message.role === 'user' && isTodoEdit(row.text ?? '')) return <div className="my-3 flex items-center gap-2 text-[12.5px] text-fg-2">
          <ListChecks size={13} className="shrink-0 text-brand" /><span>{todoEditNotice(row.text ?? '')}</span>
        </div>;
        const metadata = row.message.metadata && typeof row.message.metadata === 'object' ? row.message.metadata as Record<string, unknown> : {};
        const memoryCitations = Array.isArray(metadata.memory_citations) ? metadata.memory_citations.filter((ref): ref is string => typeof ref === 'string') : [];
        const content = row.text ?? (typeof row.message.content === 'string' ? row.message.content : '');
        return <ConversationMessage id={String(row.message.id)} role={row.message.role === 'user' ? 'user' : 'assistant'} content={content} username={username} continued={row.continued} actions={historyActions(row.message)} memoryCitations={memoryCitations} createdAt={row.message.created_at} media={row.media} onAttachAnnotatedImage={onAttachAnnotatedImage} />;
      case 'unreadable':
        return <div className="my-2 truncate rounded-lg border border-line/70 bg-sunken/50 px-3 py-2 text-[12px] text-fg-3" role="note" aria-label={t("无法读取的历史消息")} title={t(`消息类型：${row.messageType}`)}>{t(`无法读取此历史消息（${row.messageType}）`)}</div>;
      case 'subtask': return <SubtaskActivityCard activity={row.activity} />;
      case 'recap': return <article className="my-3 rounded-xl bg-card px-3.5 py-3 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]" aria-label={t("自动回顾")}><div className="flex items-center gap-2 text-[11px] font-medium tabular-nums text-brand"><BookOpenText size={13} className="shrink-0" />{t("本轮自动回顾")}{row.createdAt ? ` · ${new Date(row.createdAt).toLocaleString()}` : ''}</div><div className="mt-2 whitespace-pre-wrap [overflow-wrap:anywhere] text-[12.5px] leading-relaxed text-fg-2">{row.summary}</div></article>;
      case 'empty':
        return emptyState;
      case 'timeline':
        if (row.item.kind === 'user' && row.media?.length) {
          // Same component as stored history, so the live row shows the sent gallery immediately.
          return <ConversationMessage id={row.item.id} role="user" content={row.item.content} username={username}
            note={row.item.steered ? '插话' : undefined} createdAt={row.item.timestamp} media={row.media} onAttachAnnotatedImage={onAttachAnnotatedImage} />;
        }
        if (row.item.kind === 'hooks') return <TurnHookSummary aggregate={row.item.aggregate} />;
        // Built-in nodes resolve to TimelineRow; extension nodes go through the node registry.
        // Legacy extension registrations that bypassed the registry still render via the fallback.
        return <ConversationNodeRenderer item={row.item} context={context} firstInTurn={row.firstInTurn} last={row.last}
          fallback={<TimelineRow item={row.item} context={context} firstInTurn={row.firstInTurn} last={row.last} />} />;
      default:
        return null;
    }
  }, [context, conversationId, emptyState, growHistoryBudget, historyActions, historyBudget, loadEarlier, loadingEarlier, onAttachAnnotatedImage, username]);

  useEffect(() => {
    const onOpenSubtask = (event: Event) => {
      const subtaskId = (event as CustomEvent<{ subtaskId?: string }>).detail?.subtaskId;
      if (!subtaskId) return;
      let attempts = 0;
      const locate = () => {
        const target = document.querySelector<HTMLElement>(`[data-subtask-card="${CSS.escape(subtaskId)}"]`);
        if (target) {
          target.scrollIntoView({ behavior: 'smooth', block: 'center' });
          target.focus({ preventScroll: true });
        } else if (attempts++ < 30) requestAnimationFrame(locate);
      };
      locate();
    };
    window.addEventListener('atlas:open-subtask', onOpenSubtask);
    return () => window.removeEventListener('atlas:open-subtask', onOpenSubtask);
  }, [conversationId]);

  const renderDisplayRow = useCallback((displayRow: ThreadDisplayRow) => {
    if (displayRow.kind === 'row') return <div data-thread-row={displayRow.id} style={{ display: 'contents' }}>{renderRow(displayRow.row)}</div>;
    const label = THREAD_CLASSES.find(({ id }) => id === displayRow.classId)?.label ?? displayRow.classId;
    return <ThreadClassGroup key={displayRow.id} classId={displayRow.classId} label={label} count={displayRow.rows.length}
      collapsed={presentation.collapsed[displayRow.classId]}>
      {displayRow.rows.map((row) => <div key={row.id} data-thread-row={row.id}>{renderRow(row)}</div>)}
    </ThreadClassGroup>;
  }, [presentation.collapsed, renderRow]);

  const onThreadKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const target = event.target;
    const editable = target instanceof HTMLElement && (target.isContentEditable || Boolean(target.closest('input, textarea, select, button, [role="button"], [data-shortcut-recorder]')));
    if (tuiFullscreen && !editable && event.ctrlKey && event.shiftKey && !event.metaKey && event.key.toLowerCase() === 'c') {
      event.preventDefault();
      const selected = window.getSelection()?.toString().trim() ?? '';
      if (!selected) { onToast?.('先选中要复制的对话文字，再按 Ctrl+Shift+C'); return; }
      if (!navigator.clipboard?.writeText) { onToast?.('剪贴板不可用'); return; }
      void navigator.clipboard.writeText(selected).then(() => onToast?.('已复制选中的对话文字')).catch(() => onToast?.('剪贴板不可用'));
      return;
    }
    if (tuiFullscreen && !editable && !event.altKey && !event.ctrlKey && !event.metaKey && (event.key === 'PageUp' || event.key === 'PageDown')) {
      event.preventDefault();
      threadRef.current?.scrollBy({ top: (event.key === 'PageDown' ? 1 : -1) * threadRef.current.clientHeight * 0.88, behavior: 'smooth' });
      return;
    }
    if (conversationView !== 'chat' || editable || event.defaultPrevented || event.altKey || event.shiftKey || !event.ctrlKey || event.metaKey || event.key.toLowerCase() !== 'o') return;
    event.preventDefault();
    const modes: ThreadPresentationMode[] = hasReasoning
      ? ['normal', 'thinking', 'verbose']
      : ['normal', 'verbose'];
    const current = modes.indexOf(presentation.mode);
    saveScrollState();
    setPresentation(settingsForMode(modes[(current + 1 + modes.length) % modes.length]));
  };

  useEffect(() => {
    if (working && atLatest && !searchOpen && !externalJump && conversationView === 'chat') virtuosoRef.current?.autoscrollToBottom();
  }, [atLatest, conversationView, events, externalJump, searchOpen, working]);

  // The first measurement uses estimated row heights. Keep a fresh conversation
  // at the end while its real row sizes settle, without moving a restored view.
  const endRowId = displayRows.at(-1)?.id;
  useEffect(() => {
    if (!scrollParent || typeof scrollParent.scrollHeight !== 'number' || !endRowId || loading || searchOpen || externalJump || conversationView !== 'chat') return;
    if (positionedListRef.current === scrollStateKey) return;
    positionedListRef.current = scrollStateKey;
    if (savedScrollStates.has(scrollStateKey)) return;
    return settleThreadBottom(scrollParent);
  }, [conversationView, endRowId, externalJump, loading, scrollParent, scrollStateKey, searchOpen]);

  useEffect(() => () => releaseLatestRef.current?.(), [scrollParent, scrollStateKey, conversationView]);
  const goToLatest = () => {
    if (!scrollParent) return;
    releaseLatestRef.current?.();
    virtuosoRef.current?.scrollToIndex({ index: 'LAST', align: 'end', behavior: 'auto' });
    releaseLatestRef.current = settleThreadBottom(scrollParent);
  };

  const selectView = (view: 'chat' | 'trajectory') => {
    if (view === conversationView) return;
    saveScrollState();
    if (searchOpen) closeSearch();
    setConversationView(view);
  };
  return <>
    <div className="z-20 shrink-0 px-3 @min-[520px]:px-8">
      <div className="mx-auto grid w-full max-w-[740px] gap-2 border-b border-line/70 py-2">
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1">
          <div className="flex min-w-0 items-center gap-0.5" role="group" aria-label={t("会话视图")}>
            <Button size="sm" variant={conversationView === 'chat' ? 'secondary' : 'ghost'} aria-pressed={conversationView === 'chat'} onClick={() => selectView('chat')}>{t(`对话`)}</Button>
            <Button size="sm" variant={conversationView === 'trajectory' ? 'secondary' : 'ghost'} aria-pressed={conversationView === 'trajectory'} onClick={() => selectView('trajectory')}>{t(`轨迹`)}</Button>
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-0.5">
            {conversationView === 'chat' && <>
              {!atLatest && !searchOpen && <Button size="sm" variant="ghost" onClick={goToLatest}><ArrowDown aria-hidden="true" />{t("最新消息")}</Button>}
              <ThreadPresentationControls settings={presentation} onChange={(settings) => { saveScrollState(); setPresentation(settings); }} hasReasoning={hasReasoning} />
            </>}
            <Button ref={searchButtonRef} size="sm" variant={searchOpen ? 'secondary' : 'ghost'} onClick={openSearch} aria-label={t("在当前对话中查找")} aria-expanded={searchOpen} aria-controls={searchOpen ? 'thread-search' : undefined} aria-keyshortcuts="Control+f Meta+f"><Search aria-hidden="true" />{t("查找")}</Button>
          </div>
        </div>
        {searchOpen && <ConversationSearch query={searchQuery}
          active={searchMatches.length ? Math.max(0, activeSearchIndex) + 1 : 0} total={searchMatches.length}
          historyLoading={searchHistoryLoading} historyIncomplete={searchHistoryIncomplete} inputRef={searchInputRef}
          onQueryChange={(value) => { setSearchQuery(value); setActiveSearchKey(null); }}
          onPrevious={() => moveSearch(-1)} onNext={() => moveSearch(1)} onClose={closeSearch}
          onRetry={() => { historyLoadAttemptRef.current = null; setSearchHistoryIncomplete(false); }}
        />}
      </div>
    </div>
    <div ref={bindScrollParent} role="region" aria-label={t("任务活动")} aria-describedby="thread-keyboard-help"
      aria-keyshortcuts={tuiFullscreen ? 'PageUp PageDown Escape Control+Shift+C Control+O' : 'Control+O'}
      tabIndex={0} onKeyDown={onThreadKeyDown} data-thread-view={conversationView}
      className="scroll-contain min-h-0 flex-1 overflow-auto px-3 pt-2 @min-[520px]:px-8 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand focus-visible:outline-offset-[-2px]">
    <span id="thread-keyboard-help" className="sr-only">{t(`对话活动区域。${tuiFullscreen ? '全屏时按 Page Up 或 Page Down 翻页；按 Escape 退出；选中对话文字后按 Ctrl+Shift+C 复制。' : ''}焦点在此区域时，按 Ctrl 加 O 在常规、思考和详细显示方式间切换。按 Tab 访问消息操作与活动设置。`)}</span>
    {conversationView === 'trajectory' ? <ConversationTrajectory events={events} messages={history} conversationId={conversationId} runStatus={runStatus} eventsTruncated={truncatedCount > 0} droppedEventCount={truncatedCount} /> : <>
    <div className="mx-auto w-full max-w-[740px] pb-8">
      {scrollParent && !loading && <Virtuoso
        key={`${scrollStateKey}:${scrollRestoreRevision}`}
        ref={virtuosoRef}
        customScrollParent={scrollParent}
        data={displayRows}
        computeItemKey={(_index, row) => row.id}
        itemContent={(_index, row) => renderDisplayRow(row)}
        increaseViewportBy={{ top: 600, bottom: 600 }}
        atBottomThreshold={96}
        atBottomStateChange={setAtLatest}
        followOutput={(isAtBottom) => isAtBottom && !searchOpen && !externalJump && !prepended ? 'auto' : false}
        startReached={startReached}
        isScrolling={(scrolling) => { if (!scrolling) saveScrollState(); }}
        initialTopMostItemIndex={{ index: 'LAST', align: 'end' }}
        firstItemIndex={firstItemIndex}
        restoreStateFrom={readScrollSnapshot(scrollStateKey)}
      />}
      {loading && <p className="py-6 text-center text-[13px] text-fg-2" role="status">{t(`正在载入这段对话…`)}</p>}
      {!focusMode && presentation.show.tools && <ComputerUseTrail events={events} />}
      {!focusMode && thinking && <div className="my-5 flex items-center gap-3 text-[13px] text-fg-2" aria-label={t("Atlas 正在思考")}>
        <Mark className="size-[26px]" working />{t("正在想…")}
      </div>}
      {!focusMode && <ConversationSlotOutlet conversationId={conversationId} apiBaseUrl={apiBaseUrl} connected={connected} />}
      {screenReaderAnnouncement && <div className="sr-only" role="status" aria-live={presentation.announceCompletedReplies ? 'polite' : 'off'} aria-atomic="true">{t(`Atlas 回复：${screenReaderAnnouncement}`)}</div>}
      {!focusMode && footerNote}
    </div>
    <FeedbackHost events={events} conversationId={conversationId} />
    </>}
    </div>
  </>;
}

function SubtaskActivityCard({ activity }: { activity: Record<string, unknown> }) {
  const subtaskId = typeof activity.subtask_id === 'string' ? activity.subtask_id : '';
  const event = typeof activity.event === 'string' ? activity.event : '';
  const status = event === 'subtask.started' ? '已开始'
    : event === 'subtask.completed' || event === 'subtask.background_completed' || event === 'subtask.group_completed' ? '已完成'
      : '有进展';
  const title = String(activity.title ?? activity.goal ?? `子任务 ${subtaskId.slice(0, 8)}`);
  const detail = String(activity.summary ?? activity.text ?? '');
  if (!subtaskId) return null;
  return <article data-subtask-card={subtaskId} tabIndex={-1} className="my-3 rounded-xl bg-card px-3.5 py-3 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)] outline-none focus-visible:ring-2 focus-visible:ring-brand">
    <div className="flex items-center gap-2"><span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-fg">{t(`子任务：${title}`)}</span><span className="shrink-0 rounded-full bg-brand/10 px-2 py-0.5 text-[10.5px] text-brand">{status}</span></div>
    {detail && <p className="mb-0 mt-1.5 whitespace-pre-wrap [overflow-wrap:anywhere] text-[12px] leading-5 text-fg-2">{detail}</p>}
  </article>;
}
