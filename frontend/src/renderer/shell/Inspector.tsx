import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useId, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react';
import { ChevronLeft, ChevronRight, Columns2, Download, FileText, FolderOpen, GitBranch, GitMerge, Globe, LayoutGrid, Minimize2, PanelRight, Plus, Terminal, Trash2, X } from 'lucide-react';
import type { ConversationMessage, WorktreeInfo } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRun } from '../../types/runtime';
import type { Artifact } from '../../types/artifact';
import type { AgentCapabilityInfo, SkillInfo, ToolListResponse } from '@atlas/backend-adapter';
import { buildTimeline, duration, shortPath } from '../components/timeline';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import { cn } from '../ui/cn';
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from '../ui/Menu';
import { Empty } from './panels/Empty';
import ChangesPanel from './panels/ChangesPanel';
import DeliverablesPanel from './panels/DeliverablesPanel';
import FilesPanel from './panels/FilesPanel';
import AgentCanvasPanel from './panels/AgentCanvasPanel';
import ArtifactSitesPanel from './panels/ArtifactSitesPanel';
import SpecsPanel from './panels/SpecsPanel';
import TerminalPanel from './panels/TerminalPanel';
import BrowserPanel, { type PickedElement } from './panels/BrowserPanel';
import PluginUiPanel from '../components/plugins/PluginUiPanel';
import ProcessesPanel from './panels/ProcessesPanel';
import PullRequestSection from './panels/PullRequestSection';
import GitWorkspacePanel from './panels/GitWorkspacePanel';
import SessionDashboardPanel from './panels/SessionDashboardPanel';
import TaskOverviewPanel from './panels/TaskOverviewPanel';
import ExternalAgentTasksCard from '../components/settings/ExternalAgentTasksCard';
import LspDiagnosticsPanel from './panels/LspDiagnosticsPanel';
import RolloutPanel from './panels/RolloutPanel';
import AndroidEmulatorPanel from './panels/AndroidEmulatorPanel';
import RepoTreemapPanel from './panels/RepoTreemapPanel';
import TrajectoryPanel from './panels/TrajectoryPanel';
import GoalPlanPanel from './panels/GoalPlanPanel';
import InboxPanel from './panels/InboxPanel';
import '../theme/theme.css';
import { inspectorCssVars, inspectorSlotAttributes } from '../theme/tokens';
import { InspectorLayoutPersistence, moveInspectorFloat, type InspectorLayoutSnapshot } from './inspectorLayout';
import { composeInspectorTabs, getInspectorTab, getInspectorTabOwner, getInspectorTabSlot, listInspectorTabs } from './inspectorTabs';
import { SlotContent, SlotErrorBoundary } from './slots';
import { observeDockFocus } from './dock';
import { SessionInspectorPanel } from '../components/inspector';
import FeedbackAuditPanel from '../components/message-actions/FeedbackAuditPanel';
import { StatsView, projectStats } from '../components/stats';
import { ApprovalInspectorPanel } from '../components/approval';
import InspectorApprovalLinks from '../components/InspectorApprovalLinks';

export type InspectorTab = string;

const EMPTY_MESSAGES: ConversationMessage[] = [];
const EMPTY_RUNS: AgentRun[] = [];
const RUN_LABEL: Record<string, string> = localizeTable({ running: '正在处理', planning: '正在规划', waiting: '等你确认', paused: '已暂停', completed: '已完成', failed: '出错了', cancelled: '已停止', idle: '空闲' });
const CONTEXT_COLORS: Record<string, string> = { system_prompt: '#C8964A', tool_definitions: '#5B8DEF', rules: '#3FA37A', skills: '#A77BD6', mcp: '#E07A5F', subagent_definitions: '#4FB3BF', memory: '#D4A373', conversation: '#7C8CA3', tool_results: '#DB6B9A', files: '#89A84E' };
const terminalCommandOwners = new Map<string, string>();
function commandForConversation(command: { id: string; text: string } | null, conversationId: string) {
  if (!command || !conversationId) return command;
  const owner = terminalCommandOwners.get(command.id);
  if (owner) return owner === conversationId ? command : null;
  terminalCommandOwners.set(command.id, conversationId);
  if (terminalCommandOwners.size > 100) terminalCommandOwners.delete(terminalCommandOwners.keys().next().value!);
  return command;
}
// Diffs, file trees and a shell need room; the reading tabs keep the narrow column.
const WIDE: InspectorTab[] = ['changes', 'rollout', 'android', 'files', 'treemap', 'preview', 'canvas', 'specs', 'terminal', 'browser', 'pluginui', 'stats', 'approvals', 'inbox'];
const WIDTH_KEY = 'atlas.preference.inspector-width';
const readWidth = (owner: string) => { try { const value = Number(localStorage.getItem(`${WIDTH_KEY}.${encodeURIComponent(owner)}`)); return value >= 180 ? value : null; } catch { return null; } };
const widthLimits = () => {
  const min = Math.min(300, Math.max(180, window.innerWidth * 0.38));
  return { min, max: Math.max(min, Math.min(window.innerWidth * 0.62, Math.max(220, window.innerWidth * 0.82))) };
};

/** Drag the panel's left edge to set its width (kept on this machine); double-click goes back to automatic. */
function useResizableWidth(owner: string) {
  const key = `${WIDTH_KEY}.${encodeURIComponent(owner)}`;
  const [width, setWidth] = useState<number | null>(() => readWidth(owner));
  const [dragging, setDragging] = useState(false);
  useEffect(() => { setWidth(readWidth(owner)); }, [owner]);
  useEffect(() => {
    const clamp = () => setWidth((current) => {
      if (current === null) return null;
      const { min, max } = widthLimits();
      return Math.min(max, Math.max(min, current));
    });
    clamp();
    window.addEventListener('resize', clamp);
    return () => window.removeEventListener('resize', clamp);
  }, []);
  const start = (event: ReactPointerEvent<HTMLDivElement>) => {
    const panel = event.currentTarget.parentElement;
    if (!panel) return;
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = panel.getBoundingClientRect().width;
    let latest = startWidth;
    let moved = false;
    const move = (moveEvent: PointerEvent) => {
      // A click (or the two of a double-click) is not a drag: start only once the pointer travels.
      if (!moved && Math.abs(moveEvent.clientX - startX) < 3) return;
      if (!moved) { moved = true; setDragging(true); }
      const { min: minWidth, max: maxWidth } = widthLimits();
      latest = Math.round(Math.min(maxWidth, Math.max(minWidth, startWidth + startX - moveEvent.clientX)));
      setWidth(latest);
    };
    const end = () => {
      setDragging(false);
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', end);
      if (moved) try { localStorage.setItem(key, String(latest)); } catch { /* storage unavailable */ }
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', end);
  };
  const resizeByKeyboard = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const panelWidth = event.currentTarget.parentElement?.getBoundingClientRect().width ?? 340;
    const { min, max } = widthLimits();
    const next = Math.round(Math.min(max, Math.max(min, (width ?? panelWidth) + (event.key === 'ArrowLeft' ? 20 : -20))));
    setWidth(next);
    try { localStorage.setItem(key, String(next)); } catch { /* storage unavailable */ }
  };
  const reset = () => { setWidth(null); try { localStorage.removeItem(key); } catch { /* storage unavailable */ } };
  return { width, dragging, start, reset, resizeByKeyboard };
}

const TAB_BAR_KEY = 'atlas.preference.inspector-tabs';
type InspectorTabBarState = { order: string[]; closed: string[] };
function readTabBar(owner: string, available: readonly string[]): InspectorTabBarState {
  const fallback = { order: [...available], closed: [] };
  try {
    const value = JSON.parse(localStorage.getItem(`${TAB_BAR_KEY}.${encodeURIComponent(owner)}`) ?? 'null') as Partial<InspectorTabBarState> | null;
    if (!value || !Array.isArray(value.order) || !Array.isArray(value.closed)) return fallback;
    const order = [...new Set(value.order.filter((id): id is string => typeof id === 'string' && available.includes(id)))];
    for (const id of available) if (!order.includes(id)) order.push(id);
    const closed = [...new Set(value.closed.filter((id): id is string => typeof id === 'string' && available.includes(id)))];
    return { order, closed };
  } catch { return fallback; }
}
/**
 * One outer Inspector tab instance. Unlike the type-level `InspectorTab` key,
 * an instance survives when another instance of the same kind opens: file A and
 * file B get two file instances, two web pages get two browser instances, and a
 * second terminal/panel instance is possible as well. Internal tab strips
 * (FilesPanel/BrowserPanel/TerminalPanel) stay mounted per instance.
 */
