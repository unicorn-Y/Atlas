import { t } from '../i18n';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import ConversationMessageView from '../../components/ConversationMessage';
import {
  boundedRows, createSessionDataView, DataViewTypeFilter, ProjectedSnapshot,
  type DataViewPageState, type SnapshotSource,
} from './index';

export type SessionHistoryRoleFilter = 'all' | 'user' | 'assistant' | 'system';

const DEFAULT_PAGE_SIZE = 100;
const MIN_PAGE_SIZE = 20;

export interface SessionHistoryPanelProps {
  source: SnapshotSource<readonly ConversationMessage[]>;
  pager: DataViewPageState;
  loadOlder: () => Promise<void>;
  username: string;
  onRoleFilterChange?: (role: SessionHistoryRoleFilter) => void;
  /** Initial filter for the uncontrolled role selector. */
  initialRoleFilter?: SessionHistoryRoleFilter;
  /** Controlled role filter; omit to let the panel own it. */
  roleFilter?: SessionHistoryRoleFilter;
  /** Controlled type fragment; omit to let the panel own it. */
  typeFilter?: string;
  onTypeFilterChange?: (query: string) => void;
  /** Controlled selected message id; omit to let the panel own it. */
  selectedId?: string;
  onSelect?: (message: ConversationMessage) => void;
  /** Maximum rows rendered at once; the rest stay one click away. */
  pageSize?: number;
}

function metadataType(message: ConversationMessage): string | undefined {
  const value = message.type ?? message.kind ?? message.event_type;
  return typeof value === 'string' ? value : undefined;
}

function parentId(message: ConversationMessage): string | undefined {
  const value = message.parent_id ?? message.parentId;
  return typeof value === 'string' ? value : undefined;
}

function pageSizeOf(value: number | undefined): number {
  return Number.isFinite(value) ? Math.max(MIN_PAGE_SIZE, Math.floor(value as number)) : DEFAULT_PAGE_SIZE;
}

/**
 * Read-only history projection over the host's messages and pager.
 *
 * Rendering is bounded: filters run over the loaded window, but only the head of
 * the result is mounted, so a 10k-message session cannot create a 10k-row DOM.
 * Role, type, and selection accept controlled props; the panel keeps internal
 * state only when the host leaves a prop undefined.
 */
