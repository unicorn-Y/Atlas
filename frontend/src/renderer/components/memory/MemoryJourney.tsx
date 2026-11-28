import { t } from '../../services/i18n';
import { useEffect, useState } from 'react';
import { GitBranch, LoaderCircle } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { EmptyState, PathChip } from './common';

type JourneyItem = { id: string; kind: 'memory' | 'episode' | 'skill'; at: string; title: string; text: string; path: string; ref?: string; source: string };
type Props = { apiBaseUrl: string; connected: boolean; onOpenRef: (ref: string) => void; onToast: (text: string) => void };

export default function MemoryJourney({ apiBaseUrl, connected, onOpenRef, onToast }: Props) {
  const [items, setItems] = useState<JourneyItem[]>([]);
  const [before, setBefore] = useState('');
  const [kind, setKind] = useState('');
  const [query, setQuery] = useState('');
  const [source, setSource] = useState<{ id: string; path: string; text: string } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [hasMore, setHasMore] = useState(true);

  const load = async (reset = false) => {
    if (!connected || loading || (!reset && !hasMore)) return;
    setLoading(true); setError('');
    try {
      const params = new URLSearchParams({ limit: '50' });
      if (!reset && before) params.set('before', before);
      if (kind) params.set('kind', kind);
      if (query.trim()) params.set('q', query.trim());
      const result = await api<{ items: JourneyItem[]; next: string | null }>(apiBaseUrl, `/api/memlib/journey?${params}`);
      setItems((current) => reset ? result.items : current.concat(result.items));
      setBefore(result.next || ''); setHasMore(Boolean(result.next));
    } catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
    finally { setLoading(false); }
  };
  useEffect(() => { setItems([]); setBefore(''); setHasMore(true); void load(true); }, [apiBaseUrl, connected, kind, query]);
  useEffect(() => {
    const refresh = () => { setItems([]); setBefore(''); setHasMore(true); void load(true); };
    window.addEventListener('atlas:memories-updated', refresh);
    return () => window.removeEventListener('atlas:memories-updated', refresh);
  }, [apiBaseUrl, connected, kind, query]);

  const openSource = async (item: JourneyItem) => {
    if (item.ref) { onOpenRef(item.ref); return; }
    if (item.kind !== 'skill') { onToast(t(`记忆出处：${item.path}`)); return; }
    try {
      const value = await api<{ path: string; text: string }>(apiBaseUrl, `/api/memlib/journey/source?id=${encodeURIComponent(item.id)}`);
      setSource({ id: item.id, path: value.path, text: value.text });
    } catch (reason) { onToast(reason instanceof Error ? reason.message : String(reason)); }
  };

  return <section aria-label={t("学习与记忆 journey")} className="min-h-0">
    <div className="mb-3 flex flex-wrap items-end justify-between gap-3">
      <div className="min-w-0"><h2 className="m-0 text-[15px] font-semibold text-heading">{t(`学习与记忆 Journey`)}</h2><p className="mb-0 mt-1 text-[12px] leading-relaxed text-fg-3">{t(`按时间追踪形成的记忆、经历和经过验证的技能学习，可回到原对话或学习文件。`)}</p></div>
      <div className="flex flex-wrap items-center gap-1.5">
        <input aria-label={t("搜索 Journey")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索学习与记忆")} className="h-8 min-w-0 rounded-lg bg-sunken px-2.5 text-[12.5px] text-fg ring-1 ring-line outline-none placeholder:text-fg-3 focus:ring-brand" />
        <select aria-label={t("筛选 Journey 类型")} value={kind} onChange={(event) => setKind(event.target.value)} className="h-8 rounded-lg bg-sunken px-2 text-[12.5px] text-fg ring-1 ring-line outline-none">
          <option value="">{t(`全部类型`)}</option><option value="memory">{t(`记忆`)}</option><option value="episode">{t(`经历`)}</option><option value="skill">{t(`技能学习`)}</option>
        </select>
      </div>
    </div>
    {error && <p role="alert" className="mb-3 rounded-lg bg-danger-soft px-3 py-2 text-[12px] break-words text-danger">{t(`Journey 读取失败：${error}`)}</p>}
    {!items.length && !loading && <EmptyState icon={<GitBranch size={18} />} title={error ? '暂时无法读取' : '还没有学习或记忆事件'} hint={error ? '后端暂时没有回应，稍后再试。' : '继续使用 Atlas 后，形成的记忆与采纳的技能会出现在这里。'} action={!error ? <Button variant="secondary" onClick={() => void load(true)}>{t(`重新读取`)}</Button> : undefined} />}
    {items.length > 0 && <div className="overflow-hidden rounded-2xl bg-card ring-1 ring-line">{items.map((item) => <article key={item.id} className="border-b border-line px-4 py-3 last:border-0">
      <div className="flex flex-wrap items-center justify-between gap-2"><div className="flex min-w-0 items-center gap-2"><span className="shrink-0 rounded-full bg-brand-soft px-2 py-0.5 text-[10.5px] text-brand">{item.kind === 'skill' ? t("技能学习") : item.kind === 'episode' ? t("经历") : t("记忆")}</span><b className="min-w-0 truncate text-[13px] font-medium text-fg" title={item.title}>{item.title}</b></div><time className="shrink-0 text-[11px] tabular-nums text-fg-3">{new Date(item.at).toLocaleString('zh-CN')}</time></div>
      <p className="mb-2 mt-2 whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{item.text}</p>
      <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-fg-3"><span>{item.source}</span><PathChip value={item.path} className="max-w-[40ch]" /><button type="button" className="text-brand hover:underline" onClick={() => void openSource(item)}>{item.ref ? t("打开原对话出处") : item.kind === 'skill' ? t("打开学习文件") : t("查看记忆出处")}</button></div>
      {source?.id === item.id && <div className="mt-3 rounded-lg bg-sunken p-2.5 ring-1 ring-line"><div className="mb-1 flex items-center justify-between gap-2 text-[11px]"><b className="min-w-0 truncate font-mono font-medium text-fg-2" title={source.path}>{source.path}</b><button type="button" className="shrink-0 rounded-md px-1.5 py-0.5 text-fg-3 hover:bg-hover hover:text-fg" onClick={() => setSource(null)}>{t(`关闭`)}</button></div><pre className="m-0 max-h-72 overflow-auto scroll-contain whitespace-pre-wrap font-mono text-[11.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{source.text}</pre></div>}
    </article>)}</div>}
    {items.length > 0 && <div className="mt-3 text-center">{loading && <LoaderCircle size={15} className="mr-1 inline animate-spin text-fg-3" aria-hidden="true" />}<Button variant="ghost" disabled={loading || !hasMore} onClick={() => void load()}>{loading ? t("正在读取…") : hasMore ? t("加载更早事件") : t("已到最早记录")}</Button></div>}
  </section>;
}