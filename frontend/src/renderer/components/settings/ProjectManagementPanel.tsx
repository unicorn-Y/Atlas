import { t } from '../../services/i18n';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { FolderGit2, Pin, RefreshCw, Search, Trash2 } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';

export type ProjectManagementRow = {
  project_id: string;
  name: string;
  workspace_path: string;
  device: string;
  status: string;
  pinned: boolean;
  conversation_count: number;
  last_active_at: number | null;
  idle_days: number | null;
  unused: boolean;
  missing_directory: boolean;
  idle_90d: boolean;
};

export type ProjectManagementSummary = {
  total: number;
  active: number;
  archived: number;
  unused: number;
  missing_directory: number;
  idle_90d: number;
  pinned: number;
};

type Filter = 'all' | 'active' | 'archived' | 'unused' | 'missing' | 'idle90';
type Sort = 'recent' | 'name' | 'idle';

const FILTERS: Array<{ id: Filter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'active', label: '进行中' },
  { id: 'archived', label: '已归档' },
  { id: 'unused', label: '未使用' },
  { id: 'missing', label: '目录缺失' },
  { id: 'idle90', label: '90 天未活跃' },
];

function relativeStamp(value: number | null): string {
  if (!value) return t("从未使用");
  const days = Math.max(0, Math.floor((Date.now() - value * 1000) / 86_400_000));
  if (days <= 0) return t("今天");
  if (days === 1) return t("昨天");
  return t(`${days} 天前`);
}

export function filterProjectRows(rows: readonly ProjectManagementRow[], filter: Filter, query: string, sort: Sort): ProjectManagementRow[] {
  const needle = query.trim().toLocaleLowerCase();
  const filtered = rows.filter((row) => {
    if (needle && !`${row.name} ${row.workspace_path} ${row.device}`.toLocaleLowerCase().includes(needle)) return false;
    if (filter === 'active') return row.status === 'active';
    if (filter === 'archived') return row.status === 'archived';
    if (filter === 'unused') return row.unused;
    if (filter === 'missing') return row.missing_directory;
    if (filter === 'idle90') return row.idle_90d;
    return true;
  });
  return [...filtered].sort((left, right) => {
    if (left.pinned !== right.pinned) return left.pinned ? -1 : 1;
    if (sort === 'name') return left.name.localeCompare(right.name);
    if (sort === 'idle') return (right.idle_days ?? -1) - (left.idle_days ?? -1);
    return (right.last_active_at ?? 0) - (left.last_active_at ?? 0);
  });
}

