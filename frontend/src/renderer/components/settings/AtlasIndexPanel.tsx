import { useCallback, useEffect, useMemo, useState } from 'react';
import { ListTree, RefreshCw, Search } from 'lucide-react';
import { t } from '../../services/i18n';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import styles from '../../App.module.css';
import { usePanelAlive } from './panelLifecycle';
import {
  buildProductIndex,
  filterIndexEntries,
  mergeIndexData,
  type AtlasIndexData,
  type AtlasIndexEntry,
  type SettingsGroups,
  type SettingsNavTuple,
  type ViewNavItem,
} from './atlasIndexModel';
import { buildAtlasIndexJson, buildAtlasIndexMarkdown, exportFileName } from './atlasIndexExport';

/**
 * Atlas 索引：把「Atlas 都有什么」变成一页可搜索的目录。
 *
 * 产品侧由本页每次渲染时从真实导航注册表摊平得到；工程侧调用后端 `catalog`
 * 自省 provider，数据全部来自运行中的子系统。页面同时支持把同一份合并结果导出
 * 成 Markdown / JSON，供离线阅读或交给别的 agent。
 */

export interface AtlasIndexPanelProps {
  apiBaseUrl: string;
  settingsNav: ReadonlyArray<SettingsNavTuple>;
  settingsGroups: SettingsGroups;
  views: ReadonlyArray<ViewNavItem>;
  onOpenSettingsPane?: (pane: string) => void;
  onOpenView?: (view: string) => void;
  onToast?: (message: string) => void;
}