export type InspectorInstance = {
  id: string;
  kind: InspectorTab;
  filePath?: string;
  url?: string;
};

const INSTANCE_KEY = 'atlas.preference.inspector-instances';
const INSTANCE_ID = /^[A-Za-z0-9][A-Za-z0-9._:~%-]{0,239}$/;

export function inspectorInstanceId(kind: InspectorTab, key?: string): string {
  return key ? `${kind}:${encodeURIComponent(key)}` : `panel:${kind}`;
}

export function moveInspectorInstanceBefore(order: readonly string[], id: string, targetId?: string): string[] {
  const next = order.filter((item) => item !== id);
  const index = targetId ? next.indexOf(targetId) : -1;
  next.splice(index < 0 ? next.length : index, 0, id);
  return next;
}

function normalizeInspectorInstances(value: unknown, validKinds: ReadonlySet<string>): InspectorInstance[] {
  if (!Array.isArray(value)) return [];
  const seen = new Set<string>();
  return value.flatMap((item) => {
    if (!item || typeof item !== 'object') return [];
    const record = item as Record<string, unknown>;
    const id = typeof record.id === 'string' ? record.id : '';
    const kind = typeof record.kind === 'string' ? record.kind : '';
    if (!id || !INSTANCE_ID.test(id) || !validKinds.has(kind) || seen.has(id)) return [];
    seen.add(id);
    const filePath = typeof record.filePath === 'string' && record.filePath ? record.filePath : undefined;
    const url = typeof record.url === 'string' && record.url ? record.url : undefined;
    return [{ id, kind, ...(filePath ? { filePath } : {}), ...(url ? { url } : {}) }];
  });
}

function readInspectorInstances(owner: string, validKinds: ReadonlySet<string>, fallbackKinds: readonly InspectorTab[]): InspectorInstance[] {
  try {
    const value = JSON.parse(localStorage.getItem(`${INSTANCE_KEY}.${encodeURIComponent(owner)}`) ?? 'null') as { version?: number; instances?: unknown } | null;
    if (value?.version === 1) {
      const stored = normalizeInspectorInstances(value.instances, validKinds);
      if (stored.length) return stored;
    }
  } catch { /* instance storage is optional */ }
  return fallbackKinds.map((kind) => ({ id: inspectorInstanceId(kind), kind }));
}

function writeInspectorInstances(owner: string, instances: readonly InspectorInstance[]) {
  try {
    localStorage.setItem(`${INSTANCE_KEY}.${encodeURIComponent(owner)}`, JSON.stringify({ version: 1, instances }));
  } catch { /* instance storage is optional */ }
}

