import { t } from '../../services/i18n';
import { useEffect, useId, useMemo, useState, useSyncExternalStore, type ReactElement } from 'react';
import { Activity, Clock3, Filter, Gauge, ListTree } from 'lucide-react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import type { StatsSnapshot } from '../stats';
import { DASH, formatMs, formatTokens } from '../stats';
import { boundedRows, type DataViewPageState, type SnapshotSource } from '../../services/uiDataView';
import SessionHistoryPanel from '../../services/uiDataView/SessionHistoryPanel';
import { cn } from '../../ui/cn';
import {
  DETAIL_LIMIT, buildSessionTimeline, filterSessionTimeline, safeJson,
  sessionTypeSuggestions, summarizeSession, type SessionInspectorSummary, type SessionTimelineRow,
} from './sessionInspector';

const DEFAULT_TIMELINE_PAGE = 60;
const MIN_TIMELINE_PAGE = 20;

export interface SessionInspectorPanelProps {
  conversationId: string;
  source: SnapshotSource<readonly ConversationMessage[]>;
  pager: DataViewPageState;
  loadOlder: () => Promise<void>;
  events: readonly AgentEvent[];
  stats: StatsSnapshot;
  username?: string;
  /** Controlled confirmed type fragment; omit to let the panel own it. */
  typeFilter?: string;
  onTypeFilterChange?: (query: string) => void;
  selectedId?: string;
  onSelect?: (row: SessionTimelineRow) => void;
  /** Maximum timeline rows rendered before the next page. */
  pageSize?: number;
}

type InspectorView = 'timeline' | 'history';

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }): ReactElement {
  return <div className="grid gap-0.5 rounded-xl bg-sunken px-3 py-2" title={hint}>
    <span className="text-[10.5px] text-fg-3">{label}</span>
    <b className="text-[13.5px] font-semibold tabular-nums text-heading">{value}</b>
  </div>;
}

function summaryFacts(summary: SessionInspectorSummary): Array<{ label: string; value: string; hint?: string }> {
  return [
    { label: t("轮次 / 步骤"), value: `${summary.turns} / ${summary.steps}`, hint: t("已载入的会话轮次与当前运行的步骤数") },
    { label: t("消息 / 事件"), value: `${summary.messages} / ${summary.events}`, hint: t("已载入的历史消息与当前运行事件") },
    { label: t("工具调用"), value: String(summary.toolCalls), hint: summary.failures > 0 ? t(`其中 ${summary.failures} 个工具调用报错`) : t("当前运行的工具调用总数") },
    { label: t("输出 tokens"), value: formatTokens(summary.outputTokens), hint: t("统计中被记录的输出 token") },
    { label: t("上下文 tokens"), value: formatTokens(summary.contextTokens), hint: t("最近一次记录的上下文占用") },
    { label: t("缓存读 / 写"), value: `${formatTokens(summary.cacheReadTokens)} / ${formatTokens(summary.cacheWriteTokens)}`, hint: t("缓存命中的输入 token 与写入 token") },
    { label: t("墙钟耗时"), value: formatMs(summary.wallMs), hint: t("各轮实际耗时之和") },
    { label: t("工具耗时"), value: formatMs(summary.toolWallMs), hint: t("工具调用的并行墙钟并集") },
  ];
}

/**
 * Session Inspector body: bounded transcript/event timeline with type filtering,
 * a compact usage/latency summary, and the paginated history panel. All inputs
 * are already-loaded renderer props; the panel never fetches or subscribes to
 * runtime events itself (only the transcript source for the history view).
 */