export default function ProjectManagementPanel({
  apiBaseUrl, connected = true, onToast,
}: {
  apiBaseUrl: string;
  connected?: boolean;
  onToast?: (message: string, level?: 'info' | 'error') => void;
}) {
  const [rows, setRows] = useState<ProjectManagementRow[]>([]);
  const [summary, setSummary] = useState<ProjectManagementSummary | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [filter, setFilter] = useState<Filter>('all');
  const [sort, setSort] = useState<Sort>('recent');
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    if (!connected) return;
    setBusy(true);
    try {
      const result = await api<{ projects: ProjectManagementRow[]; summary: ProjectManagementSummary }>(
        apiBaseUrl, '/api/projects/management',
      );
      setRows(result.projects ?? []);
      setSummary(result.summary ?? null);
      setSelected((current) => current.filter((id) => (result.projects ?? []).some((row) => row.project_id === id)));
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }, [apiBaseUrl, connected]);

  useEffect(() => { void refresh(); }, [refresh]);

  const visible = useMemo(() => filterProjectRows(rows, filter, query, sort), [rows, filter, query, sort]);
  const allVisibleSelected = visible.length > 0 && visible.every((row) => selected.includes(row.project_id));

  const togglePin = async (row: ProjectManagementRow) => {
    setBusy(true);
    try {
      await api(apiBaseUrl, `/api/projects/${encodeURIComponent(row.project_id)}`, {
        method: 'PUT', json: { pinned: !row.pinned },
      });
      setRows((current) => current.map((item) => item.project_id === row.project_id ? { ...item, pinned: !item.pinned } : item));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  };

  const bulkDelete = async () => {
    if (!selected.length) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api<{ deleted: string[]; failed: Array<{ project_id: string; error: string }> }>(
        apiBaseUrl, '/api/projects/bulk-delete', {
          method: 'POST', json: { project_ids: selected, memory_action: 'archive' },
        },
      );
      const deleted = new Set(result.deleted ?? []);
      setRows((current) => current.filter((row) => !deleted.has(row.project_id)));
      setSelected([]);
      onToast?.(t(`已移除 ${deleted.size} 个项目`));
      if (result.failed?.length) {
        setError(t(`${result.failed.length} 个项目未能移除：`) + result.failed.map((item) => `${item.project_id} (${item.error})`).join('，'));
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  };

  return <section className="grid gap-3 rounded-2xl bg-card p-4 ring-1 ring-line" aria-labelledby="project-management-title" data-project-management="true">
    <header className="flex flex-wrap items-center gap-2">
      <div className="min-w-0 flex-1">
        <h2 id="project-management-title" className="m-0 flex items-center gap-2 text-[14px] font-semibold text-fg"><FolderGit2 size={16} />{t("项目管理")}</h2>
        <p className="m-0 mt-0.5 text-[11.5px] text-fg-3">
          {summary
            ? t(`${summary.total} 个项目 · ${summary.unused} 个未使用 · ${summary.missing_directory} 个目录缺失 · ${summary.idle_90d} 个 90 天未活跃`)
            : t("跨设备查看项目、会话数与闲置状态。")}
        </p>
      </div>
      <button type="button" aria-label={t("刷新项目列表")} disabled={busy || !connected} onClick={() => void refresh()}
        className="grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover disabled:opacity-50"><RefreshCw size={14} className={cn(busy && 'animate-spin')} /></button>
    </header>

    <div className="flex flex-wrap items-center gap-2">
      <label className="flex h-8 min-w-48 flex-1 items-center gap-1.5 rounded-lg bg-sunken px-2 text-fg-3 shadow-[inset_0_0_0_1px_var(--line)]">
        <Search size={13} />
        <input aria-label={t("搜索项目")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索名称、目录或设备")}
          className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-3" />
      </label>
      <select aria-label={t("筛选项目")} value={filter} onChange={(event) => setFilter(event.target.value as Filter)}
        className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)]">
        {FILTERS.map((item) => <option key={item.id} value={item.id}>{t(item.label)}</option>)}
      </select>
      <select aria-label={t("项目排序")} value={sort} onChange={(event) => setSort(event.target.value as Sort)}
        className="h-8 rounded-lg bg-sunken px-2 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)]">
        <option value="recent">{t("最近活跃")}</option>
        <option value="name">{t("名称")}</option>
        <option value="idle">{t("最久未使用")}</option>
      </select>
      <Button type="button" size="sm" variant="secondary" disabled={!selected.length || busy} onClick={() => void bulkDelete()}>
        <Trash2 />{t(`移除所选${selected.length ? ` (${selected.length})` : ''}`)}
      </Button>
    </div>

    {error && <p role="alert" className="m-0 whitespace-pre-wrap rounded-lg bg-danger-soft p-2 text-[11.5px] text-danger">{error}</p>}
    {!connected && <p className="m-0 text-[11.5px] text-fg-3">{t("连接 Atlas 后可查看项目。")}</p>}
    {connected && !visible.length && !busy && <p role="status" className="m-0 rounded-xl border border-dashed border-line p-4 text-center text-[12px] text-fg-3">{t("没有符合当前条件的项目。")}</p>}

    {visible.length > 0 && <div className="overflow-x-auto">
      <table className="w-full min-w-[720px] border-collapse text-left text-[11.5px]">
        <thead>
          <tr className="text-[10.5px] uppercase tracking-wide text-fg-3">
            <th className="w-8 p-1.5"><input type="checkbox" aria-label={t("全选项目")} checked={allVisibleSelected}
              onChange={() => setSelected(allVisibleSelected ? [] : visible.map((row) => row.project_id))} /></th>
            <th className="p-1.5">{t("项目")}</th>
            <th className="p-1.5">{t("设备")}</th>
            <th className="p-1.5">{t("会话")}</th>
            <th className="p-1.5">{t("最近活跃")}</th>
            <th className="p-1.5">{t("状态")}</th>
            <th className="p-1.5" />
          </tr>
        </thead>
        <tbody>
          {visible.map((row) => <tr key={row.project_id} data-project-row={row.project_id} className="border-t border-line align-top">
            <td className="p-1.5"><input type="checkbox" aria-label={t(`选择 ${row.name}`)} checked={selected.includes(row.project_id)}
              onChange={() => setSelected((current) => current.includes(row.project_id) ? current.filter((id) => id !== row.project_id) : [...current, row.project_id])} /></td>
            <td className="max-w-[260px] p-1.5">
              <span className="flex min-w-0 items-center gap-1 font-medium text-fg"><span className="truncate" title={row.name}>{row.name}</span>
                {row.pinned && <Pin size={11} className="text-brand" aria-label={t("已固定")} />}</span>
              <span className="mt-0.5 block truncate text-[10.5px] text-fg-3" title={row.workspace_path}>{row.workspace_path || t("（无工作区）")}</span>
            </td>
            <td className="p-1.5 text-fg-3">{row.device === 'local' ? t("本机") : row.device}</td>
            <td className="p-1.5 tabular-nums text-fg-2">{row.conversation_count}</td>
            <td className="p-1.5 text-fg-2">{relativeStamp(row.last_active_at)}</td>
            <td className="p-1.5"><div className="flex flex-wrap gap-1">
              {row.unused && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t("未使用")}</span>}
              {row.missing_directory && <span className="rounded-full bg-danger-soft px-1.5 py-0.5 text-[10px] text-danger">{t("目录缺失")}</span>}
              {row.idle_90d && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{t("90 天未活跃")}</span>}
              {row.status !== 'active' && <span className="rounded-full bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{row.status === 'archived' ? t("已归档") : row.status}</span>}
            </div></td>
            <td className="p-1.5"><button type="button" aria-label={row.pinned ? t(`取消固定 ${row.name}`) : t(`固定 ${row.name}`)} disabled={busy}
              onClick={() => void togglePin(row)} className={cn('grid size-6 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40', row.pinned && 'text-brand')}><Pin size={12} /></button></td>
          </tr>)}
        </tbody>
      </table>
    </div>}
  </section>;
}