export default function Inspector({ tab, onTab, onClose, fullScreenDiff = false, onFullScreenDiffChange, run, canvasEvents, artifacts, conversationTitle, modelName, tools, skills, activeSkills, capabilities, apiBaseUrl, connected, onToast, workspace, onChooseWorkspace, browserUrl, onBrowserUrl, browserSuggestions, onPick, terminalCommand, onSendToAtlas, onCiteToChat, onPreview, conversationId, worktree, onWorktreeChanged, onAsk, previewPath = '', username = '' }: {
  tab: InspectorTab;
  onTab: (tab: InspectorTab) => void;
  onClose: () => void;
  fullScreenDiff?: boolean;
  onFullScreenDiffChange?: (open: boolean) => void;
  run?: AgentRun;
  canvasEvents: AgentEvent[];
  artifacts: Artifact[];
  conversationTitle?: string;
  modelName: string;
  tools: ToolListResponse['tools'];
  skills: SkillInfo[];
  activeSkills: string[];
  capabilities: AgentCapabilityInfo[];
  apiBaseUrl: string;
  connected: boolean;
  onToast: (text: string) => void;
  workspace?: string | null;
  onChooseWorkspace: () => void;
  browserUrl: string;
  onBrowserUrl: (url: string) => void;
  browserSuggestions: string[];
  onPick: (picked: PickedElement) => void;
  terminalCommand: { id: string; text: string } | null;
  onSendToAtlas: (text: string) => void;
  /** 预览一键引用到对话；由 App 接到输入框。 */
  onCiteToChat?: (citation: import('./panels/document-preview').DocumentCitation) => void;
  onPreview: (url: string) => void;
  conversationId: string;
  worktree: { path: string; branch: string; base: string } | null;
  onWorktreeChanged: () => void;
  onAsk: (text: string) => void | Promise<void>;
  previewPath?: string;
  /** Display name used by history message rows; the host passes its signed-in name. */
  username?: string;
}) {
  const [selected, setSelected] = useState('');
  const [raw, setRaw] = useState(false);
  const [splitTab, setSplitTab] = useState<InspectorTab | null>(null);
  const [floating, setFloating] = useState(false);
  const [floatPosition, setFloatPosition] = useState<{ left: number; top: number } | null>(null);
  const [layoutPersistence] = useState(() => new InspectorLayoutPersistence());
  const [loadedLayout, setLoadedLayout] = useState<InspectorLayoutSnapshot | null>(null);
  const onTabRef = useRef(onTab);
  onTabRef.current = onTab;

  // Side-panel tab and width preferences follow the workspace across its conversations.
  const memoryOwner = workspace?.trim() || worktree?.path || conversationId;
  const resize = useResizableWidth(memoryOwner);
  const tabs: Array<[InspectorTab, string]> = composeInspectorTabs([
    ['overview', '任务概览'], ['artifacts', `产物${artifacts.length ? ` ${artifacts.length}` : ''}`], ['deliverables', '交付物'], ['activity', '步骤'], ['trajectory', '轨迹'], ['stats', '统计'], ['goals', '计划目标'], ['approvals', '审批审计'], ['changes', '改动'], ['rollout', '运行记录'], ['android', 'Android'], ['files', '文件'], ['treemap', '树图'], ['preview', '预览'], ['canvas', '画布'], ['specs', '规格'], ['terminal', '终端'], ['browser', '浏览器'], ['pluginui', '插件页面'], ['context', '上下文'], ['history', '会话检查'], ['processes', '进程'], ['dashboard', '看板'], ['inbox', t('队列')],
  ], listInspectorTabs());
  const tabIds = ['tabs', ...tabs.map(([id]) => id)].join('|');
  const validLayoutTabs = useMemo(() => new Set(tabIds.split('|')), [tabIds]);
  const defaultPrimaryKinds = tabs.filter(([id], index) => index < 4 || id === 'goals').map(([id]) => id);

  const [instances, setInstances] = useState<InspectorInstance[]>(() => {
    const tabBarState = readTabBar(memoryOwner, defaultPrimaryKinds);
    const fallback = tabBarState.order.filter((id) => !tabBarState.closed.includes(id));
    const list = readInspectorInstances(memoryOwner, validLayoutTabs, fallback.length ? fallback : ['tabs']);
    if (tab === 'files' && previewPath) {
      const id = inspectorInstanceId('files', previewPath);
      if (!list.some((item) => item.id === id)) list.push({ id, kind: 'files', filePath: previewPath });
    }
    if (!list.some((item) => item.kind === tab)) list.push({ id: inspectorInstanceId(tab), kind: tab });
    return list;
  });
  const [activeInstanceId, setActiveInstanceId] = useState('');
  const [mountedInstances, setMountedInstances] = useState<Record<string, boolean>>({});
  const [instanceOwner, setInstanceOwner] = useState(memoryOwner);
  const [draggedInstance, setDraggedInstance] = useState('');
  const [tabBarOverflow, setTabBarOverflow] = useState({ left: false, right: false });
  const tabBarRef = useRef<HTMLDivElement>(null);
  const instanceTabRefs = useRef(new Map<string, HTMLButtonElement>());
  const pendingInstanceRef = useRef('');
  const lastTabRef = useRef('');
  const lastPreviewRef = useRef('');

  useEffect(() => {
    const tabBarState = readTabBar(memoryOwner, defaultPrimaryKinds);
    const fallback = tabBarState.order.filter((id) => !tabBarState.closed.includes(id));
    const list = readInspectorInstances(memoryOwner, validLayoutTabs, fallback.length ? fallback : ['tabs']);
    if (tab === 'files' && previewPath) {
      const id = inspectorInstanceId('files', previewPath);
      if (!list.some((item) => item.id === id)) list.push({ id, kind: 'files', filePath: previewPath });
    }
    if (!list.some((item) => item.kind === tab)) list.push({ id: inspectorInstanceId(tab), kind: tab });
    setInstances(list);
    const preferred = loadedLayout?.conversationId === memoryOwner ? loadedLayout.layout.tab : '';
    const target = list.find((item) => item.kind === preferred) ?? list[0];
    setActiveInstanceId(target?.id ?? '');
    setMountedInstances(target ? { [target.id]: true } : {});
    setInstanceOwner(memoryOwner);
    // The layout snapshot is loaded by the effect below; memoryOwner changes are what reset tabs.
  }, [memoryOwner]);
  useEffect(() => {
    if (instanceOwner === memoryOwner && instances.length) writeInspectorInstances(memoryOwner, instances);
  }, [instanceOwner, memoryOwner, instances]);

  useEffect(() => {
    const viewport = { width: window.innerWidth, height: window.innerHeight };
    const snapshot = layoutPersistence.activate(memoryOwner, validLayoutTabs, viewport);
    const { layout } = snapshot;
    onTabRef.current(layout.tab);
    setSplitTab(layout.splitTab);
    setFloating(layout.floating);
    setFloatPosition(layout.floatPosition);
    setLoadedLayout(snapshot);
  }, [memoryOwner, layoutPersistence, validLayoutTabs]);
  useEffect(() => {
    if (!loadedLayout || loadedLayout.conversationId !== memoryOwner) return;
    layoutPersistence.persist(loadedLayout, { version: 1, tab: activeInstanceId ? (instances.find((item) => item.id === activeInstanceId)?.kind ?? tab) : tab, splitTab, floating, floatPosition },
      validLayoutTabs, { width: window.innerWidth, height: window.innerHeight });
  }, [memoryOwner, layoutPersistence, loadedLayout, tab, activeInstanceId, instances, splitTab, floating, floatPosition, validLayoutTabs]);

  const ensureInstance = useCallback((kind: InspectorTab, options: { filePath?: string; url?: string; forceNew?: boolean } = {}) => {
    const key = options.filePath ?? options.url;
    const id = options.forceNew ? inspectorInstanceId(kind, `${key ?? ''}~${crypto.randomUUID()}`) : inspectorInstanceId(kind, key);
    let target = options.forceNew ? undefined : instances.find((item) => item.id === id);
    if (!target && kind === 'browser' && !key) target = instances.find((item) => item.kind === 'browser' && !item.url);
    if (!target) {
      target = { id, kind, ...(options.filePath ? { filePath: options.filePath } : {}), ...(options.url ? { url: options.url } : {}) };
      const created = target;
      setInstances((current) => current.some((item) => item.id === created.id) ? current : [...current, created]);
    }
    const targetId = target.id;
    setActiveInstanceId(targetId);
    setMountedInstances((current) => current[targetId] ? current : { ...current, [targetId]: true });
    return target;
  }, [instances]);

  useEffect(() => {
    const previous = lastTabRef.current;
    lastTabRef.current = tab;
    const pending = pendingInstanceRef.current;
    if (pending) {
      pendingInstanceRef.current = '';
      if (instances.some((item) => item.id === pending)) { setActiveInstanceId(pending); return; }
    }
    if (tab === 'files' && previewPath) { ensureInstance('files', { filePath: previewPath }); return; }
    if (tab === 'browser' && browserUrl && previous !== 'browser') { ensureInstance('browser', { url: browserUrl }); return; }
    ensureInstance(tab);
    // Only external tab-kind changes retarget the instance; instance activation updates internally.
  }, [tab]);
  useEffect(() => {
    if (lastPreviewRef.current === previewPath) return;
    lastPreviewRef.current = previewPath;
    if (!previewPath) return;
    if (tab === 'files') ensureInstance('files', { filePath: previewPath });
    else if (tab === 'preview') setInstances((current) => current.map((item) => item.kind === 'preview' ? { ...item, filePath: previewPath } : item));
  }, [previewPath, tab]);
  useEffect(() => {
    if (tab !== 'browser' || !browserUrl) return;
    setInstances((current) => {
      const active = current.find((item) => item.id === activeInstanceId && item.kind === 'browser');
      if (!active || active.url === browserUrl) return current;
      return current.map((item) => item.id === active.id ? { ...item, url: browserUrl } : item);
    });
  }, [browserUrl, tab, activeInstanceId]);

  const activeInstance = instances.find((item) => item.id === activeInstanceId) ?? instances.find((item) => item.kind === tab) ?? instances[0];
  const activeKind = activeInstance?.kind ?? tab;
  const instanceLabel = (instance: InspectorInstance) => {
    if (instance.kind === 'files' || instance.kind === 'preview') {
      const path = instance.filePath ?? '';
      if (path) return path.split(/[\\/]/).filter(Boolean).at(-1) || path;
    }
    if (instance.kind === 'browser' && instance.url) {
      try { return new URL(instance.url).host || instance.url; } catch { return instance.url; }
    }
    return tabs.find(([id]) => id === instance.kind)?.[1] ?? instance.kind;
  };
  const activateInstance = (instance: InspectorInstance) => {
    setActiveInstanceId(instance.id);
    setMountedInstances((current) => current[instance.id] ? current : { ...current, [instance.id]: true });
    if (instance.kind !== tab) {
      pendingInstanceRef.current = instance.id;
      lastTabRef.current = instance.kind;
      onTab(instance.kind);
    }
  };
  const closeInstance = (id: string) => {
    const index = instances.findIndex((item) => item.id === id);
    if (index < 0) return;
    const next = instances.filter((item) => item.id !== id);
    setInstances(next);
    setMountedInstances((current) => {
      const copy = { ...current };
      delete copy[id];
      return copy;
    });
    if (id !== activeInstanceId) return;
    const fallback = next[Math.min(index, next.length - 1)];
    if (!fallback) { onClose(); return; }
    setActiveInstanceId(fallback.id);
    if (fallback.kind !== tab) {
      pendingInstanceRef.current = fallback.id;
      lastTabRef.current = fallback.kind;
      onTab(fallback.kind);
    }
  };
  const updateTabBarOverflow = () => {
    const node = tabBarRef.current;
    if (!node) return;
    setTabBarOverflow({
      left: node.scrollLeft > 2,
      right: node.scrollLeft + node.clientWidth < node.scrollWidth - 2,
    });
  };
  useEffect(() => { updateTabBarOverflow(); }, [instances.length, activeInstanceId]);
  useEffect(() => {
    const node = activeInstanceId ? instanceTabRefs.current.get(activeInstanceId) : undefined;
    try { node?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' }); } catch { /* happy-dom and older webviews */ }
  }, [activeInstanceId]);

  const panelId = useId();
  const dockRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const owner = dockRef.current;
    if (owner) return observeDockFocus(owner);
  }, [conversationId]);
  const defaultPrimarySet = new Set(defaultPrimaryKinds);
  const extraTab = activeInstance && !defaultPrimarySet.has(activeInstance.kind) ? instanceLabel(activeInstance) : undefined;
  const headerButton = 'pressable grid size-7 shrink-0 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg aria-pressed:bg-selected aria-pressed:text-heading';
  const extensionTab = getInspectorTab(activeKind);
  const splitExtension = splitTab ? getInspectorTab(splitTab) : undefined;
  const wide = WIDE.includes(activeKind) || Boolean(extensionTab?.wide) || Boolean(getInspectorTabSlot(activeKind)?.wide);
  const frameStyle = {
    ...inspectorCssVars(activeKind),
    ...(!fullScreenDiff && resize.width ? { width: resize.width } : {}),
    ...(floating && floatPosition ? { left: floatPosition.left, top: floatPosition.top, right: 'auto', bottom: 'auto' } : {}),
  } as CSSProperties;
  const showingTranscript = ['overview', 'trajectory', 'stats', 'history', 'dashboard'].includes(activeKind);
  const messages: ConversationMessage[] = useAtlasStore((state) => showingTranscript
    ? state.conversationMessages[conversationId] ?? EMPTY_MESSAGES : EMPTY_MESSAGES);
  const conversationRuns = useAtlasStore((state) => activeKind === 'dashboard' ? state.runs : EMPTY_RUNS);
  const events: AgentEvent[] = run?.events ?? [];
  const steps = useMemo(() => buildTimeline(events).flatMap((item) => item.kind === 'steps' ? item.steps : []), [events]);
  // Read-only projection of the props already in hand: transcript, current run steps, and its raw
  // events (token usage / compaction reports). No fetch, no IPC, no new runtime event.
  const statsSnapshot = useMemo(() => projectStats({ messages, steps, events: run?.events }), [messages, steps, run?.events]);
  const dashboardSteps = useMemo(() => conversationRuns.filter((item) => item.conversationId === conversationId)
    .flatMap((item) => buildTimeline(item.events).flatMap((entry) => entry.kind === 'steps' ? entry.steps : [])), [conversationRuns, conversationId]);
  const current = artifacts.find((item) => item.id === selected);
  const refreshKey = `${run?.id}:${run?.status}`;
  // A presented file is already in the backend registry; use the newest event
  // sequence as a cache key so the list re-reads without a second event type.
  const presentedSequence = events.reduce((latest, event) => event.type === 'deliverable.presented' ? Math.max(latest, event.sequence) : latest, 0);
  const scopedTerminalCommand = commandForConversation(terminalCommand, conversationId);
  const dragFloat = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!floating || (event.target as HTMLElement).closest('button,[role="tab"]')) return;
    event.preventDefault();
    const start = { x: event.clientX, y: event.clientY };
    const rect = event.currentTarget.parentElement!.getBoundingClientRect();
    const origin = floatPosition ?? { left: rect.left, top: rect.top };
    const move = (pointer: PointerEvent) => setFloatPosition(moveInspectorFloat(origin, { x: pointer.clientX - start.x, y: pointer.clientY - start.y }, { width: window.innerWidth, height: window.innerHeight }));
    const stop = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', stop); };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', stop, { once: true });
  };
  const openTabKind = (kind: InspectorTab) => {
    if (kind === 'files') ensureInstance('files', { filePath: previewPath || undefined, forceNew: true });
    else if (kind === 'browser') ensureInstance('browser', { url: browserUrl || undefined, forceNew: true });
    else ensureInstance(kind);
  };
  const renderPanelContent = (instance: InspectorInstance) => {
    const kind = instance.kind;
    const extension = getInspectorTab(kind);
    return <>
      {kind === 'tabs' && <section aria-label={t("任务面板标签概览")} className="grid grid-cols-[repeat(auto-fit,minmax(min(122px,100%),1fr))] gap-2">
        {tabs.map(([id, label]) => <button key={id} type="button" onClick={() => openTabKind(id)} className="pressable flex min-h-12 flex-col items-start justify-center gap-0.5 rounded-lg bg-sunken/60 p-2.5 text-left hover:bg-hover">
          <span className="text-[13px] font-medium text-fg">{label}</span><span className="text-[11.5px] tabular-nums text-fg-3">{id === 'artifacts' ? t(`${artifacts.length} 个产物`) : id === 'activity' ? t(`${steps.length} 个当前步骤`) : id === 'changes' && run ? RUN_LABEL[run.status] ?? run.status : null}</span>
        </button>)}
      </section>}
      {kind === 'overview' && <div className="grid gap-4">
        <TaskOverviewPanel events={events} artifacts={artifacts} messages={messages} onTab={(next) => openTabKind(next)} />
        {apiBaseUrl && <ExternalAgentTasksCard apiBaseUrl={apiBaseUrl} defaultCwd={workspace ?? ''} onToast={onToast} />}
      </div>}
      {kind === 'artifacts' && <div className="grid gap-2">
        {artifacts.length ? <>
          {artifacts.map((artifact) => <button key={artifact.id} type="button" onClick={() => setSelected(artifact.id === selected ? '' : artifact.id)}
            className={cn('pressable card-surface flex items-start gap-3 rounded-xl p-3 text-left', selected === artifact.id && 'shadow-[inset_0_0_0_1px_var(--brand)]')}>
            <FileText size={16} aria-hidden="true" className="mt-0.5 shrink-0 text-brand" />
            <span className="min-w-0"><b className="block truncate text-[13.5px] font-medium text-fg" title={artifact.name}>{artifact.name}</b><small className="block truncate text-[12px] text-fg-3" title={artifact.path ?? artifact.type}>{artifact.path ?? artifact.type}</small></span>
          </button>)}
          {current?.summary && <p className="mt-2 rounded-xl bg-sunken p-3 text-[13px] leading-[1.7] text-fg-2">{current.summary}</p>}
          {current?.path && <ArtifactActions path={current.path} root={worktree?.path ?? workspace ?? ''} onPreview={onPreview} />}
        </> : <Empty title={t("还没有产物")} body={t("Atlas 写出或改动的文件、生成的报告会出现在这里。")} />}
        <ArtifactSitesPanel apiBaseUrl={apiBaseUrl} workspace={worktree?.path ?? workspace ?? ''} artifact={current} onPreview={onPreview} onToast={onToast} />
      </div>}
      {kind === 'deliverables' && <DeliverablesPanel conversationId={conversationId} apiBaseUrl={apiBaseUrl} connected={connected}
        workspace={worktree?.path ?? workspace ?? null} onToast={onToast} refreshKey={refreshKey} presentedSequence={presentedSequence} />}

      {kind === 'activity' && (run ? <>
        {steps.length ? <ol className="m-0 grid list-none gap-2.5 p-0">
          {steps.map((step) => <li key={step.id} className="grid grid-cols-[10px_minmax(0,1fr)] gap-2.5 text-[13px]">
            <span className={cn('mt-[7px] size-2 rounded-full', step.state === 'failed' ? 'bg-danger' : step.state === 'running' ? 'bg-brand' : 'bg-ok')} />
            <span className="min-w-0"><span className="text-fg">{step.verb}</span>{step.target && <code className="ml-1.5 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-2" translate="no">{step.target}</code>}
              <small className="block text-[11.5px] tabular-nums text-fg-3">{new Date(step.startedAt).toLocaleTimeString()}{step.endedAt ? `，${duration(step.startedAt, step.endedAt)}` : ''}</small></span>
          </li>)}
        </ol> : <Empty title={t("这次没有调用工具")} body={t("Atlas 直接回答了，没有读文件或运行命令。")} />}
        <button type="button" aria-expanded={raw} onClick={() => setRaw((value) => !value)} className="mt-5 text-[12px] tabular-nums text-fg-3 underline decoration-line-strong underline-offset-[3px] hover:text-fg">{raw ? t("收起原始事件") : t(`查看原始事件（${events.length}）`)}</button>
        {raw && <ul className="mt-2 grid list-none gap-1 p-0 font-mono text-[11.5px] text-fg-3">{events.map((event) => {
          const line = `${new Date(event.timestamp).toLocaleTimeString()} ${event.type} ${String(event.data.name ?? event.data.phase ?? event.data.status ?? '')}`;
          return <li key={event.id} className="truncate tabular-nums" title={line}>{line}</li>;
        })}</ul>}
      </> : <Empty title={t("还没有开始")} body={t("发出一个任务后，Atlas 做的每一步都会记在这里。")} />)}

      {kind === 'trajectory' && <TrajectoryPanel events={events} messages={messages} conversationId={conversationId} runStatus={run?.status}
        eventsTruncated={run?.eventsTruncated} droppedEventCount={run?.droppedEventCount} />}

      {kind === 'stats' && <StatsView snapshot={statsSnapshot} />}
      {kind === 'history' && <InspectorSessionHistory key={`${conversationId}:${instance.id}`} conversationId={conversationId}
        events={events} stats={statsSnapshot} username={username} />}

      {kind === 'goals' && <GoalPlanPanel apiBaseUrl={apiBaseUrl} connected={connected} conversationId={conversationId} events={events} onToast={onToast} refreshKey={refreshKey} />}

      {kind === 'approvals' && <div className="grid gap-4"><InspectorApprovalLinks apiBaseUrl={apiBaseUrl} connected={connected} /><ApprovalInspectorPanel apiBaseUrl={apiBaseUrl} connected={connected} /><FeedbackAuditPanel apiBaseUrl={apiBaseUrl} connected={connected} refreshKey={refreshKey} /></div>}

      {kind === 'changes' && <ChangesPanel runId={run?.id} runStatus={run?.status} apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} onAsk={onAsk} workspace={worktree?.path ?? workspace} fullscreen={fullScreenDiff} onOpenFullscreen={() => onFullScreenDiffChange?.(true)} />}
      {kind === 'rollout' && <RolloutPanel runId={run?.id} apiBaseUrl={apiBaseUrl} conversationId={conversationId} />}
      {kind === 'android' && <AndroidEmulatorPanel apiBaseUrl={apiBaseUrl} workspace={worktree?.path ?? workspace} connected={connected} />}

      {kind === 'specs' && <SpecsPanel workspace={worktree?.path ?? workspace} onChooseWorkspace={onChooseWorkspace} refreshKey={refreshKey} onAsk={onAsk} />}
      {kind === 'files' && <FilesPanel workspace={worktree?.path ?? workspace} onChooseWorkspace={onChooseWorkspace} refreshKey={refreshKey} onPreview={onPreview} runEvents={run?.events} onShowChanges={() => ensureInstance('changes')} initialFilePath={instance.filePath ?? ''} onCiteToChat={onCiteToChat} onToast={onToast} />}
      {kind === 'treemap' && <RepoTreemapPanel workspace={worktree?.path ?? workspace} onChooseWorkspace={onChooseWorkspace} onOpenFile={(path) => { useAtlasStore.getState().requestFileOpen(path); ensureInstance('files', { filePath: path }); }} />}
      {kind === 'preview' && <FilesPanel workspace={worktree?.path ?? workspace} onChooseWorkspace={onChooseWorkspace} refreshKey={refreshKey} onPreview={onPreview} previewOnly previewPath={instance.filePath ?? previewPath} onCiteToChat={onCiteToChat} onToast={onToast} />}
      {kind === 'canvas' && <AgentCanvasPanel events={canvasEvents} />}

      {kind === 'terminal' && <div className="h-full">
        {/* Terminal and browser get an opaque workbench surface: no glass-on-glass grey. */}
        <div className="inspector-panel-surface h-full min-h-0 overflow-hidden rounded-xl p-2">
          {workspace || !connected ? connected
            ? <TerminalPanel conversationId={conversationId} cwd={workspace!} active={instance.id === activeInstanceId} command={scopedTerminalCommand} onSendToAtlas={onSendToAtlas} />
            : <Empty title={t("后端没有连接")} body={t("连上 Atlas 后端后才能打开终端。")} />
            : <Empty title={t("先选工作目录")} body={t("终端会在这个会话的工作目录里打开。")} icon={<FolderOpen size={22} aria-hidden="true" />}
              action={<button type="button" onClick={onChooseWorkspace} className="primary-fill inline-flex h-8 items-center gap-2 rounded-lg px-3.5 text-[13px] font-medium"><FolderOpen size={15} aria-hidden="true" />{t("选择文件夹")}</button>} />}
        </div>
      </div>}

      {kind === 'browser' && <div className="h-full">
        <div className="inspector-panel-surface h-full min-h-0 overflow-hidden rounded-xl p-2">
          <BrowserPanel url={instance.url ?? ''} onUrl={(url) => { setInstances((items) => items.map((item) => item.id === instance.id ? { ...item, url } : item)); onBrowserUrl(url); }}
            suggestions={browserSuggestions} onPick={onPick} onToast={onToast} onAsk={onAsk}
            workspace={worktree?.path ?? workspace}
            apiBaseUrl={apiBaseUrl} runId={run?.id} events={events} />
        </div>
      </div>}

      {kind === 'pluginui' && <div className="h-full min-h-0 overflow-auto">
        <PluginUiPanel apiBaseUrl={apiBaseUrl} sessionId={conversationId} />
      </div>}

      {kind === 'processes' && <ProcessesPanel onToast={onToast} />}

      {kind === 'dashboard' && <SessionDashboardPanel apiBaseUrl={apiBaseUrl} conversationId={conversationId} messages={messages} steps={dashboardSteps} />}
      {kind === 'inbox' && <InboxPanel apiBaseUrl={apiBaseUrl} conversationId={conversationId} />}

      {kind === 'context' && <ContextTab conversationTitle={conversationTitle} modelName={modelName} run={run} tools={tools} skills={skills} activeSkills={activeSkills}
        capabilities={capabilities} workspace={workspace} onChooseWorkspace={onChooseWorkspace} connected={connected}
        conversationId={conversationId} worktree={worktree} onWorktreeChanged={onWorktreeChanged} onToast={onToast} onPreview={onPreview} onAsk={onAsk} />}
      {extension && kind !== 'stats' && <SlotErrorBoundary
        slotName={extension.label}
        owner={getInspectorTabOwner(extension.id)}
        compact
      >
        <SlotContent render={extension.render} context={{ conversationId, apiBaseUrl, connected, workspace, onToast }} />
      </SlotErrorBoundary>}
    </>;
  };
  const panelInstances = instances.filter((instance) => mountedInstances[instance.id] || instance.id === activeInstance?.id);
  return <aside ref={dockRef} tabIndex={-1} {...inspectorSlotAttributes(activeKind)} data-atlas-inspector="" aria-label={fullScreenDiff ? '全屏差异查看器' : '任务面板'} style={frameStyle}
    className={cn('glass-panel relative flex shrink-0 flex-col overflow-hidden rounded-2xl', fullScreenDiff ? 'fixed inset-3 z-40 min-w-0' : floating ? 'fixed bottom-4 right-4 top-14 z-40 min-w-0 w-[min(620px,82vw)]' : 'min-w-0', !fullScreenDiff && !floating && !resize.width && (wide ? 'w-[min(480px,62vw)]' : 'w-[min(340px,62vw)]'))}>
    {!fullScreenDiff && <div role="separator" aria-orientation="vertical" aria-label={t("拖动或使用方向键调整任务面板宽度，双击恢复自动")} aria-valuemin={widthLimits().min} aria-valuemax={widthLimits().max} aria-valuenow={Math.min(widthLimits().max, Math.max(widthLimits().min, resize.width ?? (wide ? 480 : 340)))} tabIndex={0} title={t("拖动或用方向键调整宽度，双击恢复自动")}
      onPointerDown={resize.start} onDoubleClick={resize.reset} onKeyDown={resize.resizeByKeyboard}
      className={cn('absolute inset-y-0 left-0 z-10 w-2 cursor-col-resize after:absolute after:inset-y-0 after:left-[3px] after:w-0.5 after:rounded-full after:transition-colors hover:after:bg-brand/50', resize.dragging && 'after:bg-brand')} />}
    {/* While dragging, keep the embedded browser from swallowing the pointer. */}
    {resize.dragging && <div className="fixed inset-0 z-50 cursor-col-resize" />}
    <div className="shrink-0 border-b border-line">
      <div onPointerDown={dragFloat} className={cn('inspector-header flex min-w-0 items-center gap-1 px-3', floating && 'cursor-move')}>
        {fullScreenDiff ? <>
          <FileText size={16} aria-hidden="true" className="shrink-0 text-brand" />
          <strong className="min-w-0 flex-1 truncate text-[13px] font-semibold text-heading">{t(`全屏差异查看器`)}</strong>
          <span className="hidden text-[11.5px] text-fg-2 md:inline">{t(`Ctrl+Alt+[ / Ctrl+Alt+] 折叠或展开 · Ctrl+Alt+↑/↓ 跳转差异块`)}</span>
          <button type="button" aria-label={t("返回任务面板")} title={t("返回任务面板")} onClick={() => onFullScreenDiffChange?.(false)} className={headerButton}><Minimize2 size={15} aria-hidden="true" /></button>
        </> : <>
          <div className="flex min-w-0 flex-1 items-baseline gap-1.5">
            <strong className="shrink-0 text-[13px] font-semibold text-heading">{t(`任务面板`)}</strong>
            {extraTab && <span className="min-w-0 truncate text-[11.5px] text-fg-2" title={extraTab[1]}>{extraTab[1]}</span>}
          </div>
          <button type="button" aria-label={t("查看任务面板标签概览")} title={t("所有标签")} aria-pressed={activeKind === 'tabs'} onClick={() => ensureInstance('tabs')} className={headerButton}><LayoutGrid size={15} aria-hidden="true" /></button>
          <button type="button" aria-label={splitTab ? '关闭分屏' : '拆分任务面板'} title={splitTab ? '关闭分屏' : '拆分任务面板'} aria-pressed={Boolean(splitTab)} onClick={() => setSplitTab((current) => current ? null : 'overview')} className={headerButton}><Columns2 size={15} aria-hidden="true" /></button>
          <button type="button" aria-label={floating ? '停靠任务面板' : '浮动任务面板'} title={floating ? '停靠任务面板' : '浮动任务面板'} aria-pressed={floating} onClick={() => setFloating((value) => !value)} className={headerButton}><PanelRight size={15} aria-hidden="true" /></button>
        </>}
        <button type="button" aria-label={fullScreenDiff ? '关闭差异查看器' : '收起任务面板'} title={fullScreenDiff ? '关闭差异查看器' : '收起任务面板'} onClick={onClose} className={headerButton}><X size={15} aria-hidden="true" /></button>
      </div>
      {!fullScreenDiff && <div className="flex min-w-0 items-center gap-1 px-2 pb-2">
        {tabBarOverflow.left && <button type="button" aria-label={t("向左滚动标签")} title={t("向左滚动标签")} onClick={() => tabBarRef.current?.scrollBy({ left: -120, behavior: 'smooth' })} className="pressable grid size-6 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><ChevronLeft size={12} aria-hidden="true" /></button>}
        <div ref={tabBarRef} onScroll={updateTabBarOverflow} className="flex min-w-0 flex-1 gap-0.5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" role="tablist" aria-label={t("任务面板实例标签")} data-inspector-tabstrip>
        {instances.map((instance, index) => {
          const label = instanceLabel(instance);
          const active = instance.id === activeInstance?.id;
          return <div key={instance.id} data-inspector-instance={instance.id} draggable
            onDragStart={(event) => { setDraggedInstance(instance.id); event.dataTransfer.setData('text/plain', instance.id); event.dataTransfer.effectAllowed = 'move'; }}
            onDragEnd={() => setDraggedInstance('')}
            onDragOver={(event) => event.preventDefault()}
            onDrop={(event) => {
              event.preventDefault();
              const source = event.dataTransfer.getData('text/plain') || draggedInstance;
              if (!source || source === instance.id) return;
              setInstances((current) => {
                const order = moveInspectorInstanceBefore(current.map((item) => item.id), source, instance.id);
                return order.map((id) => current.find((item) => item.id === id)!).filter(Boolean);
              });
              setDraggedInstance('');
            }}
            className="group relative flex min-w-[60px] max-w-[156px] flex-1">
            <button ref={(node) => { if (node) instanceTabRefs.current.set(instance.id, node); else instanceTabRefs.current.delete(instance.id); }}
              type="button" role="tab" aria-label={label} aria-selected={active} aria-controls={panelId} title={label}
              tabIndex={active || (index === 0 && !activeInstance) ? 0 : -1}
              onClick={(event) => { if (event.button === 1) return; activateInstance(instance); }}
              onAuxClick={(event) => { if (event.button !== 1) return; event.preventDefault(); event.stopPropagation(); closeInstance(instance.id); }}
              onKeyDown={(event) => {
                const last = instances.length - 1;
                const next = event.key === 'ArrowRight' ? (index + 1) % instances.length : event.key === 'ArrowLeft' ? (index + last) % instances.length : event.key === 'Home' ? 0 : event.key === 'End' ? last : null;
                if (next === null) return;
                event.preventDefault();
                activateInstance(instances[next]);
                instanceTabRefs.current.get(instances[next].id)?.focus();
              }}
              className={cn('pressable min-h-8 min-w-0 flex-1 overflow-hidden rounded-md px-2 pr-5 text-left text-[11.5px]', active ? 'bg-selected font-semibold text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg')}><span className="block truncate">{label}</span></button>
            <button type="button" aria-label={t(`关闭${label}标签`)} title={t(`关闭${label}标签`)} onClick={(event) => { event.preventDefault(); event.stopPropagation(); closeInstance(instance.id); }}
              className="absolute right-0.5 top-1/2 hidden size-5 -translate-y-1/2 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg group-hover:grid group-focus-within:grid"><X size={11} aria-hidden="true" /></button>
          </div>;
        })}
        </div>
        {tabBarOverflow.right && <button type="button" aria-label={t("向右滚动标签")} title={t("向右滚动标签")} onClick={() => tabBarRef.current?.scrollBy({ left: 120, behavior: 'smooth' })} className="pressable grid size-6 shrink-0 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><ChevronRight size={12} aria-hidden="true" /></button>}
        <Menu>
          <MenuTrigger asChild><button type="button" aria-label={t("添加任务面板标签")} title={t("添加任务面板标签")} className={headerButton}><Plus size={14} aria-hidden="true" /></button></MenuTrigger>
          <MenuContent align="end" className="min-w-[190px]">
            <MenuLabel>{t("新建实例")}</MenuLabel>
            <MenuItem onSelect={() => ensureInstance('files', { filePath: previewPath || undefined, forceNew: true })}><FileText />{t("新建文件实例")}</MenuItem>
            <MenuItem onSelect={() => ensureInstance('browser', { url: browserUrl || undefined, forceNew: true })}><Globe />{t("新建网页实例")}</MenuItem>
            <MenuItem onSelect={() => ensureInstance('terminal', { forceNew: true })}><Terminal />{t("新建终端实例")}</MenuItem>
            <MenuItem onSelect={() => ensureInstance('changes', { forceNew: true })}><Columns2 />{t("新建改动面板实例")}</MenuItem>
            <MenuSeparator />
            <MenuItem onSelect={() => ensureInstance('tabs')}><LayoutGrid />{t("所有标签")}</MenuItem>
          </MenuContent>
        </Menu>
      </div>}
    </div>

    <div className={cn('grid min-h-0 flex-1 grid-rows-[minmax(0,1fr)]', splitTab && 'grid-cols-[minmax(0,1fr)_minmax(0,1fr)] divide-x divide-line')}>
    {panelInstances.map((instance) => {
      const active = instance.id === activeInstance?.id;
      return <div key={instance.id} id={active ? panelId : undefined} tabIndex={-1} data-inspector-instance-panel={instance.id} data-inspector-pane={instance.kind} data-dock-pane="primary" data-dock-occurrence={instance.id} role="tabpanel" aria-label={instanceLabel(instance)} hidden={!active}
        className="inspector-scroll min-h-0 scroll-contain overflow-auto p-4">
        {renderPanelContent(instance)}
      </div>;
    })}
    {splitTab && <section aria-label={t("分屏面板")} tabIndex={-1} data-dock-pane="split" data-dock-occurrence={splitTab} className="flex min-h-0 flex-col">
      <div className="flex items-center gap-2 border-b border-line px-3 py-2">
        <label htmlFor="inspector-split-tab" className="shrink-0 text-[11.5px] text-fg-3">{t(`分屏标签`)}</label>
        <select id="inspector-split-tab" value={splitTab} onChange={(event) => setSplitTab(event.target.value)} className="min-w-0 flex-1 rounded-md bg-sunken px-2 py-1 text-[12px] text-fg">
          {tabs.filter(([id]) => id !== activeKind).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
        <button type="button" aria-label={t("关闭分屏")} onClick={() => setSplitTab(null)} className="pressable grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><X size={14} aria-hidden="true" /></button>
      </div>
      <div className="inspector-scroll min-h-0 scroll-contain flex-1 overflow-auto p-4">
        {splitExtension ? <SlotErrorBoundary slotName={t(`分屏 · ${splitExtension.label}`)} owner={getInspectorTabOwner(splitExtension.id)} compact>
          <SlotContent render={splitExtension.render} context={{ conversationId, apiBaseUrl, connected, workspace, onToast }} />
        </SlotErrorBoundary> : <div className="grid gap-2 text-[12px] text-fg-2">
          <strong>{tabs.find(([id]) => id === splitTab)?.[1] ?? splitTab}</strong>
          <p className="m-0 text-fg-3">{t(`此标签已加入分屏布局。`)}</p>
          <button type="button" onClick={() => ensureInstance(splitTab)} className="justify-self-start rounded-lg bg-sunken px-2.5 py-1.5 hover:bg-hover">{t(`在主面板打开`)}</button>
        </div>}
      </div>
    </section>}
    </div>
  </aside>;
}

function InspectorSessionHistory({ conversationId, events, stats, username }: {
  conversationId: string;
  events: readonly AgentEvent[];
  stats: ReturnType<typeof projectStats>;
  username: string;
}) {
  const source = useMemo(() => ({
    getSnapshot: () => useAtlasStore.getState().conversationMessages[conversationId] ?? EMPTY_MESSAGES,
    subscribe: (listener: () => void) => useAtlasStore.subscribe((current, previous) => {
      if (current.conversationMessages[conversationId] !== previous.conversationMessages[conversationId]) listener();
    }),
  }), [conversationId]);
  const hasMore = useAtlasStore((state) => Boolean(state.messagesHasEarlier[conversationId]));
  const loadingOlder = useAtlasStore((state) => state.loadingEarlierConversationId === conversationId);
  return <SessionInspectorPanel conversationId={conversationId} source={source} pager={{ hasMore, loadingOlder }}
    loadOlder={() => useAtlasStore.getState().loadEarlier(conversationId)} events={events} stats={stats} username={username} />;
}

function ContextTab({ conversationTitle, modelName, run, tools, skills, activeSkills, capabilities, workspace, onChooseWorkspace, connected, conversationId, worktree, onWorktreeChanged, onToast, onPreview, onAsk }: {
  conversationTitle?: string; modelName: string; run?: AgentRun; tools: ToolListResponse['tools']; skills: SkillInfo[]; activeSkills: string[];
  capabilities: AgentCapabilityInfo[]; workspace?: string | null; onChooseWorkspace: () => void; connected: boolean;
  conversationId: string; worktree: { path: string; branch: string; base: string } | null; onWorktreeChanged: () => void; onToast: (text: string) => void;
  onPreview: (url: string) => void; onAsk: (text: string) => void;
}) {
  const [rules, setRules] = useState<Array<{ path: string; bytes: number }> | null>(null);
  useEffect(() => {
    if (!workspace || !connected) { setRules(null); return; }
    let stale = false;
    backend.getWorkspaceRules(workspace).then((files) => { if (!stale) setRules(files); }).catch(() => { if (!stale) setRules(null); });
    return () => { stale = true; };
  }, [workspace, connected]);
  const latestUsage = [...(run?.events ?? [])].reverse().find((event) => event.type === 'run.usage')?.data;
  const context = typeof latestUsage?.context_tokens === 'number' && typeof latestUsage?.context_limit === 'number' && latestUsage.context_limit > 0
    ? `${Math.round(latestUsage.context_tokens / latestUsage.context_limit * 100)}%（${latestUsage.context_tokens} / ${latestUsage.context_limit}）` : '—';
  const breakdown = latestUsage?.context_breakdown as { categories?: Array<{ id: string; label: string; tokens: number }>; context_max?: number; context_used?: number; byte_attribution?: Record<string, unknown> } | undefined;
  const sourceManifest = [...(run?.events ?? [])].filter((event) => event.type === 'run.context.sources').flatMap((event) =>
    Array.isArray(event.data.sources) ? event.data.sources : []);
  const toolReadSources = [...(run?.events ?? [])].flatMap((event) => {
    if (event.type !== 'tool.started' && event.type !== 'tool.completed') return [];
    const data = event.data as Record<string, unknown>;
    const name = String(data.name ?? '').toLowerCase();
    if (!/(read|file|grep|glob|search)/.test(name)) return [];
    const args = (data.arguments ?? data.input) as Record<string, unknown> | undefined;
    const path = args?.path ?? args?.file_path ?? args?.file ?? args?.directory;
    return typeof path === 'string' && path.trim() ? [{ kind: 'tool_read', path, loaded: true }] : [];
  });
  const contextSources = [...sourceManifest, ...toolReadSources];
  const tokenLimit = typeof latestUsage?.context_limit === 'number' ? latestUsage.context_limit : 0;
  const tokenUsed = typeof latestUsage?.context_tokens === 'number' ? latestUsage.context_tokens : 0;
  const contextPercent = tokenLimit ? Math.min(100, Math.round(tokenUsed / tokenLimit * 100)) : 0;
  // The kernel decides when to compact, so the panel reports its watermarks
  // rather than a percentage someone guessed here. Before the first warning
  // event there is nothing to show, and showing nothing is correct.
  const watermark = [...(run?.events ?? [])].reverse().find((event) => event.type === 'run.context.warning')?.data as
    { warning_tokens?: number; auto_compact_tokens?: number; blocking_tokens?: number } | undefined;
  const pressure = tokenLimit > 0 && tokenUsed > 0
    ? (watermark?.blocking_tokens && tokenUsed >= watermark.blocking_tokens ? 'critical'
      : watermark?.auto_compact_tokens && tokenUsed >= watermark.auto_compact_tokens ? 'tight'
      : watermark?.warning_tokens && tokenUsed >= watermark.warning_tokens ? 'filling' : 'roomy')
    : null;
  const [gitRefresh, setGitRefresh] = useState(0);
  const refreshGit = () => { setGitRefresh((current) => current + 1); onWorktreeChanged(); };
  const gitRefreshKey = `${run?.id}:${run?.status}:${worktree?.branch}:${gitRefresh}`;

  // minmax(0,1fr): long unbroken paths must truncate, not widen the column past the panel.
  return <div className="grid grid-cols-[minmax(0,1fr)] gap-5 text-[13px]">
    <dl className="m-0 grid grid-cols-[minmax(0,1fr)] gap-2.5">
      {[['任务', conversationTitle ?? '未选择'], ['模型', modelName], ['状态', run ? RUN_LABEL[run.status] ?? run.status : '空闲'], ['上下文占用', context], ['可用工具', `${tools.length} 个`]].map(([label, value]) =>
        <div key={label} className="flex justify-between gap-4"><dt className="shrink-0 text-fg-3">{label}</dt><dd className="m-0 min-w-0 truncate text-right tabular-nums text-fg" title={value}>{value}</dd></div>)}
    </dl>
    {breakdown?.categories && <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold text-fg-2">{t(`上下文构成`)}</h3>
      <div className="mb-2 flex h-3 overflow-hidden rounded-full bg-sunken" role="img" aria-label={t(`上下文使用 ${contextPercent}%`)}>
        {breakdown.categories.map((item) => <i key={item.id} aria-hidden="true" title={`${item.label} ${item.tokens.toLocaleString()} tokens`}
          className="block h-full" style={{ width: `${tokenLimit ? Math.min(100, item.tokens / tokenLimit * 100) : 0}%`, background: CONTEXT_COLORS[item.id] ?? 'var(--brand)' }} />)}
      </div>
      <p className="m-0 mb-2 text-[11.5px] tabular-nums text-fg-3">{t(`
 已用 ${contextPercent}% · 剩余 ${Math.max(0, tokenLimit - tokenUsed).toLocaleString()} tokens
 ${watermark?.auto_compact_tokens
 ? t(` · 到 ${watermark.auto_compact_tokens.toLocaleString()} tokens 时自动压缩`)
 : t(" · 还没到压缩水位")}
 ${pressure === 'critical' ? t(" · 已到硬上限，再压缩不动这一轮就会失败") : ''}
 `)}</p>
      <div className="grid gap-1.5">
        {breakdown.categories.map((item) => <div key={item.id} className="flex justify-between gap-3 text-[12.5px]">
          <span className="text-fg-3">{item.label}</span><span className="tabular-nums text-fg-2">{item.tokens.toLocaleString()} tokens</span>
        </div>)}
        {typeof breakdown.context_max === 'number' && <div className="mt-1 flex justify-between border-t border-line pt-1.5 text-[12.5px]">
          <span className="text-fg-3">{t(`剩余额度`)}</span><span className="tabular-nums text-fg-2">{Math.max(0, breakdown.context_max - (breakdown.context_used ?? 0)).toLocaleString()} tokens</span>
        </div>}
      </div>
    </section>}
    {contextSources.length > 0 && <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold text-fg-2">{t(`本轮提示词来源`)}</h3>
      <ul className="m-0 grid max-h-48 gap-1 scroll-contain overflow-auto pl-4 text-[12px] text-fg-3">
        {contextSources.map((item, index) => {
          const source = item as Record<string, unknown>;
          return <li key={`${String(source.kind)}-${String(source.path ?? source.id ?? index)}`} className="[overflow-wrap:anywhere]">
            <b className="font-medium text-fg-2">{String(source.kind || 'source')}</b> · <span translate="no">{String(source.path || source.name || source.id || '')}</span>
            {typeof source.bytes === 'number' ? ` · ${source.bytes.toLocaleString()} bytes` : ''}
          </li>;
        })}
      </ul>
      {breakdown?.byte_attribution && <p className="m-0 mt-2 border-t border-line pt-2 text-[11.5px] tabular-nums text-fg-3">{t(`
 系统提示 ${Number(breakdown.byte_attribution.system_prompt ?? 0).toLocaleString()} bytes / 约 ${Number(breakdown.byte_attribution.system_prompt_tokens_estimated ?? 0).toLocaleString()} tokens；工具 schema ${Number(breakdown.byte_attribution.tool_schema ?? 0).toLocaleString()} bytes / 约 ${Number(breakdown.byte_attribution.tool_schema_tokens_estimated ?? 0).toLocaleString()} tokens。
 `)}</p>}
    </section>}
    <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold text-fg-2">{t(`工作目录`)}</h3>
      <button type="button" onClick={onChooseWorkspace} title={workspace ?? undefined} className="pressable flex w-full items-center gap-2 rounded-xl bg-sunken px-3 py-2.5 text-left text-fg-2 hover:text-fg">
        <FolderOpen size={15} aria-hidden="true" className="shrink-0 text-brand" /><span className="min-w-0 truncate">{workspace ?? t("没有指定，点这里选择")}</span>
      </button>
      {rules && <p className="m-0 mt-2 text-[12px] leading-[1.6] text-fg-3">
        {rules.length ? <>{t("会读取的规则文件：")}{rules.map((file) => shortPath(file.path)).join('、')}</> : t("这个目录里没有 AGENTS.md、CLAUDE.md 或 .atlas/rules.md。")}
      </p>}
    </section>
    {connected && (worktree?.path ?? workspace) && !String(worktree?.path ?? workspace).startsWith('ssh://') && <PullRequestSection root={String(worktree?.path ?? workspace)}
      refreshKey={gitRefreshKey} onOpenUrl={onPreview} onAsk={onAsk} />}
    {connected && (worktree?.path ?? workspace) && <GitWorkspacePanel root={String(worktree?.path ?? workspace)}
      conversationId={conversationId} refreshKey={gitRefreshKey} onChanged={refreshGit} onToast={onToast} />}
    {connected && (worktree?.path ?? workspace) && !String(worktree?.path ?? workspace).startsWith('ssh://') && <LspDiagnosticsPanel workspace={String(worktree?.path ?? workspace)} />}
    {worktree && <WorktreeSection conversationId={conversationId} worktree={worktree} onChanged={onWorktreeChanged} onToast={onToast} refreshKey={`${run?.id}:${run?.status}`} />}
    <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold text-fg-2">{t(`这次任务用到的技能`)}</h3>
      <p className="m-0 text-fg-2">{activeSkills.join('、') || t("没有指定，Atlas 会自己判断。")}</p>
    </section>
    {skills.length > 0 && <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold tabular-nums text-fg-2">{t(`已安装技能 ${skills.length}`)}</h3>
      <div className="grid gap-2">{skills.map((skill) => <div key={skill.name} className="rounded-xl bg-sunken px-3 py-2.5">
        <b className="[overflow-wrap:anywhere] text-[13px] font-medium text-fg" translate="no">{skill.name}</b><p className="m-0 mt-0.5 line-clamp-2 text-[12px] leading-[1.55] text-fg-3">{skill.description}</p>
      </div>)}</div>
    </section>}
    {capabilities.length > 0 && <section>
      <h3 className="m-0 mb-2 text-[12.5px] font-semibold tabular-nums text-fg-2">{t(`扩展能力 ${capabilities.length}`)}</h3>
      <div className="flex flex-wrap gap-1.5">{capabilities.map((capability) => <span key={capability.name} title={capability.description} className="rounded-md bg-sunken px-2 py-0.5 text-[12px] text-fg-2">{capability.name}</span>)}</div>
    </section>}
  </div>;
}

/** A conversation working in its own git worktree: see how far it has drifted, merge it back or drop it. */
function WorktreeSection({ conversationId, worktree, onChanged, onToast, refreshKey }: {
  conversationId: string; worktree: { path: string; branch: string; base: string }; onChanged: () => void; onToast: (text: string) => void; refreshKey: string;
}) {
  const [info, setInfo] = useState<WorktreeInfo | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [confirm, setConfirm] = useState<'' | 'remove' | 'force'>('');
  useEffect(() => {
    let stale = false;
    backend.getWorktree(conversationId).then((result) => { if (!stale) setInfo(result); }).catch(() => { if (!stale) setInfo(null); });
    return () => { stale = true; };
  }, [conversationId, refreshKey]);
  const act = async (task: () => Promise<unknown>, done: string) => {
    setBusy(true); setError('');
    try { await task(); onToast(done); onChanged(); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); setConfirm(''); }
  };
  const changed = Array.isArray(info?.changed_files) ? info!.changed_files.length : info?.changed_files ?? 0;
  return <section>
    <h3 className="m-0 mb-2 flex items-center gap-1.5 text-[12.5px] font-semibold text-fg-2"><GitBranch size={13} aria-hidden="true" className="shrink-0" />{t("独立分支")}</h3>
    <div className="min-w-0 rounded-xl bg-sunken px-3 py-2.5 text-[12.5px] text-fg-2">
      <p className="m-0 [overflow-wrap:anywhere]"><code className="font-mono text-fg" translate="no">{worktree.branch}</code> {t("基于")} <code className="font-mono" translate="no">{worktree.base}</code></p>
      {info && <p className="m-0 mt-1 tabular-nums text-fg-3">{t(`领先 ${info.ahead} 个提交、落后 ${info.behind} 个${info.dirty ? `，有 ${changed} 个未提交的改动` : ''}`)}</p>}
      <p className="m-0 mt-1 truncate text-[11.5px] text-fg-3" title={worktree.path}>{worktree.path}</p>
    </div>
    {error && <p role="alert" className="m-0 mt-2 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger">{error}</p>}
    <div className="mt-2 flex flex-wrap gap-1.5">
      <button type="button" disabled={busy} onClick={() => void act(() => backend.mergeWorktree(conversationId, 'squash'), `已把 ${worktree.branch} 压成一个提交合并到 ${worktree.base}`)}
        className="pressable inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50 disabled:hover:bg-transparent"><GitMerge size={13} aria-hidden="true" />{t("压缩合并")}</button>
      <button type="button" disabled={busy} onClick={() => void act(() => backend.mergeWorktree(conversationId, 'merge'), `已合并到 ${worktree.base}`)}
        className="pressable inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50 disabled:hover:bg-transparent"><GitMerge size={13} aria-hidden="true" />{t("普通合并")}</button>
      <button type="button" disabled={busy} onClick={() => {
        if (!confirm) { setConfirm(info?.dirty ? 'force' : 'remove'); return; }
        void act(() => backend.removeWorktree(conversationId, { force: confirm === 'force' }), '已删除独立分支和它的目录');
      }} className={cn('pressable inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[12.5px] disabled:opacity-50 disabled:hover:bg-transparent', confirm ? 'bg-danger-soft text-danger' : 'text-fg-3 hover:bg-hover hover:text-danger')}>
        <Trash2 size={13} aria-hidden="true" />{confirm === 'force' ? t("有未提交改动，确认丢弃并删除") : confirm ? t("确认删除") : t("删除")}</button>
    </div>
  </section>;
}

const PREVIEWABLE = /\.(html?|pdf|svg|png|jpe?g|gif|webp)$/i;

/** Preview an artifact in the browser panel (when it lives in the working directory) or open it with its default app. */
function ArtifactActions({ path, root, onPreview }: { path: string; root: string; onPreview: (url: string) => void }) {
  const absolute = /^([a-zA-Z]:[\\/]|\\\\|\/)/.test(path);
  const base = root.replace(/[\\/]+$/, '');
  const normalizedPath = path.replace(/\\/g, '/');
  const normalizedBase = base.replace(/\\/g, '/').replace(/\/$/, '');
  const inside = !absolute || normalizedPath.toLowerCase() === normalizedBase.toLowerCase()
    || normalizedPath.toLowerCase().startsWith(`${normalizedBase.toLowerCase()}/`);
  const relative = absolute ? normalizedPath.slice(normalizedBase.length).replace(/^\/+/, '') : normalizedPath.replace(/^\.\//, '');
  const full = absolute ? path : `${base}\\${path}`;
  const safeRelative = Boolean(base && relative && !relative.split('/').some((part) => !part || part === '..') && inside);
  const [downloadError, setDownloadError] = useState('');
  const [downloading, setDownloading] = useState(false);
  const download = async () => {
    if (!safeRelative) return;
    setDownloading(true); setDownloadError('');
    try {
      const response = await fetch(backend.rawFileUrl(base, relative));
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const objectUrl = URL.createObjectURL(await response.blob());
      const anchor = document.createElement('a');
      anchor.href = objectUrl;
      anchor.download = relative.split('/').at(-1) || 'artifact';
      anchor.rel = 'noopener';
      document.body.append(anchor); anchor.click(); anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000);
    } catch (error) {
      setDownloadError(`下载失败：${error instanceof Error ? error.message : String(error)}`);
    } finally { setDownloading(false); }
  };
  return <div className="flex flex-wrap gap-2">
    {safeRelative && <button type="button" onClick={() => window.dispatchEvent(new CustomEvent('atlas:open-file-preview', { detail: { path: relative } }))} className="pressable rounded-lg px-2 py-1 text-[12.5px] text-brand hover:bg-hover">{t(`在任务面板预览`)}</button>}
    {PREVIEWABLE.test(path) && safeRelative && <button type="button" onClick={() => onPreview(backend.rawFileUrl(base, relative))} className="pressable rounded-lg px-2 py-1 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg">{t(`在浏览器预览`)}</button>}
    {safeRelative && <button type="button" disabled={downloading} onClick={() => void download()} className="pressable inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-50 disabled:hover:bg-transparent"><Download size={13} aria-hidden="true" />{downloading ? t("下载中…") : t("下载")}</button>}
    {window.atlasDesktop?.openPath && (absolute || base) && <button type="button" onClick={() => void window.atlasDesktop!.openPath(full)} className="pressable rounded-lg px-2 py-1 text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg">{t(`用默认程序打开`)}</button>}
    {downloadError && <span role="alert" className="self-center text-[11px] text-danger">{downloadError}</span>}
  </div>;
}
