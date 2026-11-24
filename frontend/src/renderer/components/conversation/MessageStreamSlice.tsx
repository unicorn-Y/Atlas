import { useCallback, useMemo, useRef, useSyncExternalStore, type ReactNode } from 'react';
import type { AgentEvent, AgentRunStatus } from '../../../types/runtime';
import type { InspectorTab } from '../../shell/Inspector';
import { useAtlasStore } from '../../store/useAtlasStore';
import type { TimelineRowContext } from '../ConversationActivity';
import { createIncrementalTimeline, type TimelineItem } from '../timeline';
import { ConversationNodeRenderer } from './ConversationNodeRenderer';
import { conversationNodeRevision, subscribeConversationNodes } from './nodeRegistry';

const TERMINAL = new Set<AgentRunStatus>(['completed', 'failed', 'cancelled']);
const NO_EVENTS: AgentEvent[] = [];
const NO_ITEMS: TimelineItem[] = [];
const noopSetTab = (_tab: InspectorTab): void => undefined;

export interface MessageStreamSliceProps {
  /**
   * 只订阅这一个运行的 runId：切片按 runId 选择器订阅 store，其他运行的高频流式事件
   * 不会让这棵树重渲染；同一个 run 的事件也只增量喂给时间线 reducer。
   */
  runId: string;
  username: string;
  setTab?: (tab: InspectorTab) => void;
  /** X2 交接卡「在浏览器面板打开」时由宿主打开浏览器面板并带上网址。 */
  onOpenBrowser?: (url: string) => void;
  /** run 不存在时的内容；默认 null。 */
  fallback?: ReactNode;
  className?: string;
}

/**
 * Keyed 消息流切片：精准订阅单个 runId + 增量 timeline 投影 + 按 item.id keyed 渲染。
 *
 * 与 ConversationActivity 的差别只在数据来源与订阅粒度；排版/上下文语义保持一致
 * （user 消息重置一回合，回合内第一条非 user 行 firstInTurn=true，最后一条 last=true）。
 */
export function MessageStreamSlice({
  runId, username, setTab, onOpenBrowser, fallback = null, className,
}: MessageStreamSliceProps) {
  const selectRun = useCallback((state: ReturnType<typeof useAtlasStore.getState>) =>
    state.runs.find((run) => run.id === runId), [runId]);
  const run = useAtlasStore(selectRun);
  // TimelineRow 需要响应式 answers/profiles；动作函数来自当前 state。
  const answers = useAtlasStore((state) => state.answers);
  const profiles = useAtlasStore((state) => state.profiles);
  // 扩展渲染器可能在切片挂载后才注册；版本号变化时重新解析 kind。
  useSyncExternalStore(subscribeConversationNodes, conversationNodeRevision, conversationNodeRevision);

  const projectionRef = useRef<{ runId: string; projection: ReturnType<typeof createIncrementalTimeline> } | null>(null);
  if (projectionRef.current?.runId !== runId) projectionRef.current = { runId, projection: createIncrementalTimeline() };
  const items = run ? projectionRef.current.projection.project(run.events) : NO_ITEMS;

  const eventsRef = useRef<AgentEvent[]>(NO_EVENTS);
  eventsRef.current = run?.events ?? NO_EVENTS;
  const busy = Boolean(run && !TERMINAL.has(run.status) && run.status !== 'paused');
  const store = useMemo(() => ({ ...useAtlasStore.getState(), answers, profiles }), [answers, profiles]);
  const context = useMemo<TimelineRowContext>(() => ({
    // 事件数组逐帧变化会让每一行都重渲染；用 getter 读取最新值，行只在自身 item 变化时重渲染。
    get events() { return eventsRef.current; },
    store,
    username,
    setTab: setTab ?? noopSetTab,
    busy,
    onOpenBrowser,
  }), [busy, store, username, setTab, onOpenBrowser]);

  if (!run) return <>{fallback}</>;

  let headed = false;
  return <div className={className} data-run-id={runId}>{items.map((item, index) => {
    if (item.kind === 'user') headed = false;
    const firstInTurn = item.kind !== 'user' && !headed;
    if (item.kind !== 'user') headed = true;
    return <ConversationNodeRenderer key={item.id} item={item} context={context} firstInTurn={firstInTurn} last={index === items.length - 1} />;
  })}</div>;
}

export default MessageStreamSlice;