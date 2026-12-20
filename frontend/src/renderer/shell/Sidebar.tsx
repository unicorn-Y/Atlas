import { localizeTable, t } from '../services/i18n';
import { isImeComposing, isSubmitEnter } from '../ui/inputModality';
// Ported from zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015c: packages/ui/src/TaskListItemContextMenu.tsx, packages/ui/src/TaskActionMenuContent.tsx, packages/ui/src/workspace-grouped-tasks/task-context-menu-content.tsx, packages/ui/src/workspace-grouped-tasks/WorkspaceGroupedTasksSection.tsx (Apache-2.0)
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent as ReactKeyboardEvent, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent } from 'react';
import {
  Archive, ArchiveRestore, ArrowDown, ArrowUp, ArrowUpDown, AppWindow, Blocks, BookOpen, Bot, CalendarDays, Radar, Check, ChevronDown, ChevronLeft, ChevronRight, Code2, Columns2, Copy, CopyPlus, Download,
  Folder, FolderOpen, GitBranch, GripVertical, Home, Info, KanbanSquare, MessageSquare, MonitorSmartphone, Moon, MoreHorizontal, PanelLeft, Palette,
  Library, ListTodo, Pause, Pencil, Pin, PinOff, Play, Plus, Repeat, Search, Settings, Sparkles, Square, SquarePen, Sun, Trash2, Users, X, Wand2, ZoomIn, type LucideIcon,
} from 'lucide-react';
import type { ConversationSummary } from '@atlas/backend-adapter';
import type { AgentRun } from '../../types/runtime';
import { api } from '../services/api';
import { SessionStatusModel, type SessionReadReceipt } from '../services/sessionStatus/model';
import { backend } from '../store/useAtlasStore';
import Mark from '../components/Mark';
import SidebarConversationDetails from '../components/sidebar/ConversationDetails';
import { ProjectIcon } from '../pages/ProjectIcon';
import { Kbd } from '../ui/Kbd';
import { Button } from '../ui/Button';
import { EditorDialog } from '../ui/EditorDialog';
import { Dialog } from '../ui/Dialog';
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from '../ui/Menu';
import { Tip } from '../ui/Tooltip';
import { cn } from '../ui/cn';
import { nextTheme, themeInfo, type Theme } from './themes';
import { cleanSearchSnippet, rankSearchHits, searchHitRoleLabel } from '../services/searchHits';
import TriageBoardDialog from '../components/TriageBoardDialog';
import type { UserSidebarPageDefinition } from '../pages/UserSidebarPage';
import {
  ActiveTasksBar, SESSION_SEARCH_DEBOUNCE_MS, SESSION_STATUS_LABELS, SessionList, primarySessionBadge, relativeSessionTime, sessionMatches,
  searchSessions, switchableWorkspaceOptions, workspaceFilterOptions, type ActiveTaskKind, type SessionStatusFilter,
} from './SessionList';
import {
  SESSION_GROUP_PAGE_SIZE, SESSION_LIST_FOOTER_HEIGHT, SESSION_ROW_HEIGHT, SESSION_SECTION_HEADER_HEIGHT,
  computeVirtualEntryWindow, effectiveGroupLimit, groupArchivedByWorkspace, nextGroupLimit, readSessionScroll,
  rememberSessionScroll, shouldVirtualizeSessionList,
} from './sidebar/sessionListWindow';

export type View = 'home' | 'chat' | 'groups' | 'agents' | 'board' | 'code' | 'create' | 'auto' | 'memory' | 'skills' | 'devices' | 'evolution' | 'workbench' | 'library' | 'user-page' | 'annual-review' | 'radar';
export type SidebarZoom = 'compact' | 'default' | 'wide';

/** Primary navigation: five views that each get their own cell in the 2-column grid. */
export const NAV: Array<{ view: View; label: string; icon: LucideIcon }> = localizeTable([
  { view: 'chat', label: t("对话"), icon: MessageSquare },
  { view: 'agents', label: 'Agents', icon: Bot },
  { view: 'auto', label: t("自动化"), icon: Repeat },
  { view: 'memory', label: t("记忆"), icon: BookOpen },
  { view: 'radar', label: '情报雷达', icon: Radar },
  { view: 'skills', label: t("技能与工具"), icon: Library },
]);

/** Secondary views that fold into the "更多空间" menu instead of taking a grid cell. */
export const MORE_NAV: Array<{ view: View; label: string; icon: LucideIcon }> = localizeTable([
  { view: 'workbench', label: t("工作台"), icon: Blocks },
  { view: 'devices', label: t("设备"), icon: MonitorSmartphone },
  { view: 'evolution', label: t("自动追新"), icon: Sparkles },
  { view: 'groups', label: t("群聊"), icon: Users },
  { view: 'board', label: t("看板"), icon: KanbanSquare },
  { view: 'code', label: t("项目"), icon: Code2 },
  { view: 'create', label: t("创作"), icon: Wand2 },
  { view: 'annual-review', label: t("年度回顾"), icon: CalendarDays },
  { view: 'home', label: t("首页"), icon: Home },
]);

/** Untitled conversations show in Chinese whatever the backend default was. */
const displayTitle = (title?: string) => !title || title === 'New conversation' ? '新对话' : title;

const LABELS = localizeTable([
  { id: 'red', name: '红', color: '#e5484d' }, { id: 'orange', name: '橙', color: '#f76b15' }, { id: 'yellow', name: '黄', color: '#e2a336' },
  { id: 'green', name: '绿', color: '#30a46c' }, { id: 'blue', name: '蓝', color: '#3e63dd' }, { id: 'purple', name: '紫', color: '#8e4ec6' },
] as const);
type LabelDefinition = { id: string; name: string; color: string };
const normalizeLabels = (value: unknown): Record<string, string[]> => Object.fromEntries(Object.entries((value && typeof value === 'object' ? value : {}) as Record<string, unknown>).map(([id, raw]) => [id, Array.isArray(raw) ? raw.filter((item): item is string => typeof item === 'string') : typeof raw === 'string' && raw ? [raw] : []]));
/** Colors a custom session group may carry; independent from conversation labels. */
export const CUSTOM_GROUP_COLORS = ['#7c8ca3', '#e5484d', '#f76b15', '#e2a336', '#30a46c', '#3e63dd', '#8e4ec6'] as const;
const normalizeCustomGroups = (value: unknown): CustomGroup[] => Array.isArray(value)
  ? value.flatMap((item) => {
    if (!item || typeof item !== 'object') return [];
    const record = item as Record<string, unknown>;
    const id = typeof record.id === 'string' ? record.id : '';
    const name = typeof record.name === 'string' ? record.name : '';
    if (!id || !name) return [];
    const color = typeof record.color === 'string' && /^#[0-9a-f]{6}$/i.test(record.color) ? record.color : '';
    return [{ id, name, ...(color ? { color } : {}) }];
  })
  : [];
const normalizeDefinitions = (value: unknown): LabelDefinition[] => {
  const items = Array.isArray(value) ? value : LABELS.map((item) => ({ ...item }));
  return items.flatMap((item) => item && typeof item === 'object' && typeof (item as LabelDefinition).id === 'string' && typeof (item as LabelDefinition).name === 'string' && /^#[0-9a-f]{6}$/i.test((item as LabelDefinition).color) ? [item as LabelDefinition] : []);
};
type Arrange = 'time' | 'project' | 'workspace' | 'custom' | 'label' | 'name';
type StatusFilter = SessionStatusFilter;
type CustomGroup = { id: string; name: string; color?: string };
type Project = { project_id: string; name: string; color?: string; icon?: string; workspace_path?: string; status?: string; pinned?: boolean; default_model?: string; default_preset_id?: string; conversation_ids?: string[] };
type Section = { id: string; label: string; items: ConversationSummary[]; custom?: boolean };
type Dragged = { kind: 'conversation' | 'section'; id: string; groupId?: string };
type HistoryEntry =
  | { key: string; kind: 'pinned-header'; count: number }
  | { key: string; kind: 'section-header'; section: Section }
  | { key: string; kind: 'row'; conversation: ConversationSummary; groupId: string }
  | { key: string; kind: 'more'; sectionId: string; total: number; limit: number }
  | { key: string; kind: 'empty'; sectionId: string; text: string }
  | { key: string; kind: 'archive-header'; count: number; open: boolean }
  | { key: string; kind: 'archive-workspace'; groupId: string; label: string; count: number }
  | { key: string; kind: 'archive-actions'; count: number }
  | { key: string; kind: 'archive-empty' };
type ConversationActivity = { conversation_id: string; status: string; updated_at?: string; waiting_for?: string };
type ConversationActivityEvent = { event_id: string; run_id: string; conversation_id: string; timestamp: string; event: string; status: string; waiting_for?: string; detail?: unknown };
type SidebarShortcut = 'sidebar.search' | 'sidebar.project-picker' | 'sidebar.next-group' | 'sidebar.previous-group';

const ARRANGE: Record<Arrange, string> = localizeTable({
  time: '按时间分组', project: '按项目分组', workspace: '按工作区分组',
  custom: '按自定义分组', label: t("按颜色分组"), name: '按名称排序',
});
const STATUS_FILTERS: Record<StatusFilter, string> = SESSION_STATUS_LABELS;
const STORE_KEYS = {
  labels: 'atlas.sidebar.labels', labelDefs: 'atlas.sidebar.label-definitions', arrange: 'atlas.sidebar.arrange', manualOrder: 'atlas.sidebar.order',
  sectionOrder: 'atlas.sidebar.section-order', groups: 'atlas.sidebar.custom-groups',
  members: 'atlas.sidebar.custom-members', collapsed: 'atlas.sidebar.collapsed', unread: 'atlas.sidebar.unread',
};
const readJson = <T,>(key: string, fallback: T): T => {
  try { const value = localStorage.getItem(key); return value ? JSON.parse(value) as T : fallback; } catch { return fallback; }
};
const writeJson = (key: string, value: unknown) => {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ }
};
const moveBefore = (order: string[], id: string, targetId?: string) => {
  const next = order.filter((item) => item !== id);
  const index = targetId ? next.indexOf(targetId) : -1;
  next.splice(index < 0 ? next.length : index, 0, id);
  return next;
};
const pathOf = (conversation: ConversationSummary) => conversation.worktree_path || conversation.workspace || '';
const recordOf = (conversation: ConversationSummary) => conversation as Record<string, unknown>;
const stringValue = (value: unknown) => typeof value === 'string' ? value : '';
const waitingConversation = (conversation: ConversationSummary) => {
  const record = recordOf(conversation);
  const status = [record.status, record.run_status, record.runtime_status].map((value) => stringValue(value).toLowerCase());
  return record.waiting_for_input === true || record.needs_input === true || record.awaiting_approval === true
    || record.attention_required === true
    || status.some((value) => ['waiting', 'waiting_for_input', 'needs_input', 'awaiting_input', 'awaiting_approval', 'approval_required'].includes(value));
};
const parseDate = (value: string | undefined) => {
  if (!value) return 0;
  const parsed = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : value + 'Z').getTime();
  return Number.isNaN(parsed) ? 0 : parsed;
};
function groupByDay(conversations: ConversationSummary[]): Section[] {
  const startOfToday = new Date();
  startOfToday.setHours(0, 0, 0, 0);
  const day = 86400000;
  const groups: Section[] = [
    { id: 'time:today', label: t("今天"), items: [] }, { id: 'time:yesterday', label: t("昨天"), items: [] },
    { id: 'time:week', label: t("最近 7 天"), items: [] }, { id: 'time:earlier', label: t("更早"), items: [] },
  ];
  for (const conversation of conversations) {
    const raw = conversation.updated_at ?? stringValue(recordOf(conversation).created_at);
    const time = parseDate(raw);
    const index = time >= startOfToday.getTime() ? 0 : time >= startOfToday.getTime() - day ? 1 : time >= startOfToday.getTime() - 7 * day ? 2 : 3;
    groups[index].items.push(conversation);
  }
  return groups.filter((group) => group.items.length > 0);
}

export interface SidebarProps {
  view: View; onGo: (view: View) => void; mini: boolean; onToggleMini: () => void; zoom: SidebarZoom; onZoomChange: (zoom: SidebarZoom) => void;
  userPages: UserSidebarPageDefinition[]; selectedUserPageId: string; onSelectUserPage: (id: string) => void;
  onCreateUserPage: (title: string) => void; onRenameUserPage: (id: string, title: string) => void; onDeleteUserPage: (id: string) => void; onMoveUserPage: (id: string, direction: -1 | 1) => void;
  conversations: ConversationSummary[]; conversationsLoading: boolean;
  runs?: AgentRun[];
  onPauseRun?: (runId: string) => void;
  onStopRun?: (runId: string) => void;
  activeConversationId: string; loadingConversationId: string | null; readingVisible?: boolean;
  onOpenConversation: (conversation: ConversationSummary) => void; onNewTask: () => void; creating: boolean; onSearch: () => void;
  username: string; subtitle: string; theme: Theme; onToggleTheme: () => void; onSettings: () => void;
  pinned: string[]; archived: string[]; unread: string[]; running: string[]; subtaskUnreadCounts?: Record<string, number>;
  queued?: Record<string, number>;
  onRename: (id: string, title: string) => void; onDelete: (id: string) => void;
  onDeleteMany: (ids: string[]) => Promise<Array<{ conversation_id: string; status: 'deleted' | 'failed'; reason: string }>>;
  onDeletedMany: (ids: string[]) => void;
  onTogglePinned: (id: string) => void; onToggleArchived: (id: string) => void;
  onExport: (id: string, format: 'json' | 'jsonl' | 'html' | 'md', open?: boolean) => void; onDuplicate: (id: string) => void;
  onOpenBeside?: (id: string) => void;
  onOpenInWindow?: (id: string) => void;
  onSetUnread?: (id: string, unread: boolean) => void;
  onSetWorkspace?: (id: string, workspace: string) => void;
  onJumpMessage?: (conversationId: string, messageId: string) => void;
  waiting?: string[];
  automationInboxUnread?: number;
  /** Width of the task panel, driven by the Layout rail (zoom still scales it). */
  panelWidth?: number;
  /** Current working directory and permission/sandbox badges for the workspace switcher. */
  workspacePath?: string;
  permissionLabel?: string;
  sandboxLabel?: string;
  onChooseWorkspace?: () => void;
  onDraftWorkspace?: (workspace: string | null) => void;
  connected?: boolean;
  /** Click routing for the global active-task bar. */
  onOpenActiveTasks?: (kind: ActiveTaskKind) => void;
}

