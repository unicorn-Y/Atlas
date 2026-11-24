import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import ConversationMessageView from '../../components/ConversationMessage';
import { createSessionDataView, DataViewTypeFilter, ProjectedSnapshot, type DataViewPageState, type SnapshotSource } from './index';

export type SessionHistoryRoleFilter = 'all' | 'user' | 'assistant' | 'system';

export interface SessionHistoryPanelProps {
  source: SnapshotSource<readonly ConversationMessage[]>;
  pager: DataViewPageState;
  loadOlder: () => Promise<void>;
  username: string;
  onRoleFilterChange?: (role: SessionHistoryRoleFilter) => void;
  initialRoleFilter?: SessionHistoryRoleFilter;
}

function metadataType(message: ConversationMessage): string | undefined {
  const value = message.type ?? message.kind ?? message.event_type;
  return typeof value === 'string' ? value : undefined;
}

function parentId(message: ConversationMessage): string | undefined {
  const value = message.parent_id ?? message.parentId;
  return typeof value === 'string' ? value : undefined;
}

/** Read-only history projection over the host's messages and pager. */
export default function SessionHistoryPanel({ source, pager, loadOlder, username, initialRoleFilter = 'all', onRoleFilterChange }: SessionHistoryPanelProps) {
  const [filter, setFilter] = useState('');
  const [role, setRole] = useState<SessionHistoryRoleFilter>(initialRoleFilter);
  const [view, setView] = useState<ReturnType<typeof createSessionDataView<readonly ConversationMessage[]>> | null>(null);
  const pagerRef = useRef({ pager, loadOlder });
  pagerRef.current = { pager, loadOlder };

  useEffect(() => {
    const active = createSessionDataView({
      source,
      state: () => pagerRef.current.pager,
      loadOlder: () => pagerRef.current.loadOlder(),
    });
    setView(active);
    return () => active.close();
  }, [source]);

  const projected = useMemo(() => new ProjectedSnapshot(view?.source ?? {
    getSnapshot: source.getSnapshot,
    subscribe: () => () => {},
  }, (messages) => messages.map((message) => {
    const parent = parentId(message);
    return { key: message.id, parent, depth: parent ? 1 : 0, message };
  })), [source, view]);
  const rows = useSyncExternalStore(projected.subscribe, projected.getSnapshot, projected.getSnapshot);
  const byKey = useMemo(() => new Map(rows?.map((row) => [row.key, row.message])), [rows]);
  const result = useMemo(() => new DataViewTypeFilter(filter).apply(rows ?? [], (key) => {
    const message = byKey.get(key);
    if (!message) return undefined;
    const type = metadataType(message);
    return type ? `${message.role} ${type}` : message.role;
  }), [byKey, filter, rows]);
  const visible = result.rows.filter(row => role === 'all' || row.message.role === role);

  const changeRole = (value: SessionHistoryRoleFilter) => {
    setRole(value);
    onRoleFilterChange?.(value);
  };

  return <section aria-label="会话历史" className="grid min-h-0 gap-3">
    <div className="flex flex-wrap items-center gap-2">
      <label className="text-xs text-fg-3">角色
        <select aria-label="按角色筛选" value={role} onChange={event => changeRole(event.target.value as SessionHistoryRoleFilter)} className="ml-2 rounded-md border border-line bg-card px-2 py-1 text-fg">
          <option value="all">全部</option><option value="user">用户</option><option value="assistant">助手</option><option value="system">系统</option>
        </select>
      </label>
      <label className="text-xs text-fg-3">类型
        <input aria-label="按类型筛选" type="search" value={filter} onChange={event => setFilter(event.target.value)} placeholder="输入消息类型" className="ml-2 rounded-md border border-line bg-card px-2 py-1 text-fg" />
      </label>
    </div>
    {pager.hasMore && <button type="button" aria-label="查看更早" disabled={pager.loadingOlder} onClick={() => { void view?.loadOlder(); }} className="justify-self-center rounded-lg border border-line px-3 py-1.5 text-xs text-fg disabled:opacity-50">
      {pager.loadingOlder ? '正在加载…' : '查看更早'}
    </button>}
    <ol className="grid min-h-0 gap-2 overflow-y-auto" aria-live="polite">
      {visible.map(row => <li key={row.key} data-history-role={row.message.role} data-history-type={metadataType(row.message) ?? ''} data-filter-match={result.matches.has(row.key) ? 'true' : 'context'} style={{ marginInlineStart: `${Math.min(row.depth, 8) * 12}px` }}>
        <div className="mb-1 text-[11px] text-fg-3">{row.message.role}{metadataType(row.message) ? ` · ${metadataType(row.message)}` : ''}</div>
        <ConversationMessageView id={row.message.id} role={row.message.role === 'user' ? 'user' : 'assistant'} content={row.message.content} username={username} createdAt={row.message.created_at} />
      </li>)}
      {visible.length === 0 && <li className="px-2 py-4 text-sm text-fg-3">没有匹配的历史记录</li>}
    </ol>
  </section>;
}