export default function SessionInspectorPanel({
  conversationId, source, pager, loadOlder, events, stats, username = '',
  typeFilter, onTypeFilterChange, selectedId, onSelect, pageSize,
}: SessionInspectorPanelProps) {
  const size = Number.isFinite(pageSize) ? Math.max(MIN_TIMELINE_PAGE, Math.floor(pageSize as number)) : DEFAULT_TIMELINE_PAGE;
  const [view, setView] = useState<InspectorView>('timeline');
  const [internalFilter, setInternalFilter] = useState('');
  const [internalSelected, setInternalSelected] = useState('');
  const [visibleLimit, setVisibleLimit] = useState(size);
  const rawListId = useId();
  // React ids contain colons; `input[list]` resolves to a CSS selector in some
  // DOM implementations, so keep the datalist id selector-safe.
  const listId = `${rawListId.replace(/[^A-Za-z0-9_-]/g, '')}-types`;

  const messages = useSyncExternalStore(source.subscribe, source.getSnapshot, source.getSnapshot);
  const rows = useMemo(() => buildSessionTimeline(messages, events), [events, messages]);
  const summary = useMemo(() => summarizeSession(stats, messages, events), [events, messages, stats]);
  const query = typeFilter ?? internalFilter;
  const selected = selectedId ?? internalSelected;
  const filtered = useMemo(() => filterSessionTimeline(rows, query), [query, rows]);
  const windowed = boundedRows(filtered.rows, visibleLimit);
  const suggestions = useMemo(() => sessionTypeSuggestions(rows), [rows]);

  useEffect(() => { setVisibleLimit(size); }, [query, size, conversationId]);

  const changeQuery = (value: string) => {
    if (typeFilter === undefined) setInternalFilter(value);
    onTypeFilterChange?.(value);
  };
  const choose = (row: SessionTimelineRow) => {
    if (selectedId === undefined) setInternalSelected(row.key);
    onSelect?.(row);
  };
  const selectedRow = useMemo(
    () => rows.find((row) => row.key === selected) ?? null,
    [rows, selected],
  );
  const detail = useMemo(() => {
    if (!selectedRow) return null;
    if (selectedRow.event) {
      const body = safeJson(selectedRow.event.data);
      return { title: selectedRow.event.type, body, truncated: body.length > DETAIL_LIMIT };
    }
    const content = selectedRow.message?.content;
    const body = typeof content === 'string' ? content : safeJson(content);
    return { title: `${selectedRow.message?.role ?? t("消息")} · ${selectedRow.type}`, body, truncated: body.length > DETAIL_LIMIT };
  }, [selectedRow]);

  const facts = summaryFacts(summary);
  const hasData = rows.length > 0;

  return <section aria-label={t("会话检查器")} data-session-inspector="" className="grid min-h-0 gap-3">
    <div className="flex flex-wrap items-center gap-1 rounded-xl bg-sunken p-1" role="tablist" aria-label={t("会话检查视图")}>
      <button type="button" role="tab" aria-selected={view === 'timeline'} onClick={() => setView('timeline')}
        className={cn('pressable inline-flex min-h-7 items-center gap-1.5 rounded-lg px-2.5 text-[11.5px]', view === 'timeline' ? 'bg-card font-semibold text-heading shadow-[inset_0_0_0_1px_var(--line)]' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
        <ListTree size={13} aria-hidden="true" />{t("会话轨迹")}
      </button>
      <button type="button" role="tab" aria-selected={view === 'history'} onClick={() => setView('history')}
        className={cn('pressable inline-flex min-h-7 items-center gap-1.5 rounded-lg px-2.5 text-[11.5px]', view === 'history' ? 'bg-card font-semibold text-heading shadow-[inset_0_0_0_1px_var(--line)]' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
        <Activity size={13} aria-hidden="true" />{t("历史消息")}
      </button>
      <span className="ml-auto pr-1 text-[10.5px] tabular-nums text-fg-3" aria-live="polite">
        {t(`${rows.length} 条记录 · 匹配 ${filtered.matches.size} 条`)}
      </span>
    </div>

    <div className="grid grid-cols-2 gap-1.5 @min-[520px]:grid-cols-4" aria-label={t("会话用量与耗时")}>
      {facts.map((fact) => <Stat key={fact.label} {...fact} />)}
    </div>

    {view === 'timeline' ? <div className="grid min-h-0 gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex min-w-0 flex-1 items-center gap-1.5 text-[11.5px] text-fg-3">
          <Filter size={13} aria-hidden="true" className="shrink-0" />
          <span className="shrink-0">{t(`事件类型`)}</span>
          <input aria-label={t("按事件类型筛选")} type="search" list={listId} value={query} onChange={(event) => changeQuery(event.target.value)}
            placeholder={t("例如 tool 或 run.started")} className="min-w-0 flex-1 rounded-lg border border-line bg-card px-2 py-1 text-[12px] text-fg placeholder:text-fg-3" />
        </label>
        <datalist id={listId}>{suggestions.map((type) => <option key={type} value={type} />)}</datalist>
        {query !== '' && <button type="button" onClick={() => changeQuery('')}
          className="rounded-lg border border-line px-2 py-1 text-[11px] text-fg-2 hover:bg-hover hover:text-fg">{t("清除筛选")}</button>}
        <span className="inline-flex items-center gap-1 text-[10.5px] tabular-nums text-fg-3"><Clock3 size={12} aria-hidden="true" />{formatMs(summary.wallMs)}</span>
      </div>

      <ol className="grid min-h-0 list-none gap-1 overflow-y-auto p-0" aria-label={t("会话轨迹时间线")}
        data-session-timeline="" data-session-timeline-total={filtered.rows.length}>
        {windowed.rows.map((row) => <li key={row.key} data-session-row={row.type} data-row-kind={row.kind} data-row-match={filtered.matches.has(row.key) ? 'true' : 'context'}
          style={{ marginInlineStart: `${Math.min(row.depth, 8) * 14}px` }}>
          <button type="button" aria-pressed={selected === row.key} onClick={() => choose(row)}
            className={cn('grid w-full min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-hover', selected === row.key && 'bg-selected', !filtered.matches.has(row.key) && 'opacity-65')}>
            <span className={cn('mt-1.5 size-1.5 shrink-0 rounded-full', row.kind === 'message' ? 'bg-brand' : 'bg-fg-3')} aria-hidden="true" />
            <span className="min-w-0">
              <b className="block truncate text-[11.5px] font-medium text-fg" title={row.label}>{row.label}</b>
              <small className="block truncate text-[10.5px] text-fg-3" title={row.preview}>{row.preview || t("（无摘要）")}</small>
            </span>
            <time className="whitespace-nowrap text-[10px] tabular-nums text-fg-3" dateTime={row.timestamp || undefined}>{clockOf(row.timestamp)}</time>
          </button>
        </li>)}
        {windowed.hidden > 0 && <li className="px-2 py-1.5">
          <button type="button" aria-label={t(`显示更多轨迹（还有 ${windowed.hidden} 条）`)} onClick={() => setVisibleLimit((current) => current + size)}
            className="pressable rounded-lg border border-line px-2.5 py-1 text-[11px] text-fg-2 hover:bg-hover hover:text-fg">
            {t(`显示更多（还有 ${windowed.hidden} 条）`)}
          </button>
        </li>}
        {!hasData && <li className="px-2 py-6 text-center text-[12px] text-fg-3">{t(`还没有可检查的会话数据；发出一个任务后，事件与用量会出现在这里。`)}</li>}
        {hasData && filtered.rows.length === 0 && <li className="grid justify-items-center gap-1 px-2 py-6 text-center text-[12px] text-fg-3">
          <span>{t(`没有匹配的事件类型。`)}</span>
          <button type="button" onClick={() => changeQuery('')} className="rounded-lg border border-line px-2.5 py-1 text-[11px] text-fg-2 hover:bg-hover hover:text-fg">{t(`清除筛选`)}</button>
        </li>}
      </ol>

      {detail && <div className="rounded-xl bg-code p-2.5" data-session-detail="">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1 text-[10.5px] font-medium text-fg-2"><Gauge size={12} aria-hidden="true" />{detail.title}</span>
          <span className="text-[10px] tabular-nums text-fg-3">{clockOf(selectedRow?.timestamp ?? '')}</span>
        </div>
        <pre className="m-0 max-h-56 overflow-auto whitespace-pre-wrap break-words text-[11px] leading-[1.55] text-fg-2">{detail.body.slice(0, DETAIL_LIMIT)}{detail.truncated ? t("\n…（已截断）") : ''}</pre>
      </div>}
    </div> : <div className="min-h-0 overflow-y-auto">
      <SessionHistoryPanel source={source} pager={pager} loadOlder={loadOlder} username={username} pageSize={80} typeFilter={query} onTypeFilterChange={changeQuery} />
    </div>}
  </section>;
}

function clockOf(timestamp: string): string {
  if (timestamp === '') return DASH;
  const parsed = new Date(timestamp);
  return Number.isNaN(parsed.getTime()) ? timestamp : parsed.toLocaleTimeString();
}