export default function Sidebar(props: SidebarProps) {
  const { mini, zoom } = props;
  const [sessionStatus] = useState(() => new SessionStatusModel());
  const projectedStatus = useSyncExternalStore(sessionStatus.subscribe, sessionStatus.getSnapshot, sessionStatus.getSnapshot);
  useEffect(() => { sessionStatus.sync(props.runs ?? []); }, [props.runs, sessionStatus]);
  const pendingReads = useRef(new Set<string>());
  const acknowledgeCompletion = useCallback(async (id: string) => {
    const record = sessionStatus.getSnapshot().get(id);
    if (!props.connected || !record?.unread || !record.completionId || pendingReads.current.has(record.completionId)) return;
    const receipt = { conversation_id: id, run_id: record.completionId };
    pendingReads.current.add(receipt.run_id);
    try {
      await api(backend.apiBaseUrl, '/api/ui/session-reading', { method: 'PUT', json: receipt });
      sessionStatus.confirmReceipts([receipt]);
    } catch {
      // Keep the reminder unread until the host confirms the receipt.
    } finally {
      pendingReads.current.delete(receipt.run_id);
    }
  }, [props.connected, sessionStatus]);
  useEffect(() => {
    if (!props.connected) return;
    const controller = new AbortController();
    void api<{ receipts: SessionReadReceipt[] }>(backend.apiBaseUrl, '/api/ui/session-reading', {
      signal: controller.signal,
    }).then(({ receipts }) => {
      if (!controller.signal.aborted) sessionStatus.confirmReceipts(receipts);
    }).catch(() => undefined);
    return () => controller.abort();
  }, [props.connected, sessionStatus]);

  const visibleRead = projectedStatus.get(props.activeConversationId);
  useEffect(() => {
    if (!props.readingVisible || props.loadingConversationId || !visibleRead?.unread) return;
    const read = () => {
      if (document.visibilityState === 'visible' && document.hasFocus()) {
        void acknowledgeCompletion(visibleRead.conversationId);
      }
    };
    read();
    window.addEventListener('focus', read);
    document.addEventListener('visibilitychange', read);
    return () => {
      window.removeEventListener('focus', read);
      document.removeEventListener('visibilitychange', read);
    };
  }, [acknowledgeCompletion, props.readingVisible, props.loadingConversationId, visibleRead]);
  const [showArchived, setShowArchived] = useState(false);
  const [pagesOpen, setPagesOpen] = useState(true);
  const [triageOpen, setTriageOpen] = useState(false);
  const [editing, setEditing] = useState<{ id: string; title: string } | null>(null);
  const [confirmDelete, setConfirmDelete] = useState('');
  const [confirmArchive, setConfirmArchive] = useState('');
  const [labels, setLabels] = useState<Record<string, string[]>>(() => normalizeLabels(readJson(STORE_KEYS.labels, {})));
  const [labelDefs, setLabelDefs] = useState<LabelDefinition[]>(() => normalizeDefinitions(readJson(STORE_KEYS.labelDefs, LABELS)));
  const [manualUnread, setManualUnread] = useState<string[]>(() => readJson(STORE_KEYS.unread, []));
  const [metadataReady, setMetadataReady] = useState(false);
  const [mode, setMode] = useState<Arrange>(() => readJson<Arrange>(STORE_KEYS.arrange, 'time'));
  const [manualOrder, setManualOrder] = useState<string[]>(() => readJson(STORE_KEYS.manualOrder, []));
  const [sectionOrder, setSectionOrder] = useState<string[]>(() => readJson(STORE_KEYS.sectionOrder, []));
  const [customGroups, setCustomGroups] = useState<CustomGroup[]>(() => normalizeCustomGroups(readJson(STORE_KEYS.groups, [])));
  const [customMembers, setCustomMembers] = useState<Record<string, string>>(() => readJson(STORE_KEYS.members, {}));
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>(() => readJson(STORE_KEYS.collapsed, {}));
  const [groupLimits, setGroupLimits] = useState<Record<string, number>>({});
  const [scrollMetrics, setScrollMetrics] = useState({ top: 0, height: 0, listTop: 0 });
  const historyScrollRef = useRef<HTMLDivElement>(null);
  const historyListRef = useRef<HTMLDivElement>(null);
  const scrollRestorePending = useRef(false);
  const [projects, setProjects] = useState<Project[]>([]);
  const [activityById, setActivityById] = useState<Record<string, ConversationActivity>>({});
  const [activityEvents, setActivityEvents] = useState<ConversationActivityEvent[]>([]);
  const [activityConversation, setActivityConversation] = useState<ConversationSummary | null>(null);
  const [filterText, setFilterText] = useState('');
  const [contentMatches, setContentMatches] = useState<string[] | null>(null);
  const [contentHits, setContentHits] = useState<Array<{ id: string | number; conversation_id: string; content: string; snippet?: string; title?: string; role?: string }>>([]);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [workspaceFilter, setWorkspaceFilter] = useState('');
  const [labelFilter, setLabelFilter] = useState('');
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const [projectPickerQuery, setProjectPickerQuery] = useState('');
  const [focusSearchRequested, setFocusSearchRequested] = useState(false);
  const [focusSectionId, setFocusSectionId] = useState('');
  const [searchDialogOpen, setSearchDialogOpen] = useState(false);
  const [groupNavigatorOpen, setGroupNavigatorOpen] = useState(false);
  const [draggingConversation, setDraggingConversation] = useState(false);
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [confirmBulkDelete, setConfirmBulkDelete] = useState(false);
  const [confirmBulkArchive, setConfirmBulkArchive] = useState(false);
  const [confirmClearArchived, setConfirmClearArchived] = useState(false);
  const [clearingArchived, setClearingArchived] = useState(false);
  const [confirmProjectArchive, setConfirmProjectArchive] = useState('');
  const [details, setDetails] = useState<ConversationSummary | null>(null);
  const [groupEditor, setGroupEditor] = useState<{ id: string | null; name: string; color: string } | null>(null);
  const groupEditorInputRef = useRef<HTMLInputElement>(null);
  const [userPageEditor, setUserPageEditor] = useState<{ id: string | null; title: string } | null>(null);
  const [userPageDelete, setUserPageDelete] = useState<UserSidebarPageDefinition | null>(null);
  const [menuOpenKey, setMenuOpenKey] = useState('');
  const [contextAnchor, setContextAnchor] = useState<{ key: string; x: number; y: number } | null>(null);
  const [feedback, setFeedback] = useState('');
  const triggerRefs = useRef(new Map<string, HTMLButtonElement>());
  const sectionRefs = useRef(new Map<string, HTMLButtonElement>());
  const searchInputRef = useRef<HTMLInputElement>(null);
  const dragged = useRef<Dragged | null>(null);
  const longPress = useRef<{ timer: ReturnType<typeof setTimeout>; x: number; y: number; key: string } | null>(null);
  const suppressTouchClickUntil = useRef(0);

  useEffect(() => {
    if (!groupEditor) return;
    // Radix closes the context menu and restores focus to its trigger. Relay
    // focus after that close cycle so the rename field reliably owns typing.
    const frame = requestAnimationFrame(() => {
      const input = groupEditorInputRef.current;
      input?.focus({ preventScroll: true });
      input?.select();
    });
    return () => cancelAnimationFrame(frame);
  }, [groupEditor]);

  useEffect(() => {
    let stale = false;
    void api<{ metadata?: Record<string, unknown> }>(backend.apiBaseUrl, '/api/ui/conversation-metadata').then(async (result) => {
      if (stale) return;
      const remote = result.metadata ?? {};
      const keys = [STORE_KEYS.labels, STORE_KEYS.labelDefs, STORE_KEYS.unread, STORE_KEYS.arrange, STORE_KEYS.manualOrder, STORE_KEYS.sectionOrder, STORE_KEYS.groups, STORE_KEYS.members];
      const local = Object.fromEntries(keys.map((key) => [key, readJson(key, undefined)]));
      const migrated = !Object.keys(remote).length;
      const value = (key: string) => remote[key] ?? (migrated ? local[key] : undefined);
      if (value(STORE_KEYS.labels)) setLabels(normalizeLabels(value(STORE_KEYS.labels)));
      if (value(STORE_KEYS.labelDefs)) setLabelDefs(normalizeDefinitions(value(STORE_KEYS.labelDefs)));
      if (value(STORE_KEYS.unread)) setManualUnread(value(STORE_KEYS.unread) as string[]);
      if (value(STORE_KEYS.arrange)) setMode(value(STORE_KEYS.arrange) as Arrange);
      if (value(STORE_KEYS.manualOrder)) setManualOrder(value(STORE_KEYS.manualOrder) as string[]);
      if (value(STORE_KEYS.sectionOrder)) setSectionOrder(value(STORE_KEYS.sectionOrder) as string[]);
      if (value(STORE_KEYS.groups)) setCustomGroups(normalizeCustomGroups(value(STORE_KEYS.groups)));
      if (value(STORE_KEYS.members)) setCustomMembers(value(STORE_KEYS.members) as Record<string, string>);
      if (remote['atlas.sidebar.label-filter']) setLabelFilter(String(remote['atlas.sidebar.label-filter']));
      setMetadataReady(true);
      if (migrated) await api(backend.apiBaseUrl, '/api/ui/conversation-metadata', { method: 'PUT', json: { metadata: Object.fromEntries(keys.map((key) => [key, local[key]]).filter(([, item]) => item !== undefined)) } });
    }).catch(() => { if (!stale) setMetadataReady(true); });
    return () => { stale = true; };
  }, []);
  useEffect(() => {
    if (!metadataReady) return;
    const metadata = { [STORE_KEYS.labels]: labels, [STORE_KEYS.labelDefs]: labelDefs, [STORE_KEYS.unread]: manualUnread, 'atlas.sidebar.label-filter': labelFilter, [STORE_KEYS.arrange]: mode,
      [STORE_KEYS.manualOrder]: manualOrder, [STORE_KEYS.sectionOrder]: sectionOrder,
      [STORE_KEYS.groups]: customGroups, [STORE_KEYS.members]: customMembers };
    const timer = window.setTimeout(() => { void api(backend.apiBaseUrl, '/api/ui/conversation-metadata', { method: 'PUT', json: { metadata } }).catch(() => undefined); }, 250);
    return () => window.clearTimeout(timer);
  }, [metadataReady, labels, labelDefs, manualUnread, labelFilter, mode, manualOrder, sectionOrder, customGroups, customMembers]);
  useEffect(() => writeJson(STORE_KEYS.collapsed, collapsed), [collapsed]);
  // Keep the history scroll offset across remounts and grouping/filter switches.
  useLayoutEffect(() => {
    const node = historyScrollRef.current;
    if (!node) return;
    node.scrollTop = readSessionScroll();
    let frame = 0;
    const measure = () => {
      frame = 0;
      const list = historyListRef.current;
      const listTop = list
        ? list.getBoundingClientRect().top - node.getBoundingClientRect().top + node.scrollTop
        : 0;
      rememberSessionScroll(node.scrollTop);
      setScrollMetrics({ top: node.scrollTop, height: node.clientHeight, listTop });
    };
    const onScroll = () => { if (!frame) frame = window.requestAnimationFrame(measure); };
    measure();
    node.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', measure);
    return () => {
      rememberSessionScroll(node.scrollTop);
      node.removeEventListener('scroll', onScroll);
      window.removeEventListener('resize', measure);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, [mini]);
  useEffect(() => { scrollRestorePending.current = true; }, [mode, statusFilter, workspaceFilter, filterText]);
  useLayoutEffect(() => {
    if (!scrollRestorePending.current) return;
    scrollRestorePending.current = false;
    const node = historyScrollRef.current;
    if (!node) return;
    const remembered = readSessionScroll();
    node.scrollTop = Math.max(0, Math.min(remembered, Math.max(0, node.scrollHeight - node.clientHeight)));
  }, [mode, statusFilter, workspaceFilter, filterText, groupLimits]);
  useEffect(() => {
    if (props.activeConversationId) {
      setManualUnread((current) => current.filter((id) => id !== props.activeConversationId));
      props.onSetUnread?.(props.activeConversationId, false);
    }
  }, [props.activeConversationId]);
  useEffect(() => {
    const onTag = (event: Event) => {
      const detail = (event as CustomEvent<{ id?: string; label?: string | null }>).detail;
      if (!detail?.id) return;
      setLabel(detail.id, typeof detail.label === 'string' ? detail.label : null);
    };
    window.addEventListener('atlas:conversation-label', onTag);
    return () => window.removeEventListener('atlas:conversation-label', onTag);
  }, []);
  useEffect(() => {
    if (!props.conversationsLoading) {
      const currentIds = new Set(props.conversations.map((item) => item.id));
      setManualUnread((current) => current.filter((id) => currentIds.has(id)));
    }
  }, [props.conversations, props.conversationsLoading]);

  useEffect(() => {
    let stale = false;
    const refresh = () => {
      void api<{ projects: Project[] }>(backend.apiBaseUrl, '/api/projects?include_conversations=true')
        .then((result) => { if (!stale) setProjects(Array.isArray(result.projects) ? result.projects : []); })
        .catch(() => { if (!stale) setProjects([]); });
    };
    refresh();
    window.addEventListener('atlas:projects-updated', refresh);
    return () => { stale = true; window.removeEventListener('atlas:projects-updated', refresh); };
  }, []);
  useEffect(() => {
    let stale = false;
    const refresh = () => {
      void api<{ items: ConversationActivity[]; events?: ConversationActivityEvent[] }>(backend.apiBaseUrl, '/api/conversation-activity?limit=100')
        .then((result) => {
          if (stale || !Array.isArray(result.items)) return;
          setActivityById(Object.fromEntries(result.items.filter((item) => item?.conversation_id).map((item) => [item.conversation_id, item])));
          setActivityEvents(Array.isArray(result.events) ? result.events : []);
        })
        .catch(() => { /* status props remain available while the activity endpoint is unavailable */ });
    };
    refresh();
    window.addEventListener('atlas:session-status-activity', refresh);
    return () => { stale = true; window.removeEventListener('atlas:session-status-activity', refresh); };
  }, []);
  useEffect(() => () => { if (longPress.current) clearTimeout(longPress.current.timer); }, []);
  useEffect(() => {
    const query = filterText.trim();
    if (!query) { setContentMatches(null); setContentHits([]); return; }
    let stale = false;
    // Debounce the FTS call; 300ms keeps Chinese IME composition from firing per keystroke.
    const timer = window.setTimeout(() => {
      void searchSessions(backend.apiBaseUrl, query, { workspace: workspaceFilter || undefined, limit: 100 })
        .then((result) => {
          if (stale) return;
          setContentHits(rankSearchHits(result.contentHits));
          setContentMatches(result.matchedIds);
        })
        .catch(() => { if (!stale) { setContentMatches([]); setContentHits([]); } });
    }, SESSION_SEARCH_DEBOUNCE_MS);
    return () => { stale = true; window.clearTimeout(timer); };
  }, [filterText, workspaceFilter]);

  const setLabel = (id: string, label: string | null) => setLabels((current) => {
    const next = { ...current };
    const selected = new Set(current[id] ?? []);
    if (label && !selected.has(label)) selected.add(label); else if (label) selected.delete(label);
    if (selected.size) next[id] = [...selected]; else delete next[id];
    return next;
  });
  const toggleSelected = (id: string) => setSelectedIds((current) => current.includes(id) ? current.filter((item) => item !== id) : [...current, id]);
  const activityStatus = (id: string) => {
    const activity = projectedStatus.get(id)?.activity;
    if (activity === 'active') return 'running';
    if (activity === 'pending') return 'waiting';
    return activity ?? activityById[id]?.status?.toLowerCase() ?? '';
  };
  const isRunning = (id: string) => projectedStatus.has(id) || activityById[id]
    ? ['running', 'queued', 'starting'].includes(activityStatus(id)) : props.running.includes(id);
  const isUnread = (id: string) => (projectedStatus.get(id)?.completionId
    ? projectedStatus.get(id)?.unread : props.unread.includes(id)) || manualUnread.includes(id);
  const isWaiting = (conversation: ConversationSummary) => projectedStatus.has(conversation.id)
    ? projectedStatus.get(conversation.id)?.activity === 'pending'
    : activityById[conversation.id]
    ? Boolean(activityById[conversation.id].waiting_for || ['waiting', 'waiting_for_input', 'awaiting_approval'].includes(activityStatus(conversation.id)))
    : Boolean(props.waiting?.includes(conversation.id) || waitingConversation(conversation));
  const query = filterText.trim().toLocaleLowerCase();
  const matches = (conversation: ConversationSummary, statusOverride?: StatusFilter) => {
    const relatedProjects = projects.filter((project) => (project.conversation_ids ?? []).includes(conversation.id)).map((project) => project.name);
    const selectedLabels = labels[conversation.id] ?? [];
    const labelNames = selectedLabels.map((id) => labelDefs.find((label) => label.id === id)?.name ?? id);
    const status = activityStatus(conversation.id);
    return sessionMatches(conversation, {
      query, contentMatches, status: statusOverride ?? statusFilter, workspace: workspaceFilter || undefined,
      labels: selectedLabels, labelFilter, extraText: [...labelNames, ...relatedProjects],
    }, {
      archived: props.archived.includes(conversation.id),
      running: isRunning(conversation.id),
      unread: isUnread(conversation.id),
      waiting: isWaiting(conversation),
      completed: ['completed', 'succeeded', 'success'].includes(status),
      failed: ['failed', 'error'].includes(status),
      activityStatus: status,
    });
  };
  const sortedItems = (items: ConversationSummary[]) => {
    const rank = new Map(manualOrder.map((id, index) => [id, index]));
    const original = new Map(items.map((item, index) => [item.id, index]));
    return [...items].sort((a, b) => {
      const aRank = rank.get(a.id) ?? manualOrder.length + (original.get(a.id) ?? 0);
      const bRank = rank.get(b.id) ?? manualOrder.length + (original.get(b.id) ?? 0);
      return aRank - bRank;
    });
  };

  const allMatched = props.conversations.filter((item) => matches(item));
  const pinnedItems = sortedItems(allMatched.filter((item) => props.pinned.includes(item.id) && !props.archived.includes(item.id)));
  const archivedItems = sortedItems(props.conversations.filter((item) => props.archived.includes(item.id) && matches(item, 'archived')));
  const archivedWorkspaceGroups = groupArchivedByWorkspace(archivedItems, (item) => item.workspace || item.worktree_path || '', t('无工作区'));
  const allArchivedIds = props.conversations.filter((item) => props.archived.includes(item.id) && !props.pinned.includes(item.id)).map((item) => item.id);
  const activeItems = sortedItems(allMatched.filter((item) => !props.pinned.includes(item.id) && !props.archived.includes(item.id)));
  const activeProjects = projects.filter((project) => project.status !== 'archived').sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)));
  const projectIds = new Set(activeProjects.flatMap((project) => project.conversation_ids ?? []));
  let groups: Section[] = [];
  if (mode === 'time') groups = groupByDay(activeItems);
  else if (mode === 'name') groups = activeItems.length ? [{ id: 'name:all', label: t("全部"), items: [...activeItems].sort((a, b) => (a.title || '').localeCompare(b.title || '', 'zh-CN')) }] : [];
  else if (mode === 'label') {
    groups = labelDefs.map((label) => ({ id: 'label:' + label.id, label: label.name, items: activeItems.filter((item) => labels[item.id]?.includes(label.id)) }))
      .concat([{ id: 'label:none', label: t("未标记"), items: activeItems.filter((item) => !labels[item.id]?.length) }]);
  } else if (mode === 'project') {
    groups = activeProjects.map((project) => ({
      id: 'project:' + project.project_id, label: project.name || t("未命名项目"),
      items: activeItems.filter((item) => (project.conversation_ids ?? []).includes(item.id)),
    }));
    const unassigned = activeItems.filter((item) => !projectIds.has(item.id));
    groups.push({ id: 'project:unassigned', label: t("未关联项目"), items: unassigned });
    if (!groups.length && activeItems.length) groups = [{ id: 'project:unassigned', label: activeProjects.length ? t("未关联项目") : t("项目尚未加载"), items: activeItems }];
  } else if (mode === 'workspace') {
    const byWorkspace = new Map<string, ConversationSummary[]>();
    for (const item of activeItems) {
      const workspace = pathOf(item) || '无工作区';
      const list = byWorkspace.get(workspace) ?? [];
      list.push(item);
      byWorkspace.set(workspace, list);
    }
    groups = [...byWorkspace.entries()].map(([workspace, items]) => ({ id: 'workspace:' + workspace, label: workspace, items }));
  } else {
    groups = customGroups.map((group) => ({
      id: 'custom:' + group.id, label: group.name, custom: true,
      items: activeItems.filter((item) => customMembers[item.id] === group.id),
    }));
    const unassigned = activeItems.filter((item) => !customMembers[item.id] || !customGroups.some((group) => group.id === customMembers[item.id]));
    groups.push({ id: 'custom:unassigned', label: t("未分组"), custom: true, items: unassigned });
  }
  const sectionRanks = new Map(sectionOrder.map((id, index) => [id, index]));
  groups = [...groups].sort((a, b) => (sectionRanks.get(a.id) ?? sectionOrder.length) - (sectionRanks.get(b.id) ?? sectionOrder.length));
  useEffect(() => {
    if (mini || !focusSearchRequested) return;
    searchInputRef.current?.focus();
    setFocusSearchRequested(false);
  }, [mini, focusSearchRequested]);
  useEffect(() => {
    if (mini || !focusSectionId) return;
    const heading = sectionRefs.current.get(focusSectionId);
    if (!heading) return;
    heading.scrollIntoView({ block: 'nearest' });
    heading.focus();
  }, [mini, mode, focusSectionId, projects, customGroups]);
  useEffect(() => {
    const onShortcut = (event: Event) => {
      const detail = (event as CustomEvent<SidebarShortcut | { action: SidebarShortcut }>).detail;
      const action = typeof detail === 'string' ? detail : detail?.action;
      const forcedMini = mini && window.matchMedia('(max-width: 900px)').matches;
      if (action === 'sidebar.search') {
        if (forcedMini) setSearchDialogOpen(true);
        else { if (mini) props.onToggleMini(); setFocusSearchRequested(true); }
      } else if (action === 'sidebar.project-picker') {
        setProjectPickerQuery('');
        setProjectPickerOpen(true);
      } else if (action === 'sidebar.next-group' || action === 'sidebar.previous-group') {
        if (!groups.length) { setGroupNavigatorOpen(true); return; }
        const current = groups.findIndex((group) => group.id === focusSectionId);
        const next = action === 'sidebar.next-group'
          ? (current + 1) % groups.length : (current < 0 ? groups.length - 1 : (current - 1 + groups.length) % groups.length);
        const id = groups[next].id;
        if (forcedMini) setGroupNavigatorOpen(true);
        else if (mini) props.onToggleMini();
        setCollapsed((value) => ({ ...value, [id]: false }));
        setFocusSectionId(id);
        if (!forcedMini) requestAnimationFrame(() => { sectionRefs.current.get(id)?.scrollIntoView({ block: 'nearest' }); sectionRefs.current.get(id)?.focus(); });
      }
    };
    window.addEventListener('atlas:sidebar-shortcut', onShortcut);
    return () => window.removeEventListener('atlas:sidebar-shortcut', onShortcut);
  });

  const setUnread = (id: string, unread: boolean) => {
    if (!unread) void acknowledgeCompletion(id);
    props.onSetUnread?.(id, unread);
    setManualUnread((current) => unread
      ? current.includes(id) ? current : [...current, id]
      : current.filter((item) => item !== id));
  };
  const copyText = async (text: string, label: string) => {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
      else {
        const input = document.createElement('textarea');
        input.value = text;
        input.style.position = 'fixed';
        input.style.opacity = '0';
        document.body.append(input);
        input.select();
        const copied = document.execCommand('copy');
        input.remove();
        if (!copied) throw new Error(t("复制失败"));
      }
      setFeedback(label + t("已复制"));
    } catch { setFeedback(t("复制失败，请检查剪贴板权限")); }
  };
  const copyConversationDeepLink = (conversationId: string) => {
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(conversationId)) {
      setFeedback(t("此会话 ID 不符合 Atlas 深层链接格式"));
      return;
    }
    void copyText(`atlas://conversation/${encodeURIComponent(conversationId)}`, t("Atlas 深层链接"));
  };
  const detachFromProject = async (projectId: string, conversationId: string) => {
    try {
      await api(backend.apiBaseUrl, '/api/projects/' + encodeURIComponent(projectId) + '/conversations/' + encodeURIComponent(conversationId), { method: 'DELETE' });
      setProjects((current) => current.map((project) => project.project_id === projectId
        ? { ...project, conversation_ids: (project.conversation_ids ?? []).filter((id) => id !== conversationId) }
        : project));
      setFeedback(t("已从项目移除"));
    } catch (error) { setFeedback(t("移出项目失败：") + (error instanceof Error ? error.message : String(error))); }
  };
  const moveToProject = async (projectId: string, conversationId: string) => {
    const attached = projects.filter((project) => (project.conversation_ids ?? []).includes(conversationId));
    if (attached.length === 1 && attached[0].project_id === projectId) return;
    try {
      if (!attached.some((project) => project.project_id === projectId)) {
        await api(backend.apiBaseUrl, '/api/projects/' + encodeURIComponent(projectId) + '/conversations', { method: 'POST', json: { conversation_id: conversationId } });
      }
      for (const project of attached) {
        if (project.project_id !== projectId) {
          await api(backend.apiBaseUrl, '/api/projects/' + encodeURIComponent(project.project_id) + '/conversations/' + encodeURIComponent(conversationId), { method: 'DELETE' });
        }
      }
      setProjects((current) => current.map((project) => project.project_id === projectId
        ? { ...project, conversation_ids: [...new Set([...(project.conversation_ids ?? []), conversationId])] }
        : { ...project, conversation_ids: (project.conversation_ids ?? []).filter((id) => id !== conversationId) }));
      setFeedback(t("已移动到项目"));
    } catch (error) {
      void api<{ projects: Project[] }>(backend.apiBaseUrl, '/api/projects?include_conversations=true')
        .then((result) => setProjects(Array.isArray(result.projects) ? result.projects : []))
        .catch(() => undefined);
      setFeedback(t("移动项目失败：") + (error instanceof Error ? error.message : String(error)));
    }
  };
  const openWorkspace = async (conversation: ConversationSummary) => {
    const path = pathOf(conversation);
    if (!path || path.startsWith('ssh://') || !window.atlasDesktop?.openPath) return;
    try {
      const result = await window.atlasDesktop.openPath(path);
      setFeedback(result === 'opened' || result === 'revealed' ? t("已打开工作区目录") : t("打开目录失败：") + result);
    } catch (error) { setFeedback(t("打开目录失败：") + (error instanceof Error ? error.message : String(error))); }
  };
  const chooseConversationWorkspace = async (conversation: ConversationSummary) => {
    if (!props.onSetWorkspace || !window.atlasDesktop?.selectDirectory) return;
    try {
      const selected = await window.atlasDesktop.selectDirectory(pathOf(conversation) || undefined);
      if (!selected) return;
      props.onSetWorkspace(conversation.id, selected);
      setFeedback(t("已更改后续工作目录"));
    } catch (error) { setFeedback(t("更改工作目录失败：") + (error instanceof Error ? error.message : String(error))); }
  };
  const copyLogLocation = async (conversationId: string) => {
    try {
      const result = await api<{ path: string }>(backend.apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/log-location`);
      await copyText(result.path, t("会话日志数据库路径"));
    } catch (error) { setFeedback(t("读取会话日志路径失败：") + (error instanceof Error ? error.message : String(error))); }
  };
  const commitRename = () => {
    if (editing && editing.title.trim() && editing.title.trim() !== props.conversations.find((item) => item.id === editing.id)?.title) props.onRename(editing.id, editing.title.trim());
    setEditing(null);
  };
  const openContextAt = (key: string, x: number, y: number) => {
    setContextAnchor({ key, x: Math.max(0, Math.min(x, window.innerWidth - 220)), y: Math.max(0, Math.min(y, window.innerHeight - 48)) });
    setMenuOpenKey(key);
  };
  const openContext = (event: ReactMouseEvent, key: string) => {
    event.preventDefault(); event.stopPropagation();
    openContextAt(key, event.clientX, event.clientY);
  };
  const openContextFromKeyboard = (event: ReactKeyboardEvent, key: string) => {
    if (event.key !== 'ContextMenu' && !(event.key === 'F10' && event.shiftKey)) return;
    event.preventDefault(); event.stopPropagation();
    const bounds = event.currentTarget.getBoundingClientRect();
    openContextAt(key, bounds.left + Math.min(bounds.width / 2, 90), bounds.bottom);
  };
  const clearLongPress = () => {
    if (longPress.current) clearTimeout(longPress.current.timer);
    longPress.current = null;
  };
  const startLongPress = (event: ReactPointerEvent, key: string) => {
    clearLongPress();
    if (event.pointerType !== 'touch') return;
    const { clientX: x, clientY: y } = event;
    longPress.current = { key, x, y, timer: setTimeout(() => {
      suppressTouchClickUntil.current = Date.now() + 800;
      openContextAt(key, x, y);
      longPress.current = null;
    }, 550) };
  };
  const moveLongPress = (event: ReactPointerEvent) => {
    const touch = longPress.current;
    if (touch && Math.hypot(event.clientX - touch.x, event.clientY - touch.y) > 10) clearLongPress();
  };
  const canDropOn = (targetGroup: string) => {
    const source = dragged.current;
    if (!source) return false;
    if (source.kind === 'section') return source.id !== targetGroup && groups.some((group) => group.id === targetGroup);
    if (targetGroup === 'pinned' || targetGroup === 'archived') return true;
    if (mode === 'time' || mode === 'name') return source.groupId === targetGroup;
    if (mode === 'workspace') return Boolean(props.onSetWorkspace)
      && !props.conversations.find((item) => item.id === source.id)?.worktree_path
      && targetGroup !== 'workspace:无工作区';
    return targetGroup.startsWith(mode + ':');
  };
  const dropConversation = (targetGroup: string, targetId?: string) => {
    const source = dragged.current;
    const allowed = canDropOn(targetGroup);
    dragged.current = null;
    setDraggingConversation(false);
    if (!source || !allowed) return;
    if (source.kind === 'section') {
      setSectionOrder(moveBefore(groups.map((group) => group.id), source.id, targetGroup));
      return;
    }
    if (source.id === targetId) return;
    if (targetGroup !== 'pinned' && props.pinned.includes(source.id)) props.onTogglePinned(source.id);
    if (targetGroup !== 'archived' && props.archived.includes(source.id)) props.onToggleArchived(source.id);
    if (mode === 'custom' && targetGroup.startsWith('custom:')) {
      const customId = targetGroup.slice('custom:'.length);
      setCustomMembers((current) => {
        const next = { ...current };
        if (customId === 'unassigned') delete next[source.id];
        else next[source.id] = customId;
        return next;
      });
    }
    if (mode === 'project' && targetGroup.startsWith('project:')) {
      const projectId = targetGroup.slice('project:'.length);
      if (projectId === 'unassigned') {
        for (const project of projects) if ((project.conversation_ids ?? []).includes(source.id)) void detachFromProject(project.project_id, source.id);
      } else {
        void moveToProject(projectId, source.id);
      }
    }
    if (mode === 'label' && targetGroup.startsWith('label:')) setLabels((current) => {
      const next = { ...current };
      if (targetGroup === 'label:none') delete next[source.id];
      else next[source.id] = [...new Set([...(next[source.id] ?? []), targetGroup.slice('label:'.length)])];
      return next;
    });
    if (mode === 'workspace' && targetGroup.startsWith('workspace:')) props.onSetWorkspace?.(source.id, targetGroup.slice('workspace:'.length));
    if (targetGroup === 'pinned' && !props.pinned.includes(source.id)) props.onTogglePinned(source.id);
    if (targetGroup === 'archived' && !props.archived.includes(source.id)) props.onToggleArchived(source.id);
    const visible = [...new Set([...pinnedItems, ...groups.flatMap((group) => group.items), ...archivedItems].map((item) => item.id))];
    const targetItems = groups.find((group) => group.id === targetGroup)?.items.map((item) => item.id).filter((id) => id !== source.id) ?? [];
    const lastIndex = targetItems.length ? visible.indexOf(targetItems[targetItems.length - 1]) : -1;
    const beforeId = targetId ?? (lastIndex >= 0 ? visible[lastIndex + 1] : undefined);
    setManualOrder(moveBefore([...new Set([...manualOrder, ...visible])], source.id, beforeId));
  };
  const bulk = (action: 'pin' | 'unread' | 'archive' | 'delete' | 'export-md' | 'export-json') => {
    const targets = [...new Set(selectedIds.filter((id) => props.conversations.some((conversation) => conversation.id === id)))];
    if (action === 'pin') targets.filter((id) => !props.pinned.includes(id) && !props.archived.includes(id)).forEach(props.onTogglePinned);
    if (action === 'unread') targets.forEach((id) => setUnread(id, true));
    if (action === 'archive') {
      if (!confirmBulkArchive) { setConfirmBulkArchive(true); return; }
      targets.filter((id) => !props.archived.includes(id)).forEach(props.onToggleArchived);
      setConfirmBulkArchive(false);
    }
    if (action === 'delete') {
      if (!confirmBulkDelete) { setConfirmBulkDelete(true); return; }
      targets.forEach(props.onDelete);
      setConfirmBulkDelete(false);
      setSelectedIds([]);
      setSelectionMode(false);
    }
    if (action === 'export-md') targets.forEach((id) => props.onExport(id, 'md'));
    if (action === 'export-json') targets.forEach((id) => props.onExport(id, 'json'));
  };
  const clearArchived = async () => {
    if (!confirmClearArchived) { setConfirmClearArchived(true); return; }
    const targets = allArchivedIds;
    setClearingArchived(true);
    try {
      const results = await props.onDeleteMany(targets);
      const deleted = results.filter((item) => item.status === 'deleted').map((item) => item.conversation_id);
      props.onDeletedMany(deleted);
      const failed = results.filter((item) => item.status === 'failed');
      setFeedback(failed.length ? t(`已删除 ${deleted.length} 项；${failed.length} 项失败：${failed.map((item) => `${item.conversation_id}：${item.reason}`).join('；')}`) : t(`已删除全部 ${deleted.length} 个归档会话。`));
    } catch (error) {
      setFeedback(t(`清理归档失败：${error instanceof Error ? error.message : String(error)}`));
    } finally {
      setClearingArchived(false); setConfirmClearArchived(false);
    }
  };
  const createCustomGroup = () => {
    const editor = groupEditor;
    const name = editor?.name.trim();
    if (!editor || !name) return;
    const color = /^#[0-9a-f]{6}$/i.test(editor.color) ? editor.color : CUSTOM_GROUP_COLORS[customGroups.length % CUSTOM_GROUP_COLORS.length];
    if (editor.id) setCustomGroups((current) => current.map((group) => group.id === editor.id ? { ...group, name, color } : group));
    else setCustomGroups((current) => [...current, { id: crypto.randomUUID(), name, color }]);
    setMode('custom');
    setGroupEditor(null);
  };
  const removeCustomGroup = (id: string) => {
    setCustomGroups((current) => current.filter((group) => group.id !== id));
    setCustomMembers((current) => Object.fromEntries(Object.entries(current).filter(([, groupId]) => groupId !== id)));
  };

  const row = (conversation: ConversationSummary, groupId = 'all') => {
    const key = groupId + ':' + conversation.id;
    const navigationIndex = props.conversations.findIndex((item) => item.id === conversation.id);
    const previousConversation = navigationIndex >= 0 ? props.conversations[navigationIndex + 1] : undefined;
    const nextConversation = navigationIndex > 0 ? props.conversations[navigationIndex - 1] : undefined;
    const current = conversation.id === props.activeConversationId && props.view === 'chat';
    const isPinned = props.pinned.includes(conversation.id);
    const isArchived = props.archived.includes(conversation.id);
    const unread = isUnread(conversation.id);
    const subtaskUnreadCount = props.subtaskUnreadCounts?.[conversation.id] ?? 0;
    const running = isRunning(conversation.id);
    const run = [...(props.runs ?? [])].reverse().find((item) => item.conversationId === conversation.id && !['completed', 'failed', 'cancelled'].includes(item.status));
    const background = Boolean(run?.background);
    const waiting = isWaiting(conversation);
    const pendingKind = projectedStatus.get(conversation.id)?.pendingKind;
    const waitingLabel = pendingKind === 'approval' ? '等待审批' : pendingKind === 'question' ? '等待回答'
      : pendingKind === 'plan' ? '等待确认计划' : pendingKind === 'trust' ? '等待信任确认' : '等待输入或审批';
    const completed = ['completed', 'succeeded', 'success'].includes(activityStatus(conversation.id));
    const failed = ['failed', 'error'].includes(activityStatus(conversation.id));
    const queued = props.queued?.[conversation.id] ?? 0;
    const workspace = pathOf(conversation);
    const updatedAt = stringValue(conversation.updated_at) || stringValue(recordOf(conversation).created_at);
    const updatedLabel = relativeSessionTime(updatedAt);
    const badge = primarySessionBadge({ waiting, running, unread, completed, failed });
    if (editing?.id === conversation.id) {
      return <input key={key} autoFocus aria-label={t("会话名称")} value={editing.title}
        onChange={(event) => setEditing({ id: conversation.id, title: event.target.value })}
        onBlur={commitRename}
        onKeyDown={(event) => { if (event.defaultPrevented || isImeComposing(event)) return; if (isSubmitEnter(event)) { event.preventDefault(); commitRename(); } else if (event.key === 'Escape') { event.preventDefault(); setEditing(null); } }}
        className="block w-full rounded-lg bg-sunken px-2.5 py-1.5 text-[13px] text-fg shadow-[inset_0_0_0_1px_var(--brand)]" />;
    }
    return <div key={key} draggable onDragStart={(event) => {
      clearLongPress();
      dragged.current = { kind: 'conversation', id: conversation.id, groupId };
      setDraggingConversation(true);
      event.dataTransfer.setData('text/plain', conversation.id);
      event.dataTransfer.effectAllowed = 'move';
    }} onDragEnd={() => { dragged.current = null; setDraggingConversation(false); }} onDragOver={(event) => { if (canDropOn(groupId)) event.preventDefault(); }} onDrop={(event) => {
      event.preventDefault(); event.stopPropagation(); dropConversation(groupId, conversation.id);
    }} onContextMenu={(event) => openContext(event, key)} onKeyDown={(event) => openContextFromKeyboard(event, key)}
      onPointerDown={(event) => startLongPress(event, key)} onPointerMove={moveLongPress}
      onPointerUp={clearLongPress} onPointerCancel={clearLongPress} onPointerLeave={clearLongPress}
      data-session-row={conversation.id} style={{ height: SESSION_ROW_HEIGHT }}
      className={cn('group relative flex cursor-grab items-center rounded-md', current ? 'bg-selected' : 'hover:bg-hover')} data-current={current || undefined}>
      {selectionMode && <input type="checkbox" aria-label={'选择 ' + conversation.title} checked={selectedIds.includes(conversation.id)}
        onChange={() => toggleSelected(conversation.id)} className="ml-2 accent-[var(--brand)]" />}
      <button title={displayTitle(conversation.title)} aria-current={current ? 'page' : undefined}
        aria-label={displayTitle(conversation.title) + (waiting ? `，${waitingLabel}` : running ? '，正在运行' : failed ? '，运行失败' : completed ? '，已完成' : '') + (unread ? '，有新结果' : '') + (queued ? `，${queued} 条待发送` : '')}
        disabled={props.loadingConversationId === conversation.id}
        onClick={(event) => { if (Date.now() < suppressTouchClickUntil.current) { event.preventDefault(); return; } selectionMode ? toggleSelected(conversation.id) : props.onOpenConversation(conversation); }}
        onDoubleClick={() => setEditing({ id: conversation.id, title: conversation.title })}
        className={cn('flex min-h-8 min-w-0 flex-1 items-center gap-1.5 rounded-md py-1 pr-7 pl-2 text-left text-[13px] focus-visible:ring-inset disabled:opacity-60', current ? 'font-semibold text-heading' : 'text-fg-2 group-hover:text-fg')}>
        {waiting
          ? <i className="size-2 shrink-0 rounded-full bg-brand" aria-label={waitingLabel} title={waitingLabel} />
          : running
            ? <i className="size-2 shrink-0 rounded-full bg-brand motion-safe:animate-pulse" aria-label={t("正在运行")} title={t("正在运行")} />
            : failed
              ? <i className="size-2 shrink-0 rounded-full bg-danger" aria-label={t("运行失败")} title={t("运行失败")} />
              : completed
                ? <Check size={12} className="shrink-0 text-ok" aria-label={t("已完成")} />
                : unread
              ? <i className="size-2 shrink-0 rounded-full bg-ok" aria-label={t("有新结果")} title={t("有新结果")} />
              : labels[conversation.id]?.length ? <span className="flex shrink-0 gap-0.5" aria-label={labels[conversation.id].map((id) => labelDefs.find((label) => label.id === id)?.name ?? id).join('、')}>{labels[conversation.id].slice(0, 3).map((id) => <i key={id} className="size-2 rounded-[3px]" style={{ background: labelDefs.find((label) => label.id === id)?.color }} />)}</span>
                : null}
        <span className="min-w-0 flex-1 truncate text-[13px]" title={displayTitle(conversation.title)}>{displayTitle(conversation.title)}</span>
        {updatedLabel && <time className="sr-only shrink-0 tabular-nums text-[11px] text-fg-2 @min-[230px]:not-sr-only" dateTime={updatedAt || undefined}>{updatedLabel}</time>}
        {background && run && !mini && <span className="shrink-0 whitespace-nowrap rounded bg-brand/10 px-1.5 py-0.5 text-[10px] text-brand">{t(`后台 · ${run.status === 'waiting' ? '等待你' : run.status === 'paused' ? '已暂停' : run.phase === 'verification' ? '验证' : run.phase === 'execution' ? '执行' : '规划'}`)}</span>}
        {(conversation.worktree_path || conversation.worktree_branch) && <GitBranch size={12} className="shrink-0 text-fg-3" aria-label={'工作树' + (conversation.worktree_branch ? '：' + conversation.worktree_branch : '')} />}
        {!mini && badge && (badge.kind === 'waiting' || badge.kind === 'running' || badge.kind === 'unread') && <span data-session-badge={badge.kind}
          aria-label={badge.label} title={badge.label}
          className={cn('sr-only shrink-0 whitespace-nowrap rounded px-1 text-[10px] font-medium tabular-nums @min-[245px]:not-sr-only', badge.kind === 'unread' ? 'bg-ok-soft text-ok' : 'bg-brand-soft text-brand')}>{badge.short}</span>}
        {unread && (waiting || running || completed || failed) && <i className="size-2 shrink-0 rounded-full bg-ok" aria-label={t("有新结果")} />}
        {subtaskUnreadCount > 0 && <span className="shrink-0 whitespace-nowrap rounded bg-brand/15 px-1.5 text-[10px] font-medium tabular-nums text-brand" aria-label={t(`${subtaskUnreadCount} 条子任务未读更新`)}>{t(`${subtaskUnreadCount} 条更新`)}</span>}
        {queued > 0 && <span className="shrink-0 whitespace-nowrap rounded bg-brand/15 px-1 text-[10px] tabular-nums text-brand" title={t(`${queued} 条消息待发送`)}>{queued}</span>}
      </button>
      <Menu open={menuOpenKey === key} onOpenChange={(open) => {
        setMenuOpenKey(open ? key : '');
        if (!open) { setContextAnchor(null); setConfirmDelete(''); setConfirmArchive(''); }
      }}>
        <MenuTrigger asChild>
          <button ref={(node) => { if (node) triggerRefs.current.set(key, node); else triggerRefs.current.delete(key); }}
            aria-label={conversation.title + ' 的更多操作'}
            style={contextAnchor?.key === key ? { position: 'fixed', left: contextAnchor.x, top: contextAnchor.y, width: 1, height: 1, opacity: 0 } : undefined}
            className="absolute right-1 grid size-7 place-items-center rounded-lg text-fg-3 opacity-0 transition-opacity duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100">
            <MoreHorizontal size={15} />
          </button>
        </MenuTrigger>
        <MenuContent align="start" className="min-w-[205px]">
          <MenuLabel>{conversation.title || t("会话操作")}</MenuLabel>
          <MenuItem onSelect={() => setDetails(conversation)}><Info />{t("会话信息")}</MenuItem>
          <MenuItem onSelect={() => setActivityConversation(conversation)}><Repeat />{t("运行动态")}</MenuItem>
          {run && <>
            <MenuItem disabled={!props.onPauseRun} onSelect={() => props.onPauseRun?.(run.id)}>{run.status === 'paused' ? <Play /> : <Pause />}{run.status === 'paused' ? t("继续后台任务") : t("暂停后台任务")}</MenuItem>
            <MenuItem disabled={!props.onStopRun} onSelect={() => props.onStopRun?.(run.id)}><Square />{t("终止任务")}</MenuItem>
          </>}
          <MenuItem disabled={!previousConversation} onSelect={() => { if (previousConversation) props.onOpenConversation(previousConversation); }}><ChevronLeft />{t("上一个会话（更早）")}</MenuItem>
          <MenuItem disabled={!nextConversation} onSelect={() => { if (nextConversation) props.onOpenConversation(nextConversation); }}><ChevronRight />{t("下一个会话（更新）")}</MenuItem>
          <MenuItem onSelect={() => setEditing({ id: conversation.id, title: conversation.title })}><Pencil />{t("重命名")}</MenuItem>
          <MenuItem onSelect={() => setManualOrder((current) => [conversation.id, ...current.filter((id) => id !== conversation.id)])}><ArrowUpDown />{t("移到顶部")}</MenuItem>
          <div className="flex items-center gap-1.5 px-2.5 py-1.5" role="group" aria-label={t("颜色标签")}>
            {labelDefs.map((label) => <button key={label.id} type="button" aria-label={label.name + '标签'} aria-pressed={labels[conversation.id]?.includes(label.id) ?? false}
              onClick={() => setLabel(conversation.id, label.id)}
              className="grid size-5 place-items-center rounded-full outline-none ring-offset-1 ring-offset-[var(--overlay)] hover:ring-2 hover:ring-line-strong focus-visible:ring-2 focus-visible:ring-brand"
              style={{ background: label.color }}>{labels[conversation.id]?.includes(label.id) && <Check size={11} className="text-white" strokeWidth={3} />}</button>)}
            <button type="button" aria-label={t("创建自定义标签")} title={t("创建标签（名称和颜色）")} className="grid size-5 place-items-center rounded-full border border-line text-fg-2 hover:bg-hover" onClick={() => {
              const name = window.prompt('新标签名称'); if (!name?.trim()) return;
              const color = window.prompt('标签颜色（十六进制，例如 #3e63dd）', '#3e63dd')?.trim() ?? '';
              if (!/^#[0-9a-f]{6}$/i.test(color)) { setFeedback(t("标签颜色需要是 #RRGGBB 格式")); return; }
              const definition = { id: `custom-${crypto.randomUUID()}`, name: name.trim().slice(0, 32), color };
              setLabelDefs((current) => [...current, definition]); setLabels((current) => ({ ...current, [conversation.id]: [...(current[conversation.id] ?? []), definition.id] }));
            }}>+</button>
          </div>
          <MenuItem onSelect={() => void copyText(conversation.id, t("会话 ID"))}><Copy />{t("复制会话 ID")}</MenuItem>
          <MenuItem onSelect={() => copyConversationDeepLink(conversation.id)}><Copy />{t("复制 Atlas 深层链接")}</MenuItem>
          <MenuItem onSelect={() => void copyLogLocation(conversation.id)}><Copy />{t("复制会话日志数据库路径")}</MenuItem>
          <MenuItem disabled={!workspace} onSelect={() => void copyText(workspace, t("工作区路径"))}><Copy />{t("复制工作区路径")}</MenuItem>
          <MenuItem disabled={!window.atlasDesktop?.openPath || !workspace || workspace.startsWith('ssh://')} onSelect={() => void openWorkspace(conversation)}><Folder />{t("在资源管理器打开工作区")}</MenuItem>
          <MenuItem disabled={!window.atlasDesktop?.selectDirectory || !props.onSetWorkspace} onSelect={() => void chooseConversationWorkspace(conversation)}><FolderOpen />{t("更改后续工作目录")}</MenuItem>
          <MenuItem disabled={!props.onSetUnread} onSelect={() => setUnread(conversation.id, !unread)}><Check />{unread ? t("标记已读") : t("标记未读")}</MenuItem>
          {!isArchived && <MenuItem onSelect={() => props.onTogglePinned(conversation.id)}>{isPinned ? <><PinOff />{t("取消置顶")}</> : <><Pin />{t("置顶")}</>}</MenuItem>}
          <MenuItem onSelect={(event) => {
            if (isArchived) { props.onToggleArchived(conversation.id); return; }
            if (confirmArchive === key) { props.onToggleArchived(conversation.id); setConfirmArchive(''); return; }
            event.preventDefault(); setConfirmArchive(key);
          }}>{isArchived ? <><ArchiveRestore />{t("移出归档")}</> : <><Archive />{confirmArchive === key ? t("确认归档") : t("归档")}</>}</MenuItem>
          {projects.length > 0 && <>
            <MenuSeparator /><MenuLabel>{t(`项目关联`)}</MenuLabel>
            {projects.map((project) => {
              const attached = (project.conversation_ids ?? []).includes(conversation.id);
              return <MenuItem key={project.project_id} checked={attached} onSelect={() => void moveToProject(project.project_id, conversation.id)}>
                <Folder />{attached ? t("当前项目：") + project.name : t("移动到 ") + project.name}
              </MenuItem>;
            })}
          </>}
          {customGroups.length > 0 && <>
            <MenuSeparator /><MenuLabel>{t(`移动到自定义分组`)}</MenuLabel>
            <MenuItem checked={!customMembers[conversation.id]} onSelect={() => setCustomMembers((current) => {
              const next = { ...current }; delete next[conversation.id]; return next;
            })}>{t("未分组")}</MenuItem>
            {customGroups.map((group) => <MenuItem key={group.id} checked={customMembers[conversation.id] === group.id}
              onSelect={() => setCustomMembers((current) => ({ ...current, [conversation.id]: group.id }))}><Users />{group.name}</MenuItem>)}
          </>}
          {props.onOpenBeside && !current && props.view === 'chat' && <MenuItem onSelect={() => props.onOpenBeside?.(conversation.id)}><Columns2 />{t("在旁边打开")}</MenuItem>}
          {props.onOpenInWindow && <MenuItem onSelect={() => props.onOpenInWindow?.(conversation.id)}><AppWindow />{t("在新窗口打开")}</MenuItem>}
          <MenuItem onSelect={() => props.onDuplicate(conversation.id)}><CopyPlus />{t("复制一份")}</MenuItem>
          <MenuItem onSelect={() => props.onExport(conversation.id, 'md')}><Download />{t("导出为 Markdown")}</MenuItem>
          <MenuItem onSelect={() => props.onExport(conversation.id, 'json')}><Download />{t("导出为 JSON")}</MenuItem>
          <MenuItem onSelect={() => props.onExport(conversation.id, 'jsonl')}><Download />{t("导出为 JSONL")}</MenuItem>
          <MenuItem onSelect={() => props.onExport(conversation.id, 'html')}><Download />{t("导出为 HTML")}</MenuItem>
          <MenuItem onSelect={() => props.onExport(conversation.id, 'jsonl', true)}><Download />{t("导出并用编辑器打开（JSONL）")}</MenuItem>
          <MenuSeparator />
          <MenuItem onSelect={(event) => {
            if (confirmDelete === key) { props.onDelete(conversation.id); setConfirmDelete(''); return; }
            event.preventDefault(); setConfirmDelete(key);
          }}><span className="flex items-center gap-2.5 text-danger [&_svg]:!text-danger"><Trash2 />{confirmDelete === key ? t("再点一次确认删除") : t("删除")}</span></MenuItem>
        </MenuContent>
      </Menu>
    </div>;
  };

  const toggleSection = (id: string) => {
    const willCollapse = !collapsed[id];
    setCollapsed((current) => ({ ...current, [id]: willCollapse }));
    if (willCollapse) setGroupLimits((current) => {
      const next = { ...current };
      delete next[id];
      return next;
    });
  };
  const showMoreInGroup = (sectionId: string, total: number) => {
    setGroupLimits((current) => ({ ...current, [sectionId]: nextGroupLimit(current[sectionId] ?? SESSION_GROUP_PAGE_SIZE, total) }));
  };
  const sectionLimit = (section: Section) => {
    const activeIndex = section.items.findIndex((item) => item.id === props.activeConversationId && props.view === 'chat');
    return effectiveGroupLimit(section.items.length, groupLimits[section.id] ?? SESSION_GROUP_PAGE_SIZE, activeIndex, Boolean(query));
  };
  const renderSectionHeader = (section: Section) => {
    const project = section.id.startsWith('project:') ? projects.find((item) => `project:${item.project_id}` === section.id) : undefined;
    const customGroup = section.custom ? customGroups.find((group) => `custom:${group.id}` === section.id) : undefined;
    const archiveableProjectConversations = project
      ? props.conversations.filter((item) => (project.conversation_ids ?? []).includes(item.id) && !props.archived.includes(item.id))
      : [];
    return <div draggable onDragStart={(event) => {
      dragged.current = { kind: 'section', id: section.id };
      event.dataTransfer.setData('text/plain', 'section:' + section.id);
      event.dataTransfer.effectAllowed = 'move';
    }} onDragEnd={() => { dragged.current = null; }}
    className="group/section flex items-center gap-1 rounded-md px-1">
      <button ref={(node) => { if (node) sectionRefs.current.set(section.id, node); else sectionRefs.current.delete(section.id); }}
        aria-expanded={!collapsed[section.id]} onClick={() => toggleSection(section.id)}
        className="flex min-w-0 flex-1 items-center gap-1.5 py-1 text-left text-[11.5px] font-semibold text-fg-2 hover:text-fg">
        <ChevronRight size={13} className={cn('shrink-0 transition-transform duration-150 ease-[var(--ease-out)]', !collapsed[section.id] && 'rotate-90')} aria-hidden="true" />
        {project && <ProjectIcon icon={project.icon} color={project.color || undefined} size={13} />}
        {customGroup?.color && <i data-group-color={customGroup.color} aria-hidden="true" className="size-2 shrink-0 rounded-full ring-1 ring-inset ring-black/10" style={{ background: customGroup.color }} />}
        <span title={section.label} className="truncate">{section.label}</span><span className="shrink-0 tabular-nums">{section.items.length}</span>
      </button>
      <GripVertical size={13} className="shrink-0 text-fg-3 opacity-0 group-hover/section:opacity-100" aria-hidden="true" />
      {section.custom && section.id !== 'custom:unassigned' && <Menu>
        <MenuTrigger asChild><button aria-label={section.label + ' 分组操作'} className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><MoreHorizontal size={14} /></button></MenuTrigger>
        <MenuContent align="end">
          <MenuItem onSelect={() => setGroupEditor({ id: section.id.slice('custom:'.length), name: section.label, color: customGroup?.color ?? '' })}><Pencil />{t("重命名分组")}</MenuItem>
          <MenuItem onSelect={() => setGroupEditor({ id: section.id.slice('custom:'.length), name: section.label, color: customGroup?.color ?? '' })}><Palette />{t("更改分组颜色")}</MenuItem>
          <MenuItem onSelect={() => removeCustomGroup(section.id.slice('custom:'.length))}><Trash2 />{t("删除分组")}</MenuItem>
        </MenuContent>
      </Menu>}
      {project && <Menu>
        <MenuTrigger asChild><button aria-label={project.name + ' 项目操作'} className="grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><MoreHorizontal size={14} /></button></MenuTrigger>
        <MenuContent align="end">
          <MenuItem onSelect={() => window.dispatchEvent(new CustomEvent('atlas:new-project-conversation', { detail: { project } }))}><Plus />{t("在此项目中新建会话")}</MenuItem>
          <MenuItem onSelect={() => void api(backend.apiBaseUrl, `/api/projects/${encodeURIComponent(project.project_id)}`, { method: 'PUT', json: { pinned: !project.pinned } }).then(() => {
            setProjects((items) => items.map((item) => item.project_id === project.project_id ? { ...item, pinned: !project.pinned } : item));
          }).catch((error) => setFeedback(t("项目置顶设置失败：") + String(error)))}><Pin />{project.pinned ? t("取消置顶") : t("置顶项目")}</MenuItem>
          <MenuItem onSelect={() => {
            const name = window.prompt('项目名称', project.name); if (!name?.trim()) return;
            const color = window.prompt('项目颜色（十六进制，例如 #5274d9）', project.color || '#5274d9');
            if (color === null) return;
            void api(backend.apiBaseUrl, `/api/projects/${encodeURIComponent(project.project_id)}`, { method: 'PUT', json: { name: name.trim(), color } }).then(() => {
              setProjects((items) => items.map((item) => item.project_id === project.project_id ? { ...item, name: name.trim(), color } : item));
            }).catch((error) => setFeedback(t("项目设置保存失败：") + String(error)));
          }}><Pencil />{t("改名或改色")}</MenuItem>
          <MenuItem onSelect={() => {
            const workspace_path = window.prompt('新会话默认工作目录', project.workspace_path || ''); if (workspace_path === null) return;
            const default_model = window.prompt('默认模型 ID（留空使用全局模型）', project.default_model || ''); if (default_model === null) return;
            void api(backend.apiBaseUrl, `/api/projects/${encodeURIComponent(project.project_id)}`, { method: 'PUT', json: { workspace_path, default_model } }).then(() => {
              setProjects((items) => items.map((item) => item.project_id === project.project_id ? { ...item, workspace_path, default_model } : item));
            }).catch((error) => setFeedback(t("项目默认值保存失败：") + String(error)));
          }}><Folder />{t("设置新会话默认值")}</MenuItem>
          <MenuItem onSelect={() => {
            if (!window.confirm(t(`删除项目“${project.name}”？项目记忆将先按你的选择处理。`))) return;
            const memoryAction=window.prompt('项目记忆如何处理？输入 delete 删除、global 并入全局、archive 保留归档。', 'archive');
            if(memoryAction!=='delete'&&memoryAction!=='global'&&memoryAction!=='archive')return;
            void api(backend.apiBaseUrl, `/api/projects/${encodeURIComponent(project.project_id)}?memory_action=${memoryAction}`, { method: 'DELETE' }).then(() => setProjects((items) => items.filter((item) => item.project_id !== project.project_id)))
              .catch((error) => setFeedback(t("项目删除失败：") + String(error)));
          }}><Trash2 />{t("删除项目")}</MenuItem>
          <MenuSeparator />
          <MenuItem disabled={!archiveableProjectConversations.length} onSelect={(event) => {
            if (confirmProjectArchive !== section.id) { event.preventDefault(); setConfirmProjectArchive(section.id); return; }
            archiveableProjectConversations.forEach((item) => props.onToggleArchived(item.id));
            setConfirmProjectArchive('');
          }}><Archive />{confirmProjectArchive === section.id
            ? t(`确认归档 ${archiveableProjectConversations.length} 个会话`)
            : t(`归档项目会话 (${archiveableProjectConversations.length})`)}</MenuItem>
        </MenuContent>
      </Menu>}
    </div>;
  };

  const selectableItems = [...allMatched, ...archivedItems.filter((item) => !allMatched.some((matchedItem) => matchedItem.id === item.id))];
  const filteredSelectedCount = new Set(selectedIds.filter((id) => selectableItems.some((item) => item.id === id))).size;
  const visibleProjects = activeProjects.filter((project) => project.name.toLocaleLowerCase().includes(projectPickerQuery.trim().toLocaleLowerCase()));
  const selectedActivityEvents = activityEvents.filter((item) => item.conversation_id === activityConversation?.id).reverse();
  const selectedGroup = groups.find((group) => group.id === focusSectionId) ?? groups[0];
  const archiveOpen = showArchived || statusFilter === 'archived';
  const historyEntries: HistoryEntry[] = [];
  const appendSectionRows = (sectionId: string, items: ConversationSummary[], groupId: string, limit: number) => {
    items.slice(0, limit).forEach((item) => historyEntries.push({ key: `${groupId}:${item.id}`, kind: 'row', conversation: item, groupId }));
    if (limit < items.length) historyEntries.push({ key: `${sectionId}:more`, kind: 'more', sectionId, total: items.length, limit });
  };
  if (pinnedItems.length > 0 || draggingConversation) {
    historyEntries.push({ key: 'pinned:header', kind: 'pinned-header', count: pinnedItems.length });
    const pinnedLimit = effectiveGroupLimit(pinnedItems.length, groupLimits.pinned ?? (pinnedItems.length > 20 ? 20 : pinnedItems.length), -1, Boolean(query));
    appendSectionRows('pinned', pinnedItems, 'pinned', pinnedLimit);
    if (!pinnedItems.length) historyEntries.push({ key: 'pinned:empty', kind: 'empty', sectionId: 'pinned', text: t('拖到这里置顶') });
  }
  for (const section of groups) {
    historyEntries.push({ key: `section:${section.id}`, kind: 'section-header', section });
    if (collapsed[section.id]) continue;
    appendSectionRows(section.id, section.items, section.id, sectionLimit(section));
    if (!section.items.length) historyEntries.push({ key: `${section.id}:empty`, kind: 'empty', sectionId: section.id, text: t('将会话拖到这里') });
  }
  if (archivedItems.length > 0 || draggingConversation) {
    historyEntries.push({ key: 'archive:header', kind: 'archive-header', count: archivedItems.length, open: archiveOpen });
    if (archiveOpen) {
      for (const group of archivedWorkspaceGroups) {
        historyEntries.push({ key: `archive:workspace:${group.id}`, kind: 'archive-workspace', groupId: group.id, label: group.label, count: group.items.length });
        const limitKey = `archive:${group.id}`;
        const limit = effectiveGroupLimit(group.items.length, groupLimits[limitKey] ?? SESSION_GROUP_PAGE_SIZE, -1, Boolean(query));
        group.items.slice(0, limit).forEach((item) => historyEntries.push({ key: `archived:${group.id}:${item.id}`, kind: 'row', conversation: item, groupId: 'archived' }));
        if (limit < group.items.length) historyEntries.push({ key: `${limitKey}:more`, kind: 'more', sectionId: limitKey, total: group.items.length, limit });
      }
      historyEntries.push({ key: 'archive:actions', kind: 'archive-actions', count: allArchivedIds.length });
    } else if (!archivedItems.length) {
      historyEntries.push({ key: 'archive:empty', kind: 'archive-empty' });
    }
  }
  const historyEntryHeight = (entry: HistoryEntry) => entry.kind === 'row'
    ? SESSION_ROW_HEIGHT
    : ['section-header', 'pinned-header', 'archive-header', 'archive-workspace'].includes(entry.kind)
      ? SESSION_SECTION_HEADER_HEIGHT
      : SESSION_LIST_FOOTER_HEIGHT;
  const historyHeights = historyEntries.map(historyEntryHeight);
  const historyVirtualized = shouldVirtualizeSessionList(props.conversations.length) || historyEntries.length > 80;
  const historyWindow = historyVirtualized
    ? computeVirtualEntryWindow(historyHeights, scrollMetrics.top, scrollMetrics.height || 640, undefined, scrollMetrics.listTop)
    : { start: 0, end: historyEntries.length, topSpacer: 0, bottomSpacer: 0 };
  const renderHistoryEntry = (entry: HistoryEntry) => {
    if (entry.kind === 'pinned-header') return <h3 className="m-0 px-2.5 pb-1 text-[11.5px] font-medium text-fg-3">{t("置顶")} <span className="tabular-nums">{entry.count}</span></h3>;
    if (entry.kind === 'section-header') {
      const section = entry.section;
      return <div onDragOver={(event) => { if (canDropOn(section.id)) event.preventDefault(); }} onDrop={(event) => { event.preventDefault(); dropConversation(section.id); }} className="mb-1">
        {renderSectionHeader(section)}
      </div>;
    }
    if (entry.kind === 'row') return row(entry.conversation, entry.groupId);
    if (entry.kind === 'more') return <button type="button" data-session-show-more={entry.sectionId} onClick={() => showMoreInGroup(entry.sectionId, entry.total)}
      className="w-full rounded-md px-2.5 py-1 text-left text-[11.5px] text-fg-3 hover:bg-hover hover:text-fg">
      {t(`显示更多（还有 ${entry.total - entry.limit} 条）`)}
    </button>;
    if (entry.kind === 'empty') return <div onDragOver={(event) => { if (canDropOn(entry.sectionId)) event.preventDefault(); }} onDrop={(event) => { event.preventDefault(); dropConversation(entry.sectionId); }} className="rounded-lg px-3 py-2 text-[11px] text-fg-3">{entry.text}</div>;
    if (entry.kind === 'archive-header') return <button onClick={() => setShowArchived((value) => !value)} aria-expanded={entry.open}
      className="flex w-full items-center gap-1 px-2.5 pb-1 text-left text-[11.5px] font-medium text-fg-3 hover:text-fg">
      <ChevronRight size={13} className={cn('transition-transform duration-150 ease-[var(--ease-out)]', entry.open && 'rotate-90')} aria-hidden="true" />{t("已归档")} <span className="tabular-nums">{entry.count}</span>
    </button>;
    if (entry.kind === 'archive-workspace') {
      const group = archivedWorkspaceGroups.find((item) => item.id === entry.groupId);
      return <div data-archive-workspace={entry.groupId} className="group/archive flex items-center gap-1 px-2.5 py-1 text-[11px] font-medium text-fg-3">
        <Folder size={12} className="shrink-0" aria-hidden="true" />
        <span className="min-w-0 flex-1 truncate" title={entry.label}>{entry.label}</span>
        <span className="shrink-0 tabular-nums">{entry.count}</span>
        {group && <button type="button" aria-label={t(`恢复 ${entry.label} 的 ${entry.count} 个归档会话`)} title={t("恢复此工作区的全部归档")}
          onClick={() => group.items.forEach((item) => props.onToggleArchived(item.id))}
          className="hidden shrink-0 rounded p-0.5 text-fg-3 hover:bg-hover hover:text-fg group-hover/archive:grid"><ArchiveRestore size={12} /></button>}
      </div>;
    }
    if (entry.kind === 'archive-actions') return <div className="flex items-center justify-between gap-2 px-2.5 pt-1">
      <span className="text-[11.5px] text-fg-3">{t("可删除")} <span className="tabular-nums">{entry.count}</span> 个</span>
      <button type="button" disabled={clearingArchived} aria-label={t(`${confirmClearArchived ? '确认删除全部归档' : '删除全部归档'}，${entry.count} 个会话`)}
        onClick={() => void clearArchived()} className="rounded px-2 py-1 text-[11.5px] text-danger hover:bg-danger/10 disabled:opacity-50">
        {clearingArchived ? t("正在删除…") : confirmClearArchived ? t(`确认删除 ${entry.count} 个`) : t(`删除全部归档 (${entry.count})`)}
      </button>
    </div>;
    return <p className="m-0 px-2.5 py-1 text-[11px] text-fg-3">{t('拖到这里归档')}</p>;
  };
  // One floating panel: the drag width from Layout is the base, and the zoom choice moves it ±.
  const baseWidth = props.panelWidth && props.panelWidth > 0 ? props.panelWidth : 256;
  const zoomWidths: Record<SidebarZoom, number> = {
    compact: Math.min(430, Math.max(180, Math.round(baseWidth - 16))),
    default: Math.min(430, Math.max(180, Math.round(baseWidth))),
    wide: Math.min(430, Math.max(180, Math.round(baseWidth + 24))),
  };
  const panelWidth = zoomWidths[zoom];
  const panelStyle = { width: panelWidth };
  const iconButton = (current: boolean) => cn('pressable grid size-9 place-items-center rounded-lg',
    current ? 'bg-selected text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg');
  const toolButton = 'no-drag pressable grid size-7 shrink-0 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg';
  const navCell = (current: boolean) => cn('pressable flex h-8 min-w-0 items-center gap-2 rounded-md px-2 text-[12.5px] font-medium focus-visible:ring-inset',
    current ? 'bg-selected font-semibold text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg');
  const navIcon = (current: boolean) => cn('shrink-0', current ? 'text-brand' : 'text-fg-2');
  const hasWorkspaceSummary = Boolean(props.workspacePath || props.permissionLabel || props.sandboxLabel);
  const workspaceName = props.workspacePath
    ? `${/^ssh:\/\/([^/]+)\//.exec(props.workspacePath)?.[1] ? `${/^ssh:\/\/([^/]+)\//.exec(props.workspacePath)![1]}:` : ''}${props.workspacePath.split(/[\\/]/).filter(Boolean).pop() ?? props.workspacePath}`
    : '';
  const recentWorkspaces = switchableWorkspaceOptions(props.conversations);
  const runningIds = props.conversations.filter((conversation) => isRunning(conversation.id)).map((conversation) => conversation.id);
  const unreadIds = props.conversations.filter((conversation) => isUnread(conversation.id)).map((conversation) => conversation.id);
  const waitingIds = props.conversations.filter((conversation) => isWaiting(conversation)).map((conversation) => conversation.id);
  const runningNow = runningIds.length > 0 || props.running.length > 0;
  const moreActive = MORE_NAV.some(({ view }) => view !== 'home' && view === props.view);
  const workspaceMenuContent = <MenuContent align="end" className="min-w-[240px]">
    <MenuLabel>{t(`当前工作目录`)}</MenuLabel>
    {props.workspacePath ? <MenuItem onSelect={() => void navigator.clipboard?.writeText?.(props.workspacePath!).catch(() => undefined)}><Copy />{t("复制路径")}</MenuItem> : <MenuItem disabled><FolderOpen />{t("尚未选择工作目录")}</MenuItem>}
    <MenuItem onSelect={props.onChooseWorkspace}><FolderOpen />{t("选择文件夹…")}</MenuItem>
    {recentWorkspaces.length > 0 && <><MenuSeparator /><MenuLabel>{t(`最近使用`)}</MenuLabel>
      {recentWorkspaces.slice(0, 8).map((workspace) => <MenuItem key={workspace.path} checked={workspace.path === props.workspacePath} disabled={workspace.path === props.workspacePath && props.activeConversationId !== ''}
        onSelect={() => {
          if (props.activeConversationId) props.onSetWorkspace?.(props.activeConversationId, workspace.path);
          else props.onDraftWorkspace?.(workspace.path);
        }}>
        <Folder size={14} /><span className="min-w-0 truncate" title={workspace.path}>{workspace.path}</span><small className="ml-auto shrink-0 text-[10px] tabular-nums text-fg-3">{workspace.count}</small>
      </MenuItem>)}
    </>}
    {!props.activeConversationId && <p className="m-0 px-2.5 py-1 text-[10.5px] leading-relaxed text-fg-3">{t(`没有打开会话时，切换会作为下一个会话的默认工作目录。`)}</p>}
  </MenuContent>;
  const workspaceBadges = <>
    {props.workspacePath && <span className="flex min-w-0 flex-1 items-center gap-1.5" aria-label={t(`当前工作目录：${props.workspacePath}`)} title={props.workspacePath}>
      <Folder size={12} className="shrink-0 text-fg-3" aria-hidden="true" />
      <span className="truncate text-fg-2">{workspaceName || props.workspacePath}</span>
    </span>}
    {props.permissionLabel && <span aria-label={t(`权限模式：${props.permissionLabel}`)} className="shrink-0 whitespace-nowrap text-fg-2" title={t("当前会话的权限模式")}>{props.permissionLabel}</span>}
    {props.sandboxLabel && <span aria-label={t(`沙箱：${props.sandboxLabel}`)} className="shrink-0 whitespace-nowrap text-fg-3" title={t("当前会话的沙箱类型")}>{props.sandboxLabel}</span>}
  </>;

  return <aside aria-label={t("侧边栏")} style={mini ? undefined : panelStyle}
    className={cn('@container glass-panel flex h-full min-h-0 shrink-0 flex-col overflow-hidden rounded-2xl', mini && 'drag w-[54px] items-center gap-1 py-2')}>
    {mini && <>
      <Tip label={t("Atlas 首页")} side="right"><button type="button" aria-label={t("首页")} aria-current={props.view === 'home' ? 'page' : undefined} onClick={() => props.onGo('home')} className={cn('no-drag shrink-0', iconButton(false))}><Mark className="size-6" working={runningNow} /></button></Tip>
      <Tip label={t("新任务 · Ctrl+N")} side="right"><button type="button" aria-label={t("新建对话")} disabled={props.creating} onClick={props.onNewTask} className={cn('no-drag shrink-0 bg-raised text-brand ring-1 ring-line disabled:opacity-60', iconButton(false))}><SquarePen size={17} strokeWidth={1.75} aria-hidden="true" /></button></Tip>
      <nav aria-label={t("主导航")} className="mt-1 flex flex-col items-center gap-0.5">
        {NAV.map(({ view, label, icon: Icon }) => {
          const current = props.view === view;
          return <Tip key={view} label={label} side="right">
            <button type="button" onClick={() => props.onGo(view)} aria-current={current ? 'page' : undefined} aria-label={label} title={label} className={cn('no-drag relative', iconButton(current))}>
              <Icon size={17} strokeWidth={1.75} className={current ? 'text-brand' : undefined} aria-hidden="true" />
              {view === 'auto' && Boolean(props.automationInboxUnread) && <span aria-label={t(`${props.automationInboxUnread} 条自动化未读结果`)} className="absolute -right-0.5 -top-0.5 grid min-h-4 min-w-4 place-items-center rounded-full bg-danger px-1 text-[9px] font-semibold tabular-nums leading-none text-white">{props.automationInboxUnread! > 99 ? '99+' : props.automationInboxUnread}</span>}
            </button>
          </Tip>;
        })}
        <Menu>
          <Tip label={t("更多页面")} side="right"><MenuTrigger asChild><button aria-label={t("更多页面")} className={cn('no-drag', iconButton(moreActive))}>
            <MoreHorizontal size={17} strokeWidth={1.75} aria-hidden="true" />
          </button></MenuTrigger></Tip>
          <MenuContent align="start" side="right" className="min-w-[150px]">
            <MenuLabel>{t(`所有页面`)}</MenuLabel>
            {MORE_NAV.map(({ view, label, icon: Icon }) => <MenuItem key={view} checked={props.view === view} onSelect={() => props.onGo(view)}><Icon size={15} />{label}</MenuItem>)}
            <MenuSeparator />
            <MenuItem onSelect={() => setTriageOpen(true)}><ListTodo size={15} />{t("分诊与工作板")}</MenuItem>
          </MenuContent>
        </Menu>
      </nav>
      <span className="flex-1" />
      <Tip label={'外观：' + themeInfo(props.theme).label + '，点击切换到' + themeInfo(nextTheme(props.theme)).label} side="right">
        <button aria-label={'切换到' + themeInfo(nextTheme(props.theme)).label} onClick={props.onToggleTheme} className={cn('no-drag', iconButton(false))}>
          {props.theme === 'dark' ? <Moon size={17} strokeWidth={1.75} aria-hidden="true" /> : props.theme === 'aurora' ? <Sparkles size={17} strokeWidth={1.75} aria-hidden="true" /> : <Sun size={17} strokeWidth={1.75} aria-hidden="true" />}
        </button>
      </Tip>
      <Tip label={t("设置 Ctrl ,")} side="right"><button aria-label={t("设置")} onClick={props.onSettings} className={cn('no-drag', iconButton(false))}><Settings size={17} strokeWidth={1.75} aria-hidden="true" /></button></Tip>
      <Tip label={props.username + ' · ' + props.subtitle} side="right">
        <span className="no-drag grid size-9 shrink-0 place-items-center" aria-label={props.username + '，' + props.subtitle}>
          <span className="grid size-7 place-items-center rounded-full bg-[image:var(--avatar-bg)] text-[11.5px] font-semibold text-[var(--avatar-fg)]">{props.username.slice(0, 1).toUpperCase()}</span>
        </span>
      </Tip>
      <Tip label={t("展开任务栏")} side="right">
        <button type="button" aria-label={t("展开侧边栏")} onClick={props.onToggleMini} className={cn('no-drag', iconButton(false))}><PanelLeft size={17} strokeWidth={1.75} aria-hidden="true" /></button>
      </Tip>
    </>}

    {!mini && <div className="flex min-h-0 flex-1 flex-col">
    {/* 1. Brand row: mark, wordmark, compact tools. */}
    <div className="drag flex h-11 shrink-0 items-center gap-1 px-2.5">
      <button type="button" aria-label={t("首页")} aria-current={props.view === 'home' ? 'page' : undefined} onClick={() => props.onGo('home')} className="no-drag pressable flex shrink-0 items-center gap-1.5 rounded-md py-1 pr-1.5 hover:bg-hover">
        <Mark className="size-6" working={runningNow} />
        <b translate="no" className="font-[family-name:var(--font-serif)] text-[17px] font-semibold tracking-[.03em] text-heading">Atlas</b>
      </button>
      <span className="flex-1" />
      {props.onChooseWorkspace && !hasWorkspaceSummary && <Menu>
        <MenuTrigger asChild><button type="button" aria-label={t("切换工作区")} title={t("切换工作区")} className={toolButton}><FolderOpen size={15} strokeWidth={1.75} aria-hidden="true" /></button></MenuTrigger>
        {workspaceMenuContent}
      </Menu>}
      <Tip label={t("搜索和命令 Ctrl K")}><button type="button" onClick={props.onSearch} aria-label={t("搜索和命令")} className={toolButton}><Search size={15} strokeWidth={1.75} aria-hidden="true" /></button></Tip>
      <Tip label={t("收起任务栏")}><button type="button" aria-label={t("收起侧边栏")} onClick={props.onToggleMini} className={toolButton}><PanelLeft size={15} strokeWidth={1.75} aria-hidden="true" /></button></Tip>
    </div>

    {/* 2. Primary action + compact workspace badges. */}
    <div className="mt-1 flex shrink-0 items-center gap-1 px-2.5">
      <button type="button" onClick={props.onNewTask} disabled={props.creating} aria-label={t("新建对话")}
        className="pressable flex h-9 min-w-0 flex-1 items-center gap-2 rounded-lg bg-raised px-2.5 text-[13px] font-semibold text-heading ring-1 ring-line-strong hover:bg-hover disabled:opacity-60">
        <SquarePen size={15} strokeWidth={1.75} className="shrink-0 text-brand" aria-hidden="true" /><span className="truncate">{t(`新任务`)}</span><Kbd className="ml-auto shrink-0">Ctrl N</Kbd>
      </button>
      <Menu>
        <MenuTrigger asChild><button type="button" aria-label={t("新窗口和新会话选项")} title={t("新窗口和新会话选项")} className="pressable grid size-8 shrink-0 place-items-center rounded-lg text-fg-2 hover:bg-hover hover:text-fg"><MoreHorizontal size={15} strokeWidth={1.75} aria-hidden="true" /></button></MenuTrigger>
        <MenuContent align="end" className="min-w-[225px]">
          <MenuLabel>{t(`新建`)}</MenuLabel>
          <MenuItem onSelect={() => window.atlasDesktop?.openNewWindow?.()}><AppWindow />{t("新建窗口")}</MenuItem>
          <MenuItem onSelect={() => window.atlasDesktop?.openNewSessionWindow?.()}><SquarePen />{t("新会话并在新窗口打开")}</MenuItem>
          <MenuSeparator />
          <p className="m-0 max-w-[250px] px-2.5 py-1.5 text-[10.5px] leading-relaxed text-fg-3">{t(`关闭独立窗口只关闭该窗口；关闭主窗口会收起到系统托盘。会话仍保存在历史记录中。`)}</p>
        </MenuContent>
      </Menu>
    </div>
    {hasWorkspaceSummary && <section aria-label={t("当前工作区与权限")} className="mt-1.5 shrink-0 px-2.5">
      {props.onChooseWorkspace
        ? <Menu>
          <MenuTrigger asChild><button type="button" aria-label={t("切换工作区")} title={t("切换工作区")} className="no-drag flex h-7 w-full min-w-0 items-center gap-1.5 rounded-lg bg-sunken/60 px-2 text-[11.5px] hover:bg-hover">{workspaceBadges}</button></MenuTrigger>
          {workspaceMenuContent}
        </Menu>
        : <div className="flex h-7 min-w-0 items-center gap-1.5 rounded-lg bg-sunken/60 px-2 text-[11.5px]">
          {workspaceBadges}
          <span className="ml-auto shrink-0 whitespace-nowrap text-fg-3" title={t("工作区切换不可用，只读展示")}>{t(`只读`)}</span>
        </div>}
    </section>}

    <nav aria-label={t("主导航")} className="mx-2.5 mt-2 grid shrink-0 grid-cols-1 gap-0.5 border-b border-line pb-2 @min-[226px]:grid-cols-2">
      {NAV.map(({ view, label, icon: Icon }) => {
        const current = props.view === view;
        return <button key={view} type="button" onClick={() => props.onGo(view)} aria-current={current ? 'page' : undefined} aria-label={label} title={label}
          className={cn('no-drag relative', navCell(current))}>
          <Icon size={15} strokeWidth={1.75} className={navIcon(current)} aria-hidden="true" />
          <span className="min-w-0 truncate">{label}</span>
          {view === 'auto' && Boolean(props.automationInboxUnread) && <span aria-label={t(`${props.automationInboxUnread} 条自动化未读结果`)} className="ml-auto grid min-h-4 min-w-4 shrink-0 place-items-center rounded-full bg-danger px-1 text-[9px] font-semibold tabular-nums leading-none text-white">{props.automationInboxUnread! > 99 ? '99+' : props.automationInboxUnread}</span>}
        </button>;
      })}
      <Menu>
        <MenuTrigger asChild><button type="button" aria-label={t("更多空间")} title={t("更多空间")} aria-haspopup="menu"
          className={cn('no-drag', navCell(moreActive))}>
          <MoreHorizontal size={15} strokeWidth={1.75} className={navIcon(moreActive)} aria-hidden="true" />
          <span className="min-w-0 truncate">{t(`更多空间`)}</span>
          <ChevronDown size={12} className="ml-auto shrink-0 text-fg-3" aria-hidden="true" />
        </button></MenuTrigger>
        <MenuContent align="start" className="min-w-[170px]">
          <MenuLabel>{t(`更多空间`)}</MenuLabel>
          {MORE_NAV.map(({ view, label, icon: Icon }) => <MenuItem key={view} checked={props.view === view} onSelect={() => props.onGo(view)}><Icon size={15} />{label}</MenuItem>)}
          <MenuSeparator />
          <MenuItem onSelect={() => setTriageOpen(true)}><ListTodo size={15} />{t("分诊与工作板")}</MenuItem>
        </MenuContent>
      </Menu>
    </nav>
    {/* 4. Task workspace: active runs, one filter row, pages, grouped history. */}
    <section aria-label={t("核心任务")} className="mt-2 flex min-h-0 flex-1 flex-col px-1.5">
    <ActiveTasksBar apiBaseUrl={backend.apiBaseUrl} connected={props.connected ?? true} onNavigate={props.onOpenActiveTasks} />
    <div className="flex h-8 shrink-0 items-center gap-1 px-1">
      <label className="relative min-w-0 flex-1">
        <Search size={13} className="pointer-events-none absolute top-1/2 left-2 -translate-y-1/2 text-fg-3" aria-hidden="true" />
        <input ref={searchInputRef} type="search" aria-label={t("搜索会话")} value={filterText} onChange={(event) => setFilterText(event.target.value)} placeholder={t("搜索任务")}
          className="h-8 w-full rounded-md bg-sunken/60 py-1 pr-2 pl-7 text-[12.5px] text-fg outline-none placeholder:text-fg-2 hover:bg-hover focus-visible:bg-sunken focus-visible:ring-1 focus-visible:ring-brand" />
      </label>
      {/* Filter, grouping, bulk select and custom groups share one menu so the list keeps its room. */}
      <Menu>
        <MenuTrigger asChild><button aria-label={'筛选和分组：' + STATUS_FILTERS[statusFilter] + '，' + ARRANGE[mode] + (workspaceFilter ? `，工作区 ${workspaceFilter}` : '')}
          className={cn('grid size-8 shrink-0 place-items-center rounded-lg hover:bg-hover hover:text-fg', statusFilter !== 'all' || workspaceFilter || selectionMode ? 'text-brand' : 'text-fg-3')}><ArrowUpDown size={13} /></button></MenuTrigger>
        <MenuContent align="end"><MenuLabel>{t(`显示`)}</MenuLabel>
          {(Object.keys(STATUS_FILTERS) as StatusFilter[]).map((filter) => <MenuItem key={filter} checked={statusFilter === filter} onSelect={() => setStatusFilter(filter)}>{STATUS_FILTERS[filter]}</MenuItem>)}
          <MenuSeparator /><MenuLabel>{t(`按工作区过滤`)}</MenuLabel>
          <MenuItem checked={!workspaceFilter} onSelect={() => setWorkspaceFilter('')}>{t(`全部工作区`)}</MenuItem>
          {workspaceFilterOptions(props.conversations).slice(0, 12).map((workspace) => <MenuItem key={workspace.path} checked={workspaceFilter === workspace.path} onSelect={() => setWorkspaceFilter(workspace.path)}>
            <Folder size={14} /><span className="min-w-0 max-w-[180px] truncate" title={workspace.path}>{workspace.path}</span><small className="ml-auto shrink-0 text-[10px] text-fg-3">{workspace.count}</small>
          </MenuItem>)}
          <MenuSeparator /><MenuLabel>{t(`按标签过滤`)}</MenuLabel>
          <MenuItem checked={!labelFilter} onSelect={() => setLabelFilter('')}>{t(`全部标签`)}</MenuItem>
          {labelDefs.map((label) => <MenuItem key={label.id} checked={labelFilter === label.id} onSelect={() => setLabelFilter(label.id)}>{label.name}</MenuItem>)}
          <MenuSeparator /><MenuLabel>{t(`分组方式`)}</MenuLabel>
          {(Object.keys(ARRANGE) as Arrange[]).map((key) => <MenuItem key={key} checked={mode === key} onSelect={() => {
            setMode(key);
            if (key === 'project') void api<{ projects: Project[] }>(backend.apiBaseUrl, '/api/projects?include_conversations=true')
              .then((result) => setProjects(Array.isArray(result.projects) ? result.projects : []))
              .catch(() => setProjects([]));
          }}>{ARRANGE[key]}</MenuItem>)}
          <MenuSeparator />
          <MenuItem checked={selectionMode} onSelect={() => { setSelectionMode((value) => !value); setSelectedIds([]); setConfirmBulkDelete(false); setConfirmBulkArchive(false); }}><Check />{t("批量选择")}</MenuItem>
          <MenuItem onSelect={() => setGroupEditor({ id: null, name: '', color: CUSTOM_GROUP_COLORS[customGroups.length % CUSTOM_GROUP_COLORS.length] })}><Plus />{t("新建自定义分组")}</MenuItem>
        </MenuContent>
      </Menu>
    </div>
    <section aria-label={t("自定义页面")} className="shrink-0 px-1">
      <div className="flex h-7 items-center gap-1">
        <button type="button" aria-expanded={pagesOpen} onClick={() => setPagesOpen((value) => !value)}
          className="flex min-w-0 flex-1 items-center gap-1 rounded-md px-1 text-left text-[11.5px] font-medium text-fg-3 hover:text-fg">
          <ChevronRight size={12} className={cn('shrink-0 transition-transform duration-150 ease-[var(--ease-out)]', pagesOpen && 'rotate-90')} aria-hidden="true" />
          <span className="min-w-0 truncate">{t(`我的页面`)}</span>
          {props.userPages.length > 0 && <span className="shrink-0 tabular-nums">{props.userPages.length}</span>}
        </button>
        <button type="button" aria-label={t("新建自定义页面")} title={t("新建页面")} onClick={() => setUserPageEditor({ id: null, title: '' })} className="pressable grid size-6 shrink-0 place-items-center rounded-md text-fg-3 hover:bg-hover hover:text-fg"><Plus size={14} strokeWidth={1.75} aria-hidden="true" /></button>
      </div>
      {pagesOpen && props.userPages.length > 0 && <ul className="scroll-contain m-0 max-h-[min(26dvh,240px)] list-none overflow-auto p-0.5">
        {props.userPages.map((page, index) => {
          const active = props.view === 'user-page' && props.selectedUserPageId === page.id;
          const title = page.title.trim() || t("未命名页面");
          return <li key={page.id} className={cn('group flex min-h-7 items-center rounded-md px-1', active ? 'bg-selected text-fg' : 'text-fg-2 hover:bg-hover')}>
            <button type="button" onClick={() => props.onSelectUserPage(page.id)} aria-current={active ? 'page' : undefined} className="min-w-0 flex-1 truncate rounded py-1 pl-1.5 text-left text-[12px]" title={title}>{title}</button>
            <Menu>
              <MenuTrigger asChild><button type="button" aria-label={t(`${title} 页面选项`)} className={cn('grid size-6 shrink-0 place-items-center rounded text-fg-2 hover:bg-surface hover:text-fg focus-visible:opacity-100 data-[state=open]:opacity-100', !active && 'opacity-0 group-hover:opacity-100 [@media(pointer:coarse)]:opacity-100')}><MoreHorizontal size={14} aria-hidden="true" /></button></MenuTrigger>
              <MenuContent align="end" className="w-[224px]">
                <MenuLabel><span className="block truncate" title={title}>{title}</span></MenuLabel>
                <MenuItem disabled={index === 0} onSelect={() => props.onMoveUserPage(page.id, -1)}><ArrowUp />{t("上移")}</MenuItem>
                <MenuItem disabled={index === props.userPages.length - 1} onSelect={() => props.onMoveUserPage(page.id, 1)}><ArrowDown />{t("下移")}</MenuItem>
                <MenuSeparator />
                <MenuItem onSelect={() => setUserPageEditor({ id: page.id, title: page.title })}><Pencil />{t("重命名")}</MenuItem>
                <MenuItem onSelect={() => setUserPageDelete(page)}><Trash2 />{t("删除页面")}</MenuItem>
              </MenuContent>
            </Menu>
          </li>;
        })}
      </ul>}
    </section>
    <div className="mt-2 flex min-h-0 flex-1 flex-col" aria-label={t("历史任务")}>
      <div ref={historyScrollRef} className="scroll-contain flex min-h-0 flex-1 flex-col overflow-auto pr-0.5" aria-label={t("历史会话")}>
      {(workspaceFilter || statusFilter !== 'all') && <div className="mb-1 flex shrink-0 items-center gap-1 px-1 text-[10.5px] text-fg-3" aria-label={t("当前会话筛选")}>
        <span className="shrink-0">{t(`筛选`)}</span>
        {statusFilter !== 'all' && <button type="button" onClick={() => setStatusFilter('all')} className="inline-flex items-center gap-1 rounded bg-selected px-1.5 py-0.5 text-fg-2 hover:text-fg" aria-label={t(`清除状态筛选：${STATUS_FILTERS[statusFilter]}`)}>{STATUS_FILTERS[statusFilter]}<X size={10} /></button>}
        {workspaceFilter && <button type="button" onClick={() => setWorkspaceFilter('')} className="inline-flex min-w-0 items-center gap-1 rounded bg-selected px-1.5 py-0.5 text-fg-2 hover:text-fg" aria-label={t(`清除工作区筛选：${workspaceFilter}`)} title={workspaceFilter}><span className="max-w-[150px] truncate">{workspaceFilter}</span><X size={10} /></button>}
      </div>}
      {query && contentHits.length > 0 && <div className="scroll-contain mb-2 max-h-36 shrink-0 overflow-auto rounded-lg bg-sunken p-1" aria-label={t("正文搜索结果")}>
        {contentHits.slice(0, 5).map((hit) => {
          const conversation = props.conversations.find((item) => item.id === hit.conversation_id);
          const snippet = cleanSearchSnippet(hit, query, 90);
          const who = searchHitRoleLabel(hit.role);
          return <button key={String(hit.id)} type="button" onClick={() => conversation && props.onJumpMessage?.(hit.conversation_id, String(hit.id))} className="block w-full rounded-md px-2 py-1.5 text-left hover:bg-hover">
            <span className="block truncate text-[11px] text-fg-3" title={conversation?.title ?? hit.title ?? '对话'}>{who ? `${who} · ` : ''}{conversation?.title ?? hit.title ?? t("对话")}</span><span className="block truncate text-[11.5px] text-fg-2" title={snippet}>{snippet}</span>
          </button>;
        })}
      </div>}
      {selectionMode && <div className="mb-2 grid shrink-0 gap-1 rounded-lg border border-line bg-sunken p-1.5">
        <div className="flex items-center justify-between px-1 text-[11px] text-fg-2"><span className="tabular-nums">{t(`已选 ${filteredSelectedCount} 项`)}</span>
          <span className="flex items-center gap-2">
            <button onClick={() => setSelectedIds([...new Set(selectableItems.map((item) => item.id))])} className="text-brand hover:underline">{t(`全选`)}</button>
            <button aria-label={t("退出批量选择")} onClick={() => { setSelectionMode(false); setSelectedIds([]); setConfirmBulkDelete(false); setConfirmBulkArchive(false); }}
              className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
          </span>
        </div>
        <div className="grid grid-cols-3 gap-1">
          <button onClick={() => bulk('pin')} disabled={!selectedIds.length} className="rounded-md px-1 py-1 text-[10.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t(`置顶`)}</button>
          <button onClick={() => bulk('unread')} disabled={!selectedIds.length || !props.onSetUnread} className="rounded-md px-1 py-1 text-[10.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t(`标未读`)}</button>
          <button onClick={() => bulk('archive')} disabled={!selectedIds.length} className="rounded-md px-1 py-1 text-[10.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{confirmBulkArchive ? t("确认归档") : t("归档")}</button>
          <button onClick={() => bulk('export-md')} disabled={!selectedIds.length} className="rounded-md px-1 py-1 text-[10.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t(`导出 MD`)}</button>
          <button onClick={() => bulk('export-json')} disabled={!selectedIds.length} className="rounded-md px-1 py-1 text-[10.5px] text-fg-2 hover:bg-hover disabled:opacity-40">{t(`导出 JSON`)}</button>
          <button onClick={() => bulk('delete')} disabled={!selectedIds.length} className="rounded-md px-1 py-1 text-[10.5px] text-danger hover:bg-danger/10 disabled:opacity-40">{confirmBulkDelete ? t("确认删除") : t("删除")}</button>
        </div>
      </div>}
      <div ref={historyListRef} className="min-h-0 flex-1" data-session-virtualized={historyVirtualized ? 'true' : undefined}>
        {historyVirtualized && historyWindow.topSpacer > 0 && <div aria-hidden="true" style={{ height: historyWindow.topSpacer }} />}
        {historyEntries.slice(historyWindow.start, historyWindow.end).map((entry) => <div key={entry.key}>{renderHistoryEntry(entry)}</div>)}
        {historyVirtualized && historyWindow.bottomSpacer > 0 && <div aria-hidden="true" style={{ height: historyWindow.bottomSpacer }} />}
        {!allMatched.length && !archivedItems.length && <p className="px-2.5 text-[12.5px] text-fg-3">{props.conversationsLoading ? t("正在加载…") : filterText || statusFilter !== 'all' || workspaceFilter ? t("没有符合条件的会话。") : t("还没有任务。点「新任务」开始。")}</p>}
        {feedback && <p role="status" aria-live="polite" className="px-2.5 py-1 text-[11px] text-fg-3">{feedback}</p>}
      </div>
      </div>
    </div>
    </section>

    {/* 5. Personal bar: identity, theme, sidebar zoom, settings. */}
    <div className="mt-1 flex h-10 shrink-0 items-center gap-1.5 border-t border-line px-2 pt-1.5">
      <span className="grid size-7 shrink-0 place-items-center rounded-full bg-[image:var(--avatar-bg)] text-[11.5px] font-semibold text-[var(--avatar-fg)]" aria-label={props.username + '，' + props.subtitle} title={props.username + ' · ' + props.subtitle}>{props.username.slice(0, 1).toUpperCase()}</span>
      <span className="flex min-w-0 flex-1 items-center gap-1.5">
        <i aria-hidden="true" className={cn('size-1.5 shrink-0 rounded-full', props.connected ? 'bg-ok' : 'bg-fg-3')} />
        <span className="min-w-0 truncate text-[12px] text-fg-2" title={props.username}>{props.username}</span>
      </span>
      <Tip label={'外观：' + themeInfo(props.theme).label + '，点击切换到' + themeInfo(nextTheme(props.theme)).label}>
        <button type="button" aria-label={'切换到' + themeInfo(nextTheme(props.theme)).label} onClick={props.onToggleTheme} className={toolButton}>
          {props.theme === 'dark' ? <Moon size={15} strokeWidth={1.75} aria-hidden="true" /> : props.theme === 'aurora' ? <Sparkles size={15} strokeWidth={1.75} aria-hidden="true" /> : <Sun size={15} strokeWidth={1.75} aria-hidden="true" />}
        </button>
      </Tip>
      <Menu><MenuTrigger asChild><button type="button" aria-label={t(`侧栏缩放：${zoom === 'compact' ? '紧凑' : zoom === 'wide' ? '宽' : '默认'}`)} title={t("侧栏缩放")} className={toolButton}><ZoomIn size={15} strokeWidth={1.75} aria-hidden="true" /></button></MenuTrigger>
        <MenuContent align="end" className="min-w-[150px]"><MenuLabel>{t(`侧栏缩放`)}</MenuLabel>
          <MenuItem checked={zoom === 'compact'} onSelect={() => props.onZoomChange('compact')}>{t(`紧凑 · ${zoomWidths.compact} px`)}</MenuItem>
          <MenuItem checked={zoom === 'default'} onSelect={() => props.onZoomChange('default')}>{t(`默认 · ${zoomWidths.default} px`)}</MenuItem>
          <MenuItem checked={zoom === 'wide'} onSelect={() => props.onZoomChange('wide')}>{t(`宽 · ${zoomWidths.wide} px`)}</MenuItem>
        </MenuContent>
      </Menu>
      <Tip label={t("设置 Ctrl ,")}><button type="button" aria-label={t("设置")} onClick={props.onSettings} className={toolButton}><Settings size={15} strokeWidth={1.75} aria-hidden="true" /></button></Tip>
    </div>
    </div>}

    <SidebarConversationDetails conversation={details} open={Boolean(details)} onOpenChange={(open) => { if (!open) setDetails(null); }}
      running={details ? isRunning(details.id) : false} unread={details ? isUnread(details.id) : false} waiting={details ? isWaiting(details) : false} />
    <TriageBoardDialog apiBaseUrl={backend.apiBaseUrl} open={triageOpen} onOpenChange={setTriageOpen} conversations={props.conversations} onOpenConversation={props.onOpenConversation} />
    <Dialog open={searchDialogOpen} onOpenChange={setSearchDialogOpen} label={t("搜索侧栏会话")}
      className="w-[min(440px,calc(100vw-28px))] border border-line bg-overlay p-4 shadow-2xl" align="top">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`搜索会话`)}</h2>
      <input autoFocus type="search" aria-label={t("搜索侧栏会话")} value={filterText} onChange={(event) => setFilterText(event.target.value)}
        placeholder={t("按名称、工作区或项目搜索…")} className="mt-3 h-9 w-full rounded-lg bg-sunken px-3 text-[13px] text-fg outline-none focus-visible:ring-1 focus-visible:ring-brand" />
      <div className="mt-2">
        <SessionList conversations={allMatched.slice(0, 30)} activeId={props.activeConversationId}
          running={runningIds} unread={unreadIds} waiting={waitingIds}
          onOpen={(conversation) => { setSearchDialogOpen(false); props.onOpenConversation(conversation); }}
          emptyText={props.conversationsLoading ? '正在加载…' : '没有匹配的会话。'} loading={props.conversationsLoading} />
      </div>
    </Dialog>
    <Dialog open={groupNavigatorOpen} onOpenChange={setGroupNavigatorOpen} label={t("切换会话组")}
      className="w-[min(440px,calc(100vw-28px))] border border-line bg-overlay p-4 shadow-2xl" align="top">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`会话组`)}</h2>
      <div className="scroll-contain mt-3 flex max-h-28 flex-wrap gap-1 overflow-auto">
        {groups.map((group) => <button key={group.id} type="button" aria-current={selectedGroup?.id === group.id ? 'true' : undefined}
          onClick={() => setFocusSectionId(group.id)}
          className={cn('rounded-lg px-2 py-1 text-[12px]', selectedGroup?.id === group.id ? 'bg-selected text-brand' : 'text-fg-2 hover:bg-hover')}>
          {group.label} {group.items.length}
        </button>)}
      </div>
      <div className="scroll-contain mt-3 max-h-[min(45vh,340px)] overflow-auto border-t border-line pt-2">
        {selectedGroup?.items.map((conversation) => <button key={conversation.id} type="button"
          onClick={() => { setGroupNavigatorOpen(false); props.onOpenConversation(conversation); }}
          className="flex w-full items-center gap-2 rounded-lg px-2 py-2 text-left text-[13px] text-fg-2 hover:bg-hover hover:text-fg">
          <MessageSquare size={14} className="shrink-0 text-fg-3" aria-hidden="true" /><span className="min-w-0 flex-1 truncate" title={displayTitle(conversation.title)}>{displayTitle(conversation.title)}</span>
        </button>)}
        {!selectedGroup?.items.length && <p className="px-2 text-[12px] text-fg-3">{t(`这个组还没有会话。`)}</p>}
      </div>
    </Dialog>
    <Dialog open={projectPickerOpen} onOpenChange={setProjectPickerOpen} label={t("选择项目")}
      className="w-[min(420px,calc(100vw-28px))] border border-line bg-overlay p-4 shadow-2xl" align="top">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`选择项目`)}</h2>
      <input autoFocus type="search" aria-label={t("查找项目")} value={projectPickerQuery} onChange={(event) => setProjectPickerQuery(event.target.value)}
        placeholder={t("查找项目…")} className="mt-3 h-9 w-full rounded-lg bg-sunken px-3 text-[13px] text-fg outline-none focus-visible:ring-1 focus-visible:ring-brand" />
      <div className="scroll-contain mt-2 max-h-[min(50vh,360px)] overflow-auto">
        {visibleProjects.map((project) => <button key={project.project_id} type="button"
          onClick={() => { const id = 'project:' + project.project_id; setMode('project'); setProjectPickerOpen(false); setCollapsed((value) => ({ ...value, [id]: false })); setFocusSectionId(id); if (mini) props.onToggleMini(); }}
          className="flex w-full items-center gap-2 rounded-lg px-2 py-2 text-left text-[13px] text-fg-2 hover:bg-hover hover:text-fg">
          <ProjectIcon icon={project.icon} color={project.color || undefined} size={16} /><span className="min-w-0 flex-1 truncate" title={project.name}>{project.name}</span>
        </button>)}
        {!visibleProjects.length && <p className="px-2 text-[12px] text-fg-3">{activeProjects.length ? t("没有匹配的项目。") : t("还没有可用项目。")}</p>}
      </div>
    </Dialog>
    <Dialog open={Boolean(activityConversation)} onOpenChange={(open) => { if (!open) setActivityConversation(null); }} label={t("会话运行动态")}
      className="w-[min(500px,calc(100vw-28px))] border border-line bg-overlay p-4 shadow-2xl">
      <h2 className="m-0 truncate text-[16px] font-semibold text-heading" title={activityConversation?.title || '会话'}>{t(`${activityConversation?.title || '会话'} · 运行动态`)}</h2>
      <div className="scroll-contain mt-3 max-h-[min(60vh,420px)] overflow-auto">
        {selectedActivityEvents.map((entry) => <div key={entry.event_id} className="border-b border-line px-1 py-2 last:border-0">
          <div className="flex items-center justify-between gap-2 text-[12px] text-fg">
            <span className="truncate">{entry.event.replace(/_/g, ' ')} · {entry.status}</span>
            <time className="shrink-0 text-[11px] text-fg-3" dateTime={entry.timestamp}>{new Date(entry.timestamp).toLocaleString()}</time>
          </div>
          {entry.waiting_for && <p className="m-0 mt-1 text-[11px] text-brand">{t(`等待：${entry.waiting_for}`)}</p>}
          {typeof entry.detail === 'string' && entry.detail && <p className="m-0 mt-1 text-[11px] text-fg-3">{entry.detail}</p>}
        </div>)}
        {!selectedActivityEvents.length && <p className="text-[12px] text-fg-3">{t(`还没有运行动态。`)}</p>}
      </div>
    </Dialog>
    <Dialog open={Boolean(groupEditor)} onOpenChange={(open) => { if (!open) setGroupEditor(null); }} label={groupEditor?.id ? '重命名分组' : '新建分组'}
      className="w-[min(380px,calc(100vw-28px))] border border-line bg-overlay p-5 shadow-2xl">
      <form onSubmit={(event) => { event.preventDefault(); createCustomGroup(); }}>
        <h2 className="m-0 text-[16px] font-semibold text-heading">{groupEditor?.id ? t("重命名自定义分组") : t("新建自定义分组")}</h2>
        <label className="mt-4 grid gap-1.5 text-[12px] text-fg-2">{t("分组名称")}
          <input ref={groupEditorInputRef} required maxLength={48} value={groupEditor?.name ?? ''} onChange={(event) => setGroupEditor((current) => current ? { ...current, name: event.target.value } : current)}
            className="h-9 rounded-lg bg-sunken px-3 text-[13px] text-fg outline-none focus-visible:ring-1 focus-visible:ring-brand" />
        </label>
        <div className="mt-3 grid gap-1.5 text-[12px] text-fg-2">
          <span>{t("分组颜色")}</span>
          <div role="group" aria-label={t("分组颜色")} className="flex flex-wrap items-center gap-1.5">
            {CUSTOM_GROUP_COLORS.map((color) => <button key={color} type="button" aria-label={t(`分组颜色 ${color}`)} aria-pressed={groupEditor?.color === color}
              onClick={() => setGroupEditor((current) => current ? { ...current, color } : current)}
              className={cn('grid size-6 place-items-center rounded-full ring-offset-1 ring-offset-[var(--overlay)] hover:ring-2 hover:ring-line-strong focus-visible:ring-2 focus-visible:ring-brand', groupEditor?.color === color && 'ring-2 ring-brand')}
              style={{ background: color }}>{groupEditor?.color === color && <Check size={12} className="text-white" strokeWidth={3} />}</button>)}
            <button type="button" aria-label={t("不使用分组颜色")} aria-pressed={!groupEditor?.color}
              onClick={() => setGroupEditor((current) => current ? { ...current, color: '' } : current)}
              className={cn('grid h-6 place-items-center rounded-full border border-line px-2 text-[10.5px] text-fg-3 hover:bg-hover', !groupEditor?.color && 'ring-2 ring-brand')}>{t("无")}</button>
          </div>
        </div>
        <div className="mt-4 flex justify-end gap-2">
          <button type="button" onClick={() => setGroupEditor(null)} className="rounded-lg px-3 py-2 text-[12px] text-fg-2 hover:bg-hover">{t(`取消`)}</button>
          <button type="submit" className="rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-on-primary">{groupEditor?.id ? t("保存") : t("创建分组")}</button>
        </div>
      </form>
    </Dialog>
    {userPageEditor && <EditorDialog
      title={userPageEditor.id ? '重命名页面' : '新建页面'}
      onClose={() => setUserPageEditor(null)}
      submitLabel={userPageEditor.id ? '保存名称' : '创建页面'}
      submitDisabled={!userPageEditor.title.trim()}
      onSubmit={(event) => {
        event.preventDefault();
        const title = userPageEditor.title.trim();
        if (!title) return;
        if (userPageEditor.id) props.onRenameUserPage(userPageEditor.id, title);
        else {
          setPagesOpen(true);
          props.onCreateUserPage(title);
        }
        setUserPageEditor(null);
      }}
    >
      <label className="grid gap-1.5 text-[12px] font-medium text-fg-2">{t("页面名称")}
        <input name="title" autoComplete="off" required maxLength={80} placeholder={t("例如，阅读笔记…")} value={userPageEditor.title}
          onChange={(event) => { const title = event.target.value; setUserPageEditor((current) => current && { ...current, title }); }}
          className="h-9 w-full rounded-lg border border-line bg-sunken px-3 text-[13px] text-fg placeholder:text-fg-2" />
      </label>
    </EditorDialog>}
    {userPageDelete && <Dialog open onOpenChange={(open) => { if (!open) setUserPageDelete(null); }} label={t("删除自定义页面")} initialFocus="button" className="w-[min(420px,calc(100vw-32px))] bg-overlay p-5">
      <h2 className="m-0 text-[18px] font-semibold text-heading [overflow-wrap:anywhere]">{t(`删除“${userPageDelete.title.trim() || '未命名页面'}”？`)}</h2>
      <p className="mt-2 text-[13px] leading-relaxed text-fg-2">{t(`删除后，页面及其内容将永久从本机移除。`)}</p>
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        <Button variant="ghost" onClick={() => setUserPageDelete(null)}>{t(`取消`)}</Button>
        <Button variant="danger" onClick={() => { props.onDeleteUserPage(userPageDelete.id); setUserPageDelete(null); }}>{t(`删除页面`)}</Button>
      </div>
    </Dialog>}
  </aside>;
}