export default function SessionHistoryPanel({
  source, pager, loadOlder, username, initialRoleFilter = 'all', onRoleFilterChange,
  roleFilter, typeFilter, onTypeFilterChange, selectedId, onSelect, pageSize,
}: SessionHistoryPanelProps) {
  const size = pageSizeOf(pageSize);
  const [internalFilter, setInternalFilter] = useState('');
  const [internalRole, setInternalRole] = useState<SessionHistoryRoleFilter>(initialRoleFilter);
  const [internalSelected, setInternalSelected] = useState('');
  const [visibleLimit, setVisibleLimit] = useState(size);
  const [loadError, setLoadError] = useState('');
  const [view, setView] = useState<ReturnType<typeof createSessionDataView<readonly ConversationMessage[]>> | null>(null);
  const pagerRef = useRef({ pager, loadOlder });
  pagerRef.current = { pager, loadOlder };

  const query = typeFilter ?? internalFilter;
  const role = roleFilter ?? internalRole;
  const selected = selectedId ?? internalSelected;

  useEffect(() => {
    const active = createSessionDataView({
      source,
      state: () => pagerRef.current.pager,
      loadOlder: () => pagerRef.current.loadOlder(),
      onError: (error: unknown) => setLoadError(error instanceof Error ? error.message : String(error)),
    });
    setView(active);
    return () => active.close();
  }, [source]);

  // A filter, page-size, or source change starts a fresh bounded window.
  useEffect(() => { setVisibleLimit(size); }, [query, role, size, source]);

  const projected = useMemo(() => new ProjectedSnapshot(view?.source ?? {
    getSnapshot: source.getSnapshot,
    subscribe: () => () => undefined,
  }, (messages) => messages.map((message) => {
    const parent = parentId(message);
    return { key: message.id, parent, depth: parent ? 1 : 0, message };
  })), [source, view]);
  const rows = useSyncExternalStore(projected.subscribe, projected.getSnapshot, projected.getSnapshot);
  const byKey = useMemo(() => new Map((rows ?? []).map((row) => [row.key, row.message])), [rows]);
  const result = useMemo(() => new DataViewTypeFilter(query).apply(rows ?? [], (key) => {
    const message = byKey.get(key);
    if (!message) return undefined;
    const type = metadataType(message);
    return type ? `${message.role} ${type}` : message.role;
  }), [byKey, query, rows]);
  const filtered = useMemo(
    () => result.rows.filter((row) => role === 'all' || row.message.role === role),
    [result.rows, role],
  );
  const windowed = boundedRows(filtered, visibleLimit);
  const total = rows?.length ?? 0;

  const changeRole = (value: SessionHistoryRoleFilter) => {
    if (roleFilter === undefined) setInternalRole(value);
    onRoleFilterChange?.(value);
  };
  const changeQuery = (value: string) => {
    if (typeFilter === undefined) setInternalFilter(value);
    onTypeFilterChange?.(value);
  };
  const choose = (message: ConversationMessage) => {
    if (selectedId === undefined) setInternalSelected(message.id);
    onSelect?.(message);
  };
  const requestOlder = async () => {
    setLoadError('');
    const status = await view?.loadOlder();
    if (status === 'grew') setLoadError('');
  };

  return <section aria-label={t("会话历史")} className="grid min-h-0 gap-3">
    <div className="flex flex-wrap items-center gap-2">
      <label className="text-xs text-fg-3">{t("角色")}
        <select aria-label={t("按角色筛选")} value={role} onChange={event => changeRole(event.target.value as SessionHistoryRoleFilter)} className="ml-2 rounded-md border border-line bg-card px-2 py-1 text-fg">
          <option value="all">{t(`全部`)}</option><option value="user">{t(`用户`)}</option><option value="assistant">{t(`助手`)}</option><option value="system">{t(`系统`)}</option>
        </select>
      </label>
      <label className="text-xs text-fg-3">{t("类型")}
        <input aria-label={t("按类型筛选")} type="search" value={query} onChange={event => changeQuery(event.target.value)} placeholder={t("输入消息类型")} className="ml-2 rounded-md border border-line bg-card px-2 py-1 text-fg" />
      </label>
      <span className="ml-auto text-[11px] tabular-nums text-fg-3" data-history-counts="">
        {t(`显示 ${windowed.rows.length} / ${filtered.length} · 已载入 ${total}`)}
      </span>
    </div>

    {(pager.hasMore || loadError) && <button type="button" aria-label={t("查看更早")} disabled={pager.loadingOlder} onClick={() => { void requestOlder(); }} className="justify-self-center rounded-lg border border-line px-3 py-1.5 text-xs text-fg disabled:opacity-50">
      {pager.loadingOlder ? t("正在加载…") : t("查看更早")}
    </button>}

    {loadError && <div role="alert" className="grid gap-1 rounded-lg bg-danger-soft px-3 py-2 text-[11.5px] text-danger">
      <span>{t(`更早的历史加载失败：${loadError}`)}</span>
      <button type="button" onClick={() => { void requestOlder(); }} className="justify-self-start rounded-md bg-sunken px-2 py-1 text-[11px] text-fg hover:bg-hover">{t(`重试`)}</button>
    </div>}

    <ol className="grid min-h-0 gap-2 overflow-y-auto" aria-live="polite" aria-busy={pager.loadingOlder || undefined}
      data-history-total={total} data-history-visible={windowed.rows.length}>
      {windowed.rows.map(row => <li key={row.key} data-history-role={row.message.role} data-history-type={metadataType(row.message) ?? ''} data-filter-match={result.matches.has(row.key) ? 'true' : 'context'} data-history-selected={selected === row.key ? 'true' : undefined}
        style={{ marginInlineStart: `${Math.min(row.depth, 8) * 12}px` }}>
        <button type="button" aria-pressed={selected === row.key} onClick={() => choose(row.message)}
          className="mb-1 flex w-full items-center gap-1.5 rounded-md px-1 py-0.5 text-left text-[11px] text-fg-3 hover:bg-hover hover:text-fg aria-pressed:text-heading">
          <span className="min-w-0 truncate">{row.message.role}{metadataType(row.message) ? ` · ${metadataType(row.message)}` : ''}</span>
        </button>
        <ConversationMessageView id={row.message.id} role={row.message.role === 'user' ? 'user' : 'assistant'} content={row.message.content} username={username} createdAt={row.message.created_at} />
      </li>)}
      {windowed.hidden > 0 && <li className="px-2 py-2">
        <button type="button" aria-label={t(`显示更多历史消息（还有 ${windowed.hidden} 条）`)} onClick={() => setVisibleLimit(current => current + size)}
          className="pressable rounded-lg border border-line px-3 py-1.5 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">
          {t(`显示更多（还有 ${windowed.hidden} 条）`)}
        </button>
      </li>}
      {windowed.rows.length === 0 && <li className="grid gap-1 px-2 py-4 text-sm text-fg-3">
        <span>{pager.loadingOlder ? t("正在加载历史消息…") : total === 0 ? (pager.hasMore ? t("还没有加载到历史消息") : t("没有历史消息")) : t("没有匹配的历史记录")}</span>
        {total === 0 && pager.hasMore && !pager.loadingOlder && <button type="button" onClick={() => { void requestOlder(); }} className="justify-self-start rounded-lg border border-line px-2.5 py-1 text-[11.5px] text-fg-2 hover:bg-hover">{t(`加载更早的消息`)}</button>}
      </li>}
    </ol>
  </section>;
}