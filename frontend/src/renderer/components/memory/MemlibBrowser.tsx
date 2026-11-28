import { localizeTable, t } from '../../services/i18n';
import { ESCAPE_PRIORITY, registerEscapeHandler } from '../../ui/escapeLayers';
import { isImeComposing, isSubmitEnter } from '../../ui/inputModality';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Virtuoso } from 'react-virtuoso';
import { BookOpen, CalendarDays, Check, Database, FolderKanban, GitBranch, GitCompare, LoaderCircle, Search, Sparkles, UserRound, X } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { LibChangesView, PeopleView, TodayView } from './LibraryPages';
import { MOCK_MEMLIB_ENABLED, mockMemlib, mockStats, type Episode, type Entry, type MemlibItem, type OpenResult, type Project, type ProjectSummary, type Stats } from './mockMemlib';
import MemoryJourney from './MemoryJourney';
import ConsolidateView from './ConsolidateView';
import { EmptyState } from './common';
import { useAtlasStore } from '../../store/useAtlasStore';

type View = 'search' | 'timeline' | 'journey' | 'projects' | 'people' | 'me' | 'changes' | 'consolidate';
type Props = { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void };
const SOURCES = localizeTable([
  ['你说的', '你说的'], ['你改的', '你改的'], ['推测', '推测'], ['经历', '经历'], ['整理', '整理'], ['原对话', '原对话'],
] as const);
const RANGES = localizeTable([['today', '今天'], ['7d', '7 天'], ['30d', '30 天'], ['all', '全部'], ['custom', '自定义']] as const);
const NAV: Array<{ id: View; title: string; icon: typeof Search }> = localizeTable([
  { id: 'search', title: t("搜索"), icon: Search }, { id: 'timeline', title: t("时间线"), icon: CalendarDays },
  { id: 'journey', title: t("学习 Journey"), icon: GitBranch },
  { id: 'projects', title: t("项目"), icon: FolderKanban }, { id: 'people', title: '人', icon: UserRound },
  { id: 'me', title: t("关于你"), icon: BookOpen }, { id: 'changes', title: t("变动记录"), icon: GitCompare },
  { id: 'consolidate', title: t("待确认的整理"), icon: Sparkles },
]);
const KIND_QUERY = 'memory,raw';
const today = () => new Date().toISOString().slice(0, 10);
const dateBefore = (days: number) => new Date(Date.now() - days * 86_400_000).toISOString().slice(0, 10);
const sourceLabel = (source: string) => SOURCES.find(([key]) => key === source)?.[1] ?? (source || '来源不明');
const sourceTone = (source: string) => source === '你说的' ? 'bg-ok-soft text-ok' : source === '你改的' ? 'bg-brand-soft text-brand' : source === '推测' ? 'bg-danger-soft text-danger' : 'bg-sunken text-fg-2';
const asDate = (value?: string) => value ? new Date(value).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
const BACKEND_DOWN = '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。';
const errorText = (error: string) => error === 'Failed to fetch' ? BACKEND_DOWN : `读取失败：${error}`;

function SourceTag({ source }: { source: string }) {
  return <span className={`inline-flex shrink-0 items-center rounded-full px-2 py-0.5 text-[11px] ${sourceTone(source)}`}>{sourceLabel(source)}</span>;
}