interface QueryEnvelope<T> {
  provider: string;
  method: string;
  duration_ms?: number;
  result: T;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function isClickable(entry: AtlasIndexEntry): boolean {
  return entry.kind === 'settings' || entry.kind === 'view';
}

function entryPane(entry: AtlasIndexEntry): string | null {
  const pane = entry.meta?.pane;
  return typeof pane === 'string' ? pane : null;
}

function entryView(entry: AtlasIndexEntry): string | null {
  const view = entry.meta?.view;
  return typeof view === 'string' ? view : null;
}

function downloadText(content: string, filename: string, mime: string): void {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

const FIELD_CLASS = 'h-8 max-w-full shrink-0 rounded-lg border border-line bg-surface px-2 text-[11.5px] text-fg outline-none focus:border-brand';

export default function AtlasIndexPanel({
  apiBaseUrl,
  settingsNav,
  settingsGroups,
  views,
  onOpenSettingsPane,
  onOpenView,
  onToast,
}: AtlasIndexPanelProps) {
  const alive = usePanelAlive();
  const [backend, setBackend] = useState<AtlasIndexData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [query, setQuery] = useState('');
  const [kindFilter, setKindFilter] = useState('all');
  const [groupFilter, setGroupFilter] = useState('all');

  const base = apiBaseUrl.replace(/\/+$/, '');
  const product = useMemo(
    () => buildProductIndex(settingsNav, settingsGroups, views),
    [settingsNav, settingsGroups, views],
  );
  const merged = useMemo(() => mergeIndexData(product, backend), [product, backend]);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const response = await api<QueryEnvelope<AtlasIndexData>>(base, '/api/introspect/query', {
        method: 'POST',
        json: { provider: 'catalog', method: 'inventory', input: {} },
      });
      if (!alive.current) return;
      setBackend(response.result);
    } catch (loadError) {
      if (!alive.current) return;
      setBackend(null);
      setError(errorMessage(loadError));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [alive, base]);

  useEffect(() => { void load(); }, [load]);

  const filteredEntries = useMemo(
    () => filterIndexEntries(merged.entries, { query, kind: kindFilter, group: groupFilter }),
    [merged.entries, query, kindFilter, groupFilter],
  );
  const entriesByKind = useMemo(() => {
    const grouped = new Map<string, AtlasIndexEntry[]>();
    for (const entry of filteredEntries) {
      const bucket = grouped.get(entry.kind);
      if (bucket) bucket.push(entry);
      else grouped.set(entry.kind, [entry]);
    }
    return grouped;
  }, [filteredEntries]);

  const kindOptions = useMemo(() => merged.sections.filter((section) => (section.count ?? 0) > 0), [merged.sections]);
  const groupOptions = useMemo(() => [...new Set(merged.sections.map((section) => section.group))], [merged.sections]);
  const visibleSections = useMemo(() => merged.sections.filter((section) => {
    if (kindFilter !== 'all' && section.kind !== kindFilter) return false;
    if (groupFilter !== 'all' && section.group !== groupFilter) return false;
    return (entriesByKind.get(section.kind)?.length ?? 0) > 0;
  }), [entriesByKind, groupFilter, kindFilter, merged.sections]);

  const openEntry = (entry: AtlasIndexEntry) => {
    if (entry.kind === 'settings') {
      const pane = entryPane(entry);
      if (pane) onOpenSettingsPane?.(pane);
      return;
    }
    if (entry.kind === 'view') {
      const view = entryView(entry);
      if (view) onOpenView?.(view);
    }
  };

  const markdown = () => buildAtlasIndexMarkdown(merged);
  const exportMarkdown = () => {
    downloadText(markdown(), exportFileName('md'), 'text/markdown;charset=utf-8');
    onToast?.(t('已导出 Markdown 索引'));
  };
  const exportJson = () => {
    downloadText(buildAtlasIndexJson(merged), exportFileName('json'), 'application/json;charset=utf-8');
    onToast?.(t('已导出 JSON 索引'));
  };
  const copyMarkdown = async () => {
    try {
      await navigator.clipboard.writeText(markdown());
      onToast?.(t('已复制索引 Markdown'));
    } catch (copyError) {
      onToast?.(t(`复制失败：${errorMessage(copyError)}`));
    }
  };

  return <section className={styles.settingsCard} aria-label={t('Atlas 索引')}>
    <div className={styles.settingsCardHeading}>
      <div>
        <h2>{t('Atlas 索引')}</h2>
        <p>{t('Atlas 全部东西的一张表：主界面页面、设置面板、快捷键，以及后端路由、服务、工具、事件、技能、配置、模型、渠道和能力。数据来自各自的注册表，新增东西会自动出现。')}</p>
      </div>
      <ListTree size={18} className="text-fg-3" />
    </div>

    <div className="mb-2.5 flex flex-wrap items-center gap-2">
      <label className="flex min-w-[220px] flex-1 items-center gap-2 rounded-lg bg-sunken px-2.5 py-1.5 shadow-[inset_0_0_0_1px_var(--line)]">
        <Search size={14} className="shrink-0 text-fg-3" />
        <input
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={t('搜索名称、说明或路径…')}
          aria-label={t('搜索 Atlas 索引')}
          className="min-w-0 flex-1 border-0 bg-transparent text-[12.5px] text-fg outline-none"
        />
        {query && <button type="button" onClick={() => setQuery('')} className="text-[11px] text-fg-2 hover:text-fg">{t('清除')}</button>}
      </label>
      <select aria-label={t('按类别筛选')} value={kindFilter} onChange={(event) => setKindFilter(event.target.value)} className={FIELD_CLASS} style={{ width: 150 }}>
        <option value="all">{t('全部类别')}</option>
        {kindOptions.map((section) => <option key={section.kind} value={section.kind}>{section.title}</option>)}
      </select>
      <select aria-label={t('按分组筛选')} value={groupFilter} onChange={(event) => setGroupFilter(event.target.value)} className={FIELD_CLASS} style={{ width: 150 }}>
        <option value="all">{t('全部分组')}</option>
        {groupOptions.map((group) => <option key={group} value={group}>{group}</option>)}
      </select>
      <Button type="button" variant="ghost" size="icon-sm" disabled={loading} aria-label={t('刷新索引')} title={t('刷新索引')} onClick={() => void load()}>
        <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
      </Button>
    </div>

    {error && <p className={styles.settingsError} role="alert">{t('后端自省不可用，当前只显示前端页面、设置与快捷键：')} {error}</p>}
    {loading && !backend && <p className="m-0 mb-2 text-[12px] text-fg-3">{t('正在读取 Atlas 索引…')}</p>}

    <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-fg-3">
      <span>{t(`共 ${filteredEntries.length} 项`)}</span>
      <span>{t(`覆盖 ${visibleSections.length} 个类别`)}</span>
      {backend?.generated_at && <span>{t('后端快照')}: {backend.generated_at}</span>}
    </div>

    {visibleSections.length === 0
      ? <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t('没有匹配的索引项。')}</p>
      : <div className="overflow-auto rounded-xl border border-line">
        <table className="w-full min-w-[640px] table-fixed border-collapse text-left text-[11.5px]">
          <colgroup>
            <col style={{ width: '20%' }} />
            <col style={{ width: '12%' }} />
            <col style={{ width: '30%' }} />
            <col style={{ width: '30%' }} />
            <col style={{ width: '8%' }} />
          </colgroup>
          <thead>
            <tr className="bg-sunken text-fg-3">
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t('名称')}</th>
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t('分组')}</th>
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t('位置')}</th>
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t('说明')}</th>
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t('状态')}</th>
            </tr>
          </thead>
          {visibleSections.map((section) => <tbody key={section.kind}>
            <tr className="border-t border-line bg-sunken/60">
              <th scope="rowgroup" colSpan={5} className="px-2.5 py-1.5 text-left text-[11px] font-medium text-fg-2">
                {section.title} · {entriesByKind.get(section.kind)?.length ?? 0} {t('项')}
                {section.status !== 'ok' && <span className="ml-2 font-normal text-fg-3">[{section.status}]</span>}
                <span className="ml-2 inline-block max-w-[55%] truncate align-bottom font-normal text-fg-3" title={section.source}>{section.source}</span>
              </th>
            </tr>
            {(entriesByKind.get(section.kind) ?? []).map((entry, index) => {
              const clickable = isClickable(entry);
              return <tr
                key={`${entry.kind}-${entry.name}-${index}`}
                tabIndex={clickable ? 0 : undefined}
                role={clickable ? 'button' : undefined}
                title={clickable ? t('点击打开') : undefined}
                onClick={clickable ? () => openEntry(entry) : undefined}
                onKeyDown={clickable ? (event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openEntry(entry); } } : undefined}
                className={`border-t border-line/70 ${clickable ? 'cursor-pointer hover:bg-hover' : ''}`}
              >
                <td className="max-w-[220px] px-2.5 py-1.5">
                  <span className="block truncate text-fg" title={entry.name}>{entry.name}</span>
                </td>
                <td className="max-w-[120px] px-2.5 py-1.5 text-fg-2"><span className="block truncate" title={entry.group}>{entry.group || '—'}</span></td>
                <td className="max-w-[260px] px-2.5 py-1.5 text-fg-3"><span className="block truncate font-mono text-[10.5px]" title={entry.location}>{entry.location || '—'}</span></td>
                <td className="max-w-[340px] px-2.5 py-1.5 text-fg-2"><span className="block truncate" title={entry.description}>{entry.description || '—'}</span></td>
                <td className="px-2.5 py-1.5 text-fg-3">{entry.status || '—'}</td>
              </tr>;
            })}
          </tbody>)}
        </table>
      </div>}

    <div className="mt-3 flex flex-wrap items-center gap-2">
      <Button type="button" variant="secondary" size="sm" onClick={exportMarkdown}>{t('导出 Markdown')}</Button>
      <Button type="button" variant="secondary" size="sm" onClick={exportJson}>{t('导出 JSON')}</Button>
      <Button type="button" variant="ghost" size="sm" onClick={() => void copyMarkdown()}>{t('复制 Markdown')}</Button>
    </div>
    <p className="m-0 mt-2 text-[11px] text-fg-3">{t('导出文件包含完整索引与新增指引，可直接离线阅读或交给 AI agent。')}</p>

    <details className="mt-3 rounded-xl bg-sunken p-3">
      <summary className="cursor-pointer text-[12px] font-medium text-fg-2">{t('新增东西时改哪里')}</summary>
      <div className="mt-2 grid gap-2.5">
        {merged.sections.filter((section) => (section.how_to_add?.length ?? 0) > 0).map((section) => <div key={section.kind}>
          <p className="m-0 text-[11.5px] font-medium text-fg-2">{section.title}</p>
          <ul className="m-0 mt-1 grid gap-0.5 pl-4 text-[11px] leading-[1.6] text-fg-3">
            {(section.how_to_add ?? []).map((step) => <li key={step}>{step}</li>)}
          </ul>
        </div>)}
      </div>
    </details>
  </section>;
}