function Highlight({ text, query }: { text: string; query: string }) {
  const words = query.trim().split(/\s+/).filter(Boolean).slice(0, 8);
  if (!words.length) return <>{text}</>;
  const regex = new RegExp(`(${words.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'ig');
  return <>{text.split(regex).map((part, index) => words.some((word) => word.toLocaleLowerCase() === part.toLocaleLowerCase())
    ? <mark key={`${index}-${part}`} className="rounded-sm bg-brand-soft px-0.5 text-inherit">{part}</mark> : part)}</>;
}

function MemoryActions({ entry, apiBaseUrl, onToast, onChanged }: { entry: Entry; apiBaseUrl: string; onToast: Props['onToast']; onChanged: () => void }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(entry.text);
  const [busy, setBusy] = useState(false);
  const save = async () => {
    if (!text.trim() || text.trim() === entry.text) { setEditing(false); return; }
    setBusy(true);
    try { await api(apiBaseUrl, '/api/memlib/entry', { method: 'POST', json: { id: entry.id, text: text.trim() } }); onToast(t("已改好")); setEditing(false); onChanged(); }
    catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(false); }
  };
  const forget = async () => {
    if (!window.confirm(t('忘掉这条记忆？'))) return;
    setBusy(true);
    try { await api(apiBaseUrl, '/api/memlib/forget', { method: 'POST', json: { id: entry.id } }); onToast(t("已忘掉")); onChanged(); }
    catch (error) { onToast(error instanceof Error ? error.message : String(error)); }
    finally { setBusy(false); }
  };
  return <div className="flex shrink-0 items-center gap-1">
    {editing ? <>
      <input autoFocus value={text} onChange={(event) => setText(event.target.value)} aria-label={t("修改记忆内容")} className="h-8 min-w-0 rounded-lg bg-sunken px-2 text-[12.5px] text-fg ring-1 ring-line outline-none focus:ring-brand" onKeyDown={(event) => { if (event.defaultPrevented || isImeComposing(event)) return; if (isSubmitEnter(event)) void save(); if (event.key === 'Escape') { event.preventDefault(); setEditing(false); } }} />
      <button type="button" className="grid size-8 shrink-0 place-items-center rounded-lg text-fg-2 pressable hover:bg-hover hover:text-fg" disabled={busy} aria-label={t("保存")} onClick={() => void save()}><Check size={14} /></button>
    </>
      : <>
        <button type="button" className="h-8 rounded-lg px-2.5 text-[12px] font-medium text-fg-2 pressable hover:bg-hover hover:text-fg" disabled={busy} onClick={() => setEditing(true)}>{t(`改`)}</button>
        <button type="button" className="h-8 rounded-lg px-2.5 text-[12px] font-medium text-fg-2 pressable hover:bg-hover hover:text-fg" disabled={busy} onClick={() => void forget()}>{t(`忘掉`)}</button>
      </>}
  </div>;
}

function RefDrawer({ refId, apiBaseUrl, onClose, onToast }: { refId: string; apiBaseUrl: string; onClose: () => void; onToast: Props['onToast'] }) {
  const [data, setData] = useState<OpenResult | null>(null);
  const [error, setError] = useState('');
  const [windowSize, setWindowSize] = useState(1);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const result = MOCK_MEMLIB_ENABLED ? mockMemlib.open(refId) : await api<OpenResult>(apiBaseUrl, `/api/memlib/open?ref=${encodeURIComponent(refId)}&window=${windowSize}`);
        if (active) setData(result);
      } catch (reason) { if (active) setError(reason instanceof Error ? reason.message : String(reason)); }
    };
    void load(); return () => { active = false; };
  }, [apiBaseUrl, refId, windowSize]);
  useEffect(() => registerEscapeHandler('memory-detail', ESCAPE_PRIORITY.overlay, onClose), [onClose]);
  return <div className="fixed inset-0 z-[70]">
    <button type="button" aria-label={t("关闭出处")} className="absolute inset-0 h-full w-full bg-black/35" onClick={onClose} />
    <aside role="dialog" aria-modal="true" aria-label={t("出处")} className="absolute inset-y-0 right-0 flex w-full max-w-[560px] flex-col border-l border-line bg-overlay shadow-2xl">
      <header className="border-b border-line p-4">
        <div className="flex items-center justify-between gap-3"><h2 className="m-0 min-w-0 truncate text-[15px] font-semibold text-heading">{t(`出处 · ${data?.title ?? refId}`)}</h2><button type="button" className="grid size-8 shrink-0 place-items-center rounded-lg text-fg-2 pressable hover:bg-hover hover:text-fg" aria-label={t("关闭")} onClick={onClose}><X size={16} /></button></div>
        {data && <><p className="mb-2 mt-2 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{t(`${data.session} · 原对话`)}</p>
          <Button variant="primary" onClick={() => { window.location.assign(`atlas://conversation/${encodeURIComponent(data.session)}`); onToast(t("正在打开对应对话")); }}>{t(`在对话里打开`)}</Button></>}
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto scroll-contain p-4">
        {error && <p role="alert" className="rounded-lg bg-danger-soft px-3 py-2 text-[12.5px] text-danger">{t(`读取出处失败：${error}`)}</p>}
        {!data && !error && <div className="flex items-center gap-2 text-[12.5px] text-fg-3"><LoaderCircle size={15} className="animate-spin" />{t("正在读取原对话…")}</div>}
        {data?.truncated && <p className="text-[11.5px] text-fg-3">{t(`内容过长，当前显示部分原文。`)}</p>}
        <div className="grid gap-2">
          {data?.messages.map((message, index) => message.tool
            ? <details key={`tool-${index}`} className="rounded-lg bg-sunken px-3 py-2 text-[12.5px] ring-1 ring-line">
              <summary className="flex cursor-pointer items-center gap-1.5">
                <span className={message.tool.ok === false ? 'text-danger' : 'text-ok'} aria-hidden="true">{message.tool.ok === false ? <X size={12} /> : <Check size={12} />}</span>
                <b className="min-w-0 truncate">{message.tool.name}</b>
                <span className="min-w-0 flex-1 truncate text-[11px] text-fg-3" title={message.tool.args}>{message.tool.args}</span>
              </summary>
              <pre className="m-0 mt-2 max-h-72 overflow-auto scroll-contain whitespace-pre-wrap rounded-md bg-code p-2 font-mono text-[11.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{message.tool.output}</pre>
            </details>
            : <article key={`message-${index}`} className="rounded-lg bg-sunken p-3 text-[12.5px]">
              <div className="mb-1 flex justify-between gap-2 text-[10.5px] text-fg-3"><b className="font-medium">{message.role === 'user' ? '你' : 'Atlas'}</b><span className="tabular-nums">{asDate(message.at)}</span></div>
              <p className="m-0 whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg">{message.text}</p>
            </article>)}
        </div>
      </div>
      <footer className="border-t border-line p-3"><Button variant="ghost" disabled={windowSize > 1} onClick={() => setWindowSize(2)}>{t(`多看前后一轮`)}</Button></footer>
    </aside>
  </div>;
}

export default function MemlibBrowser({ apiBaseUrl, connected, onToast }: Props) {
  const conversationId = useAtlasStore((state) => state.activeConversationId);
  const [view, setView] = useState<View>('timeline');
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [sources, setSources] = useState<string[]>([]);
  const [range, setRange] = useState<(typeof RANGES)[number][0]>('all');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [projectFilter, setProjectFilter] = useState('');
  const [stats, setStats] = useState<Stats | null>(null);
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [project, setProject] = useState<Project | null>(null);
  const [projectPath, setProjectPath] = useState('');
  const [projectRefresh, setProjectRefresh] = useState(0);
  const [items, setItems] = useState<MemlibItem[]>([]);
  const [total, setTotal] = useState(0);
  const [episodes, setEpisodes] = useState<Episode[]>([]);
  const [before, setBefore] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [refId, setRefId] = useState('');
  const requestId = useRef(0);
  const searchCount = useRef(0);
  const searchRef = useRef<HTMLInputElement>(null);
  const queryParams = useMemo(() => {
    const params = new URLSearchParams({ q: debouncedQuery, src: sources.join(','), kinds: KIND_QUERY, limit: '100', offset: '0' });
    const low = range === 'today' ? today() : range === '7d' ? dateBefore(7) : range === '30d' ? dateBefore(30) : range === 'custom' ? from : '';
    const high = range === 'custom' ? to : range === 'today' ? today() : '';
    if (low) params.set('from', low);
    if (high) params.set('to', high);
    if (projectFilter) params.set('project', projectFilter);
    return params;
  }, [debouncedQuery, sources, range, from, to, projectFilter]);

  useEffect(() => { const timer = window.setTimeout(() => setDebouncedQuery(query), 300); return () => window.clearTimeout(timer); }, [query]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') { event.preventDefault(); searchRef.current?.focus(); } };
    window.addEventListener('keydown', onKey); return () => window.removeEventListener('keydown', onKey);
  }, []);
  useEffect(() => { if (projectFilter) { const match = projects.find((item) => item.title === projectFilter); if (match) setProjectPath(match.path); } }, [projectFilter, projects]);
  useEffect(() => {
    if (MOCK_MEMLIB_ENABLED) { setStats(mockStats); return; }
    if (!connected) return;
    let active = true;
    void api<Stats>(apiBaseUrl, '/api/memlib/stats').then((value) => { if (active) setStats(value); }).catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : String(reason)); });
    return () => { active = false; };
  }, [apiBaseUrl, connected]);

  useEffect(() => {
    if (!connected && !MOCK_MEMLIB_ENABLED) return;
    let active = true;
    const load = async () => {
      try {
        const values = MOCK_MEMLIB_ENABLED ? mockMemlib.projects() : (await api<{ items: ProjectSummary[] }>(apiBaseUrl, '/api/memlib/projects')).items;
        if (!active) return;
        setProjects(values);
        const path = projectPath || values[0]?.path || '';
        if (path) setProjectPath(path);
      } catch (reason) { if (active) setError(reason instanceof Error ? reason.message : String(reason)); }
    };
    void load(); return () => { active = false; };
  }, [apiBaseUrl, connected]);

  useEffect(() => {
    if (view !== 'projects' || !projectPath) return;
    let active = true;
    const load = async () => {
      try {
        const value = MOCK_MEMLIB_ENABLED ? mockMemlib.project(projectPath) : await api<Project>(apiBaseUrl, `/api/memlib/project?path=${encodeURIComponent(projectPath)}`);
        if (active) setProject(value);
      } catch (reason) { if (active) setError(reason instanceof Error ? reason.message : String(reason)); }
    };
    void load(); return () => { active = false; };
  }, [apiBaseUrl, connected, projectPath, projectRefresh, view]);

  const loadSearch = useCallback(async (append = false) => {
    if (view !== 'search') return;
    const id = append ? requestId.current : ++requestId.current;
    const offset = append ? searchCount.current : 0;
    const params = new URLSearchParams(queryParams);
    params.set('offset', String(offset));
    if (!append) searchCount.current = 0;
    setLoading(true); setError('');
    try {
      const result = MOCK_MEMLIB_ENABLED ? mockMemlib.search(params) : await api<{ total: number; items: MemlibItem[] }>(apiBaseUrl, `/api/memlib/search?${params}`);
      if (id === requestId.current) { searchCount.current = offset + result.items.length; setItems((current) => append ? current.concat(result.items) : result.items); setTotal(result.total); }
    } catch (reason) { if (id === requestId.current) setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { if (id === requestId.current) setLoading(false); }
  }, [apiBaseUrl, queryParams, view]);
  useEffect(() => { void loadSearch(); }, [loadSearch]);

  const loadTimeline = useCallback(async (reset = false) => {
    if (view !== 'timeline' || loading || (!reset && !hasMore)) return;
    setLoading(true); setError('');
    try {
      const cursor = reset ? null : before;
      const result = MOCK_MEMLIB_ENABLED ? mockMemlib.timeline(cursor, 50) : await api<{ items: Episode[]; next: string | null }>(apiBaseUrl, `/api/memlib/timeline?limit=50${cursor ? `&before=${encodeURIComponent(cursor)}` : ''}${sources.length ? `&src=${encodeURIComponent(sources.join(','))}` : ''}`);
      setEpisodes((current) => reset ? result.items : current.concat(result.items));
      setBefore(result.next);
      setHasMore(Boolean(result.next) && result.items.length > 0);
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setLoading(false); }
  }, [apiBaseUrl, before, hasMore, loading, sources, view]);
  useEffect(() => { if (view === 'timeline') { setEpisodes([]); setBefore(null); setHasMore(true); void loadTimeline(true); } }, [view, sources]);

  const searchItems = items;
  const filteredEpisodes = useMemo(() => episodes.filter((item) => {
    if (projectFilter && item.text.toLocaleLowerCase().includes(projectFilter.toLocaleLowerCase()) === false && !item.outcome.toLocaleLowerCase().includes(projectFilter.toLocaleLowerCase())) return false;
    const day = item.day;
    if (range === 'today' && day !== today()) return false;
    if (range === '7d' && day < dateBefore(7)) return false;
    if (range === '30d' && day < dateBefore(30)) return false;
    if (range === 'custom' && ((from && day < from) || (to && day > to))) return false;
    return true;
  }), [episodes, from, projectFilter, range, to]);
  const timelineRows = useMemo(() => filteredEpisodes.flatMap((item, index) => {
    const previous = filteredEpisodes[index - 1];
    return previous?.day === item.day ? [item] : [{ id: `day-${item.day}`, dayHeader: item.day } as { id: string; dayHeader: string }, item];
  }), [filteredEpisodes]);
  const openDrawer = useCallback((ref: string) => setRefId(ref), []);
  const chooseView = (next: View) => { setView(next); setError(''); };
  const toggleSource = (key: string) => setSources((current) => current.includes(key) ? current.filter((value) => value !== key) : current.concat(key));
  const resetFilters = () => { setQuery(''); setDebouncedQuery(''); setSources([]); setRange('all'); setFrom(''); setTo(''); setProjectFilter(''); };
  const hasFilters = Boolean(debouncedQuery) || sources.length > 0 || range !== 'all' || Boolean(projectFilter);
  const runDream = async () => {
    try {
      const result = MOCK_MEMLIB_ENABLED ? { ok: true, projects: ['Atlas 记忆库'], added: 3, changed: 2, error: null } : await api<{ ok: boolean; projects: string[]; added: number; changed: number; error: string | null }>(apiBaseUrl, '/api/memlib/dream', { method: 'POST' });
      if (!result.ok || result.error) throw new Error(result.error || t("整理未完成"));
      onToast(t(`整理完成：更新 ${result.changed} 处，新增 ${result.added} 条`));
      if (!MOCK_MEMLIB_ENABLED) void api<Stats>(apiBaseUrl, '/api/memlib/stats').then(setStats).catch(() => undefined);
    } catch (reason) { onToast(reason instanceof Error ? reason.message : String(reason)); }
  };

  const renderSearch = () => <section aria-label={t("搜索结果")} className="flex h-full min-h-0 flex-col">
    <div className="mb-3 flex items-baseline justify-between gap-2"><div className="min-w-0"><h2 className="m-0 truncate text-[15px] font-semibold text-heading">{debouncedQuery ? `“${debouncedQuery}”` : t("搜索全部记忆")}</h2><p className="mb-0 mt-1 text-[12px] tabular-nums text-fg-3">{t(`找到 ${total.toLocaleString()} 条 · 按相关度排序`)}</p></div>{loading && <LoaderCircle size={16} className="shrink-0 animate-spin text-fg-3" aria-label={t("正在搜索")} />}</div>
    {error && <p role="alert" className="mb-3 rounded-lg bg-danger-soft px-3 py-2 text-[12px] break-words text-danger">{errorText(error)}</p>}
    {searchItems.length ? <div className="min-h-0 flex-1 overflow-hidden rounded-2xl bg-card ring-1 ring-line"><Virtuoso style={{ height: '100%' }} data={searchItems} endReached={() => { if (searchCount.current < total && !loading) void loadSearch(true); }} itemContent={(_, item) => <article className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-1.5 border-b border-line px-4 py-3">
      <div className="min-w-0 text-[13px] text-fg"><div className="leading-relaxed"><Highlight text={item.snippet || item.text} query={debouncedQuery} /></div>{item.title && <p className="mb-0 mt-1 truncate text-[11.5px] text-fg-3" title={item.title}><Highlight text={item.title} query={debouncedQuery} /></p>}</div><span className="font-mono text-[11.5px] tabular-nums text-fg-3">{item.score.toFixed(2)}</span>
      <div className="col-span-2 flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-[11.5px] text-fg-3"><SourceTag source={item.src} /><span className="min-w-0 max-w-[34ch] truncate" title={item.path}>{item.path}</span><span className="tabular-nums">{asDate(item.at)}</span><span className="min-w-0 max-w-[20ch] truncate" title={item.project}>{item.project}</span>{item.ref && <button type="button" className="text-brand hover:underline" onClick={() => openDrawer(item.ref)}>{t(`出处`)}</button>}<MemoryActions entry={{ id: item.id, text: item.text, src: item.src, at: item.at, ref: item.ref }} apiBaseUrl={apiBaseUrl} onToast={onToast} onChanged={() => void loadSearch()} /></div>
    </article>} />
    </div> : !loading && <EmptyState icon={<Search size={18} />} title={error ? '搜索暂不可用' : '没搜到'} hint={error ? '后端暂时没有回应，稍后再试一次。' : '换个说法，或勾选「原对话」再搜一次。'} action={<Button variant="secondary" onClick={() => { if (hasFilters) resetFilters(); else chooseView('timeline'); }}>{hasFilters ? t("清除搜索与筛选") : t("看看时间线")}</Button>} />}
  </section>;

  const renderTimelineRow = (_index: number, row: (Episode | { id: string; dayHeader: string })) => {
    if ('dayHeader' in row) return <h3 className="sticky top-0 z-10 border-b border-line bg-card/95 px-4 py-2 text-[12.5px] font-medium text-fg-2 backdrop-blur-md">{row.dayHeader.slice(5).replace('-', ' 月 ')} {t("日 ·")} <span className="tabular-nums">{t(`${filteredEpisodes.filter((episode) => episode.day === row.dayHeader).length} 条`)}</span></h3>;
    const episode = row;
    return <article className="border-b border-line last:border-0">
      <button type="button" className="grid w-full grid-cols-[52px_minmax(0,1fr)_auto] items-start gap-3 px-4 py-3 text-left pressable hover:bg-hover" aria-expanded={false} onClick={(event) => { const next = event.currentTarget.nextElementSibling; if (next) next.classList.toggle('hidden'); event.currentTarget.setAttribute('aria-expanded', String(event.currentTarget.getAttribute('aria-expanded') !== 'true')); }}>
        <time className="pt-0.5 font-mono text-[11.5px] tabular-nums text-fg-3">{new Date(episode.at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}</time><span className="min-w-0"><b className="block truncate text-[13px] font-medium text-fg" title={episode.text}>{episode.text}</b><span className="mt-1 line-clamp-2 block text-[12px] leading-relaxed text-fg-2">{episode.outcome}</span></span><span className={`shrink-0 rounded-full px-2 py-0.5 text-[10.5px] ${episode.verified ? 'bg-ok-soft text-ok' : 'bg-sunken text-fg-3'}`}>{episode.verified ? t("已验证") : t("未验证")}</span>
      </button>
      <div className="hidden border-t border-line px-4 py-3 text-[12.5px]"><div className="grid gap-2">{([['定下的决定', episode.decisions], ['改过的文件', episode.files], ['跑过的命令', episode.commands], ['关键数字', episode.facts], ['没做完', episode.open_items], ['步骤', episode.steps]] as [string, string[]][]).filter(([, values]) => values.length).map(([label, values]) => <div key={label} className="grid grid-cols-[90px_minmax(0,1fr)] gap-2"><b className="text-[11.5px] font-medium text-fg-3">{label}</b><ul className="m-0 list-inside list-disc p-0 text-fg-2">{values.map((value, idx) => <li key={`${idx}-${value}`} className="[overflow-wrap:anywhere]">{value}</li>)}</ul></div>)}</div><div className="mt-3 flex flex-wrap items-center gap-2"><Button variant="secondary" onClick={() => openDrawer(episode.ref)}>{t(`打开原对话`)}</Button><MemoryActions entry={{ id: episode.id, text: episode.outcome, src: '经历', at: episode.at, ref: episode.ref }} apiBaseUrl={apiBaseUrl} onToast={onToast} onChanged={() => void loadTimeline(true)} /></div></div>
    </article>;
  };
  const renderTimeline = () => <section aria-label={t("时间线")} className="flex h-full min-h-0 flex-col"><div className="mb-3"><h2 className="m-0 text-[15px] font-semibold text-heading">{t(`时间线`)}</h2><p className="mb-0 mt-1 text-[12px] text-fg-3">{t(`按天倒序 · 点开经历查看决定、文件、命令和未完成项`)}</p></div>
    {timelineRows.length ? <div className="min-h-0 flex-1 overflow-hidden rounded-2xl bg-card ring-1 ring-line"><Virtuoso style={{ height: '100%' }} data={timelineRows} itemContent={renderTimelineRow} endReached={() => { void loadTimeline(); }} components={{ Footer: () => <div className="border-t border-line py-3 text-center text-[11.5px] tabular-nums text-fg-3">{loading ? t("正在加载更早的经历…") : hasMore ? t("继续向下滚动加载") : t("已到最早记录")}</div> }} /></div>
      : <EmptyState icon={<CalendarDays size={18} />} title={loading ? '正在读取时间线…' : '还没有经历记录'} hint={t("连接后端后，它每天做过的事会按天记录在这里。")} action={!loading ? <Button variant="secondary" disabled={!connected} onClick={() => void loadTimeline(true)}>{t(`重新读取`)}</Button> : undefined} />}</section>;

  const renderProjects = () => <section aria-label={t("项目")} className="grid gap-4 memory-projects">
    <div className="overflow-hidden rounded-2xl bg-card ring-1 ring-line" aria-label={t("项目列表")}>{projects.map((item) => <button type="button" key={item.path} className={`w-full border-b border-line px-3 py-3 text-left pressable last:border-0 ${item.path === projectPath ? 'bg-selected' : 'hover:bg-hover'}`} aria-current={item.path === projectPath} onClick={() => setProjectPath(item.path)}><b className="block truncate text-[13px] font-medium text-fg" title={item.title}>{item.title}</b><span className="mt-1 flex justify-between gap-2 text-[11px] text-fg-3"><span className="tabular-nums">{t(`${item.count} 条 · ${item.open_items} 件未完`)}</span><span className="tabular-nums">{asDate(item.updated)}</span></span></button>)}</div>
    {project ? <article className="min-w-0 rounded-2xl bg-card p-4 ring-1 ring-line"><div className="mb-3 border-b border-line pb-3"><h2 className="m-0 text-[15px] font-semibold text-heading">{project.title}</h2><p className="mb-0 mt-1 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{project.path}</p></div>{(['现在状态', '定下的决定', '没做完', '来龙去脉'] as const).map((section) => <section key={section} className="mb-4 last:mb-0"><h3 className="mb-2 text-[12.5px] font-semibold text-fg-2">{section}</h3>{project.sections[section]?.length ? <div className="grid gap-2">{project.sections[section].map((entry) => <div key={entry.id} className="grid grid-cols-[minmax(0,1fr)_auto] gap-3 border-t border-line pt-2 text-[12.5px]"><div className="min-w-0 text-fg-2">{entry.text}{entry.why && <small className="mt-1 block text-[11.5px] text-fg-3">{entry.why}</small>}<div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-fg-3"><span className="tabular-nums">{asDate(entry.at)}</span>{entry.ref && <button type="button" className="text-brand hover:underline" onClick={() => openDrawer(entry.ref!)}>{t(`出处`)}</button>}</div></div><div className="flex flex-wrap items-start justify-end gap-1"><SourceTag source={entry.src} /><MemoryActions entry={entry} apiBaseUrl={apiBaseUrl} onToast={onToast} onChanged={() => setProjectRefresh((value) => value + 1)} /></div></div>)}</div> : <p className="m-0 text-[12px] text-fg-3">{t(`暂无`)}</p>}</section>)}</article> : <EmptyState icon={<FolderKanban size={18} />} title={t("选择一个项目")} hint={t("左侧列表里点一个项目，查看它的状态、决定和没做完的事。")} />}
  </section>;

  const renderContent = () => view === 'journey' ? <MemoryJourney apiBaseUrl={apiBaseUrl} connected={connected} onOpenRef={openDrawer} onToast={onToast} /> : view === 'search' ? renderSearch() : view === 'timeline' ? renderTimeline() : view === 'projects' ? renderProjects() : view === 'people'
    ? <PeopleView apiBaseUrl={apiBaseUrl} connected={connected || MOCK_MEMLIB_ENABLED} onToast={onToast} conversationId={conversationId} />
    : view === 'me' ? <TodayView apiBaseUrl={apiBaseUrl} connected={connected || MOCK_MEMLIB_ENABLED} onToast={onToast} conversationId={conversationId} />
      : view === 'consolidate' ? <ConsolidateView apiBaseUrl={apiBaseUrl} connected={connected} onToast={onToast} />
        : <LibChangesView apiBaseUrl={apiBaseUrl} connected={connected || MOCK_MEMLIB_ENABLED} onToast={onToast} sourceFilter={sources} conversationId={conversationId} />;

  const stat = (label: string, value: string) => <div className="flex items-baseline justify-between gap-2"><span className="text-fg-3">{label}</span><b className="font-medium tabular-nums text-fg-2">{value}</b></div>;

  return <div className="memory-browser page-split min-h-0 flex-1 grid-rows-[auto_minmax(0,1fr)] overflow-hidden [--page-rail:208px]">
    <aside className="flex min-h-0 flex-col overflow-hidden rounded-2xl bg-card/75 p-2.5 ring-1 ring-line" aria-label={t("记忆分区")}>
      <div className="mb-2.5 flex items-center gap-2 px-2 pt-0.5"><Database size={16} className="text-brand" aria-hidden="true" /><b className="text-[13.5px] font-semibold text-heading">{t(`记忆库`)}</b></div>
      <nav className="memory-views scroll-contain flex flex-wrap gap-1 overflow-y-auto" aria-label={t("记忆视图")}>{NAV.map(({ id, title, icon: Icon }) => <button type="button" key={id} aria-current={view === id ? 'page' : undefined} className={`flex shrink-0 items-center gap-2 whitespace-nowrap rounded-lg px-2.5 py-2 text-[13px] pressable ${view === id ? 'bg-raised font-medium text-heading shadow-sm' : 'text-fg-2 hover:bg-hover hover:text-fg'}`} onClick={() => chooseView(id)}><Icon size={15} className={view === id ? 'text-brand' : 'text-fg-3'} aria-hidden="true" />{title}{id === 'timeline' && stats?.episodes ? <span className="ml-auto hidden rounded-full bg-sunken px-1.5 text-[10.5px] tabular-nums text-fg-3 lg:inline">{stats.episodes.toLocaleString()}</span> : null}</button>)}</nav>
      <div className="memory-stats mt-auto hidden border-t border-line px-1.5 pt-3 text-[12px]"><div className="grid gap-2">{stat(t("全部记忆"), stats ? t(`${(stats.facts + stats.episodes).toLocaleString()} 条`) : '—')}{stat(t("今天新增"), stats ? String(stats.today_added ?? '—') : '—')}{stat(t("上次整理"), stats?.last_dream ? asDate(stats.last_dream) : '—')}{stat(t("向量索引"), stats?.embed === 'ready' ? t("已就绪") : stats?.embed === 'building' ? t("构建中") : stats?.embed === 'unavailable' ? t("不可用") : '—')}</div><button type="button" className="mt-3 inline-flex h-8 w-full items-center justify-center gap-1.5 rounded-lg bg-sunken text-[12.5px] font-medium text-fg-2 pressable hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-45" disabled={!connected && !MOCK_MEMLIB_ENABLED} onClick={() => void runDream()}><Sparkles size={14} />{t("立即整理")}</button></div>
    </aside>
    <section aria-label={t("记忆内容")} className="flex min-h-0 min-w-0 flex-col overflow-hidden rounded-2xl bg-card ring-1 ring-line">
      <div className="shrink-0 border-b border-line px-4 py-3"><label className="flex h-10 items-center gap-2 rounded-xl bg-raised px-3 ring-1 ring-line focus-within:ring-brand"><Search size={16} className="shrink-0 text-fg-3" aria-hidden="true" /><input ref={searchRef} type="search" aria-label={t("搜索全部记忆")} placeholder={t("搜你说过的、它做过的、原对话…  比如：记忆库 为什么不用向量")} value={query} onChange={(event) => { setQuery(event.target.value); if (event.target.value.trim()) setView('search'); else if (view === 'search') setView('timeline'); }} className="min-w-0 flex-1 border-0 bg-transparent text-[13.5px] text-fg outline-none placeholder:text-fg-3" /><kbd className="hidden rounded-md bg-sunken px-1.5 py-0.5 font-mono text-[10px] text-fg-3 sm:inline">Ctrl K</kbd></label>
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[12px]"><span className="mr-0.5 text-fg-3">{t(`来源`)}</span>{SOURCES.map(([key, label]) => <button type="button" key={key} className={`h-7 rounded-full px-2.5 text-[12px] tabular-nums pressable ring-1 ring-line ${sources.includes(key) ? 'bg-selected font-medium text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg'}`} aria-pressed={sources.includes(key)} onClick={() => { toggleSource(key); if (view === 'timeline') setView('search'); }}>{label}</button>)}<span className="mx-1 h-4 w-px bg-line" aria-hidden="true" /><span className="mr-0.5 text-fg-3">{t(`时间`)}</span>{RANGES.map(([key, label]) => <button type="button" key={key} className={`h-7 rounded-full px-2.5 text-[12px] tabular-nums pressable ring-1 ring-line ${range === key ? 'bg-selected font-medium text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg'}`} aria-pressed={range === key} onClick={() => setRange(key)}>{label}</button>)}
          {range === 'custom' && <><input type="date" aria-label={t("开始日期")} value={from} onChange={(event) => setFrom(event.target.value)} className="h-7 rounded-lg bg-sunken px-1.5 text-[11.5px] tabular-nums text-fg ring-1 ring-line outline-none" /><span className="text-fg-3">{t(`至`)}</span><input type="date" aria-label={t("结束日期")} value={to} onChange={(event) => setTo(event.target.value)} className="h-7 rounded-lg bg-sunken px-1.5 text-[11.5px] tabular-nums text-fg ring-1 ring-line outline-none" /></>}
          <select aria-label={t("项目筛选")} value={projectFilter} onChange={(event) => setProjectFilter(event.target.value)} className="ml-auto h-7 max-w-40 rounded-full bg-sunken px-2 text-[11.5px] text-fg ring-1 ring-line outline-none"><option value="">{t(`全部项目`)}</option>{projects.map((item) => <option key={item.path} value={item.title}>{item.title}</option>)}</select>
        </div>
      </div>

      {(connected || MOCK_MEMLIB_ENABLED) && error && view !== 'search' && <div role="alert" className="mx-4 mt-2 flex items-center justify-between gap-2 rounded-lg bg-danger-soft px-3 py-2 text-[12px] text-danger lg:mx-5"><span className="min-w-0 break-words">{errorText(error)}</span><button type="button" aria-label={t("关闭错误提示")} className="grid size-6 shrink-0 place-items-center rounded-md hover:bg-hover" onClick={() => setError('')}><X size={14} /></button></div>}
      <div className="min-h-0 flex-1 overflow-y-auto scroll-contain px-4 py-4 lg:px-5">{connected || MOCK_MEMLIB_ENABLED ? renderContent() : <EmptyState icon={<Database size={18} />} title={t("记忆服务未连接")} hint={t("连接后即可搜索和管理记忆。")} />}</div>
    </section>
    {refId && <RefDrawer refId={refId} apiBaseUrl={apiBaseUrl} onClose={() => setRefId('')} onToast={onToast} />}
  </div>;
}