import { t as tr } from '../../services/i18n';
import { isImeComposing, isSubmitEnter } from '../../ui/inputModality';
/**
 * 记忆库三页（docs/memory/PLAN-V1.md）：今天 / 人和事 / 变动记录。
 * 数据来自 /api/memlib/*；底层是 data/memory 下的 Markdown + git，每条都能改、能忘掉、能撤销。
 */
import { useCallback, useEffect, useState } from 'react';
import { BookOpen, BookUser, Check, Database, GitCommitHorizontal, History, LoaderCircle, Pencil, Plus, RefreshCw, Sparkles, Undo2, UserRound, X } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { ConfirmButton, EmptyState, PathChip } from './common';

export interface MemEntry {
  id: string; text: string; src: string; at: string; until?: string;
  quote?: string; ended?: string; why?: string; key?: string;
  outcome?: string; steps?: string[]; verified?: boolean;
}
interface MemPage {
  path: string; title: string; kind: string; aliases: string[];
  current: MemEntry[]; history: MemEntry[]; notes: string[];
}
interface PageSummary { path: string; title: string; kind: string; aliases: string[]; count: number; history: number; updated: string }
interface ChangeFile { path: string; added: string[]; removed: string[]; ended: string[] }
interface Change { sha: string; time: number; message: string; files: ChangeFile[] }

type Props = { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; conversationId?: string };

const SRC_TONE: Record<string, string> = {
  你说的: 'bg-ok-soft text-ok',
  你改的: 'bg-brand-soft text-brand',
  推测: 'bg-danger-soft text-danger',
  它自己: 'bg-sunken text-fg-3',
};

const day = (iso?: string) => (iso ? iso.slice(0, 10) : '');
const clock = (unix: number) => new Date(unix * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const pageName = (path: string) => path.replace(/\.md$/, '').replace(/^(人|事)\//, '');

const INPUT = 'h-8 min-w-0 rounded-lg bg-sunken px-2 text-[12.5px] text-fg ring-1 ring-line outline-none focus:ring-brand';

function SrcChip({ src }: { src: string }) {
  const tone = SRC_TONE[src] ?? 'bg-sunken text-fg-3';
  return <span className={`mr-1.5 inline-flex items-center whitespace-nowrap rounded-full px-1.5 py-px text-[11px] ${tone}`}>{src || tr(tr(tr(tr(tr(tr(tr("来源不明")))))))}</span>;
}

function useLoad<T>(fn: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const load = useCallback(async () => {
    setLoading(true);
    try { setData(await fn()); setError(''); }
    catch (exc) { setError(exc instanceof Error ? exc.message : String(exc)); }
    finally { setLoading(false); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(() => { void load(); }, [load]);
  return { data, error, loading, load };
}

function LoadingState() {
  return <div role="status" className="grid place-items-center gap-2 rounded-2xl bg-card py-10 text-[12.5px] text-fg-3 ring-1 ring-line"><LoaderCircle size={18} className="animate-spin" /><span>{tr(tr(tr(tr(tr(tr(tr(`正在读取…`)))))))}</span></div>;
}

/** 一条记忆：文字 + 来源 + 原话；可以就地改、忘掉。 */
function EntryRow({ entry, apiBaseUrl, onChanged, onToast, past = false }: {
  entry: MemEntry; apiBaseUrl: string; onChanged: () => void; onToast: (t: string) => void; past?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(entry.text);
  const [busy, setBusy] = useState(false);
  const save = async () => {
    if (!text.trim() || text.trim() === entry.text) { setEditing(false); return; }
    setBusy(true);
    try {
      await api(apiBaseUrl, '/api/memlib/entry', { method: 'POST', json: { id: entry.id, text: text.trim() } });
      onToast(tr(tr(tr(tr(tr(tr(tr("已改好，下一轮对话就按这个来"))))))));
      setEditing(false);
      onChanged();
    } catch (exc) { onToast(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const forget = async () => {
    setBusy(true);
    try {
      const report = await api<{ diary_pages: number; history: { rewritten: boolean; error?: string } }>(
        apiBaseUrl, '/api/memlib/forget', { method: 'POST', json: { id: entry.id } },
      );
      const history = report.history.error
        ? `历史记录没改成（${report.history.error}）`
        : report.history.rewritten ? '历史记录也已改写' : '历史里本来就没有';
      onToast(tr(tr(tr(tr(tr(tr(tr(`已忘掉：页面、日记${report.diary_pages}页、${history}。没覆盖：原始聊天记录。`))))))));
      onChanged();
    } catch (exc) { onToast(exc instanceof Error ? exc.message : String(exc)); }
    finally { setBusy(false); }
  };
  const meta = [
    entry.quote ? `原话「${entry.quote}」` : '',
    past ? `${day(entry.ended)} ${entry.why ?? ''}` : `${day(entry.at)} 记下`,
    !past && entry.until ? `到 ${entry.until.slice(0, 16).replace('T', ' ')} 为止` : '',
  ].filter(Boolean).join(' · ');
  return <div className="fact">
    <div className={`min-w-0 ${past ? 'opacity-60' : ''}`}>
      {editing
        ? <div className="flex items-center gap-1.5">
          <input autoFocus value={text} aria-label={tr("修改记忆内容")} onChange={(e) => setText(e.target.value)} className={`${INPUT} flex-1`}
            onKeyDown={(e) => { if (e.defaultPrevented || isImeComposing(e)) return; if (isSubmitEnter(e)) void save(); if (e.key === 'Escape') { e.preventDefault(); setEditing(false); } }} />
          <button type="button" className="grid size-8 shrink-0 place-items-center rounded-lg text-fg-2 pressable hover:bg-hover hover:text-fg" aria-label={tr("保存")} disabled={busy} onClick={() => void save()}><Check size={15} /></button>
          <button type="button" className="grid size-8 shrink-0 place-items-center rounded-lg text-fg-2 pressable hover:bg-hover hover:text-fg" aria-label={tr("取消")} onClick={() => { setText(entry.text); setEditing(false); }}><X size={15} /></button>
        </div>
        : <div className="text-[13px] leading-relaxed text-fg"><SrcChip src={entry.src} />{entry.text}</div>}
      <small className="tabular-nums">{meta}</small>
    </div>
    {!editing && <div className="flex shrink-0 items-center gap-1">
      {!past && <Button variant="ghost" disabled={busy} onClick={() => setEditing(true)}><Pencil size={13} />改</Button>}
      <ConfirmButton label={tr("忘掉")} confirm={tr("确认忘掉")} disabled={busy} onConfirm={() => void forget()} />
    </div>}
  </div>;
}

function AddRow({ path, apiBaseUrl, conversationId, onChanged, onToast }: { path: string; apiBaseUrl: string; conversationId?: string; onChanged: () => void; onToast: (t: string) => void }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const submit = async () => {
    if (!text.trim()) return;
    try {
      if (!conversationId) throw new Error(tr(tr(tr(tr(tr(tr(tr("先打开一段对话，再添加有出处的记忆。"))))))));
      const messages = await api<Array<{ id?: string; role?: string }>>(apiBaseUrl,
        `/api/conversations/${encodeURIComponent(conversationId)}/messages?limit=30`);
      const source = messages.slice().reverse().find((row) => row.role === 'user' && row.id);
      if (!source?.id) throw new Error(tr(tr(tr(tr(tr(tr(tr("当前对话还没有用户消息，无法建立记忆出处。"))))))));
      await api(apiBaseUrl, '/api/memlib/add', { method: 'POST', json: {
        path, text: text.trim(), session: conversationId, ref: `${conversationId}@${source.id}`,
      } });
      setText(''); setOpen(false); onToast(tr(tr(tr(tr(tr(tr(tr("已加上")))))))); onChanged();
    } catch (exc) { onToast(exc instanceof Error ? exc.message : String(exc)); }
  };
  if (!open) return <Button variant="ghost" onClick={() => setOpen(true)}><Plus size={13} />{tr(tr(tr(tr(tr(tr(tr("加一条")))))))}</Button>;
  return <div className="mt-1.5 flex items-center gap-1.5">
    <input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder={tr("写下要它记住的事")} aria-label={tr("要它记住的事")} className={`${INPUT} flex-1`}
      onKeyDown={(e) => { if (e.defaultPrevented || isImeComposing(e)) return; if (isSubmitEnter(e)) void submit(); if (e.key === 'Escape') { e.preventDefault(); setOpen(false); } }} />
    <Button variant="primary" onClick={() => void submit()}>{tr(tr(tr(tr(tr(tr(tr(`加上`)))))))}</Button>
    <Button variant="ghost" onClick={() => setOpen(false)}>{tr(tr(tr(tr(tr(tr(tr(`取消`)))))))}</Button>
  </div>;
}

function PageBlock({ page, apiBaseUrl, conversationId, onChanged, onToast, emptyText }: {
  page: MemPage; apiBaseUrl: string; conversationId?: string; onChanged: () => void; onToast: (t: string) => void; emptyText: string;
}) {
  const [showHistory, setShowHistory] = useState(false);
  return <>
    {page.current.length
      ? <div className="list">{page.current.map((e) => <EntryRow key={e.id} entry={e} apiBaseUrl={apiBaseUrl} onChanged={onChanged} onToast={onToast} />)}</div>
      : <EmptyState icon={<BookOpen size={18} />} title={tr("这一页还是空的")} hint={emptyText} />}
    <div className="mb-1 mt-2 flex flex-wrap items-center gap-1.5">
      <AddRow path={page.path} apiBaseUrl={apiBaseUrl} conversationId={conversationId} onChanged={onChanged} onToast={onToast} />
      {page.history.length > 0 && <Button variant="ghost" aria-pressed={showHistory} onClick={() => setShowHistory((v) => !v)}>
        <History size={13} />{showHistory ? tr(tr(tr(tr(tr(tr(tr("收起历史"))))))) : tr(tr(tr(tr(tr(tr(tr(`历史 ${page.history.length}`)))))))}
      </Button>}
    </div>
    {showHistory && <div className="list">{page.history.map((e) => <EntryRow key={e.id} entry={e} past apiBaseUrl={apiBaseUrl} onChanged={onChanged} onToast={onToast} />)}</div>}
  </>;
}

function ChangeCard({ change, apiBaseUrl, onChanged, onToast }: { change: Change; apiBaseUrl: string; onChanged?: () => void; onToast: (t: string) => void }) {
  const undo = async () => {
    try {
      await api(apiBaseUrl, '/api/memlib/revert', { method: 'POST', json: { sha: change.sha } });
      onToast(tr(tr(tr(tr(tr(tr(tr("已撤销这次变动")))))))); onChanged?.();
    } catch (exc) { onToast(exc instanceof Error ? exc.message : String(exc)); }
  };
  return <div className="fact items-start">
    <div className="min-w-0">
      <div className="text-[13px] font-medium text-fg">{change.message}</div>
      {change.files.map((f) => <div key={f.path} className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[12px]">
        <span className="shrink-0 text-fg-3">{pageName(f.path)}：</span>
        {f.added.map((t) => <span key={`+${t}`} className="text-ok">＋{t}</span>)}
        {f.ended.map((t) => <span key={`~${t}`} className="text-fg-3">{tr(tr(tr(tr(tr(tr(tr(`→ 历史：${t}`)))))))}</span>)}
        {f.removed.map((t) => <span key={`-${t}`} className="text-danger line-through">{t}</span>)}
      </div>)}
      <small className="tabular-nums"><span>{clock(change.time)}</span> · <span className="font-mono text-[11px]">{change.sha.slice(0, 7)}</span></small>
    </div>
    {onChanged && <ConfirmButton label={tr("撤销")} confirm={tr("确认撤销")} onConfirm={() => void undo()} />}
  </div>;
}

export function TodayView({ apiBaseUrl, connected, onToast, conversationId }: Props) {
  const today = useLoad(() => api<{ changes: Change[]; now: MemPage; turns: number; episodes: MemEntry[] }>(apiBaseUrl, '/api/memlib/today'), [apiBaseUrl, connected]);
  const me = useLoad(() => api<MemPage>(apiBaseUrl, `/api/memlib/page?path=${encodeURIComponent('我.md')}`), [apiBaseUrl, connected]);
  const self = useLoad(() => api<MemPage>(apiBaseUrl, `/api/memlib/page?path=${encodeURIComponent('它自己.md')}`), [apiBaseUrl, connected]);
  const reload = () => { void today.load(); void me.load(); void self.load(); };
  if (!connected) return <EmptyState icon={<Database size={18} />} title={tr("记忆服务未连接")} hint={tr("等待 Atlas 后端连接后读取今天的记忆。")} />;
  const error = today.error || me.error || self.error;
  if (error) return <div className="error-note" role="alert"><span>{tr(tr(tr(tr(tr(tr(tr(`读取失败：${error}`)))))))}</span><Button variant="ghost" onClick={reload}>{tr(tr(tr(tr(tr(tr(tr(`重试`)))))))}</Button></div>;
  if (!today.data || !me.data || !self.data) return <LoadingState />;
  const { changes, now, turns, episodes } = today.data;
  return <section aria-label={tr("今天")}>
    <div className="mb-1 flex flex-wrap items-center gap-2">
      <p className="m-0 mr-auto min-w-0 text-[12.5px] leading-relaxed text-fg-3">{tr(tr(tr(tr(tr(tr(tr("今天聊了")))))))} <span className="tabular-nums">{turns}</span> {tr(tr(tr(tr(tr(tr(tr("轮，记忆变动")))))))} <span className="tabular-nums">{changes.length}</span> {tr(tr(tr(tr(tr(tr(tr("次。下面每一条都会自动带进对话；不对就直接改或忘掉。")))))))}</p>
      <Button variant="ghost" onClick={reload}><RefreshCw size={14} className={today.loading ? 'animate-spin' : undefined} />{tr(tr(tr(tr(tr(tr(tr("刷新")))))))}</Button>
    </div>
    <h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`今天的变动`)))))))}</h3>
    {changes.length
      ? <div className="list">{changes.map((c) => <ChangeCard key={c.sha} change={c} apiBaseUrl={apiBaseUrl} onToast={onToast} />)}</div>
      : <EmptyState icon={<Sparkles size={18} />} title={tr("今天还没有新记下的事")} hint={tr("聊几轮之后，它记下的内容会出现在这里。")} />}
    <h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`进行中 / 有时限的事`)))))))}</h3>
    <PageBlock page={now} apiBaseUrl={apiBaseUrl} conversationId={conversationId} onChanged={reload} onToast={onToast} emptyText={tr("没有进行中的事。你提到面试、出差、要办的事时，它会记在这里，到时间自动移到历史。")} />
    <h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`关于你`)))))))}</h3>
    <PageBlock page={me.data} apiBaseUrl={apiBaseUrl} conversationId={conversationId} onChanged={reload} onToast={onToast} emptyText={tr("还没有记下关于你的事。聊天时说起自己的情况、偏好或计划，它会自动记住。")} />
    <h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`它自己`)))))))}</h3>
    <PageBlock page={self.data} apiBaseUrl={apiBaseUrl} conversationId={conversationId} onChanged={reload} onToast={onToast} emptyText={tr("它对自己的记录（表过的态、犯过的错）。第一版只能由你来写。")} />
    {episodes.length > 0 && <>
      <h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`今天做过的事`)))))))}</h3>
      <div className="list">{episodes.map((entry) => <div key={entry.id} className="border-t border-line first:border-t-0">
        <EntryRow entry={entry} apiBaseUrl={apiBaseUrl} onChanged={reload} onToast={onToast} />
        <small className="block px-4 pb-2 text-[11.5px] text-fg-3">
          {entry.outcome}{entry.verified ? tr(tr(tr(tr(tr(tr(tr(" · 已验证"))))))) : ''}
        </small>
      </div>)}</div>
    </>}
  </section>;
}

export function PeopleView({ apiBaseUrl, connected, onToast, conversationId }: Props) {
  const overview = useLoad(() => api<{ pages: PageSummary[]; root: string }>(apiBaseUrl, '/api/memlib/overview'), [apiBaseUrl, connected]);
  const [selected, setSelected] = useState('');
  const pages = (overview.data?.pages ?? []).filter((p) => p.kind === 'person' || p.kind === 'thing');
  const active = selected || pages[0]?.path || '';
  const page = useLoad(
    () => (active ? api<MemPage>(apiBaseUrl, `/api/memlib/page?path=${encodeURIComponent(active)}`) : Promise.resolve(null)),
    [apiBaseUrl, active, connected],
  );
  const [aliasText, setAliasText] = useState('');
  useEffect(() => { setAliasText((page.data?.aliases ?? []).join('、')); }, [page.data]);
  const saveAliases = async () => {
    try {
      await api(apiBaseUrl, '/api/memlib/aliases', { method: 'POST', json: { path: active, aliases: aliasText.split(/[、,，]/) } });
      onToast(tr(tr(tr(tr(tr(tr(tr("别名已保存")))))))); void page.load(); void overview.load();
    } catch (exc) { onToast(exc instanceof Error ? exc.message : String(exc)); }
  };
  if (!connected) return <EmptyState icon={<Database size={18} />} title={tr("记忆服务未连接")} hint={tr("等待 Atlas 后端连接后读取人和事。")} />;
  if (overview.error) return <div className="error-note" role="alert"><span>{tr(tr(tr(tr(tr(tr(tr(`读取失败：${overview.error}`)))))))}</span></div>;
  if (!overview.data) return <LoadingState />;
  if (!pages.length) return <EmptyState icon={<BookUser size={18} />} title={tr("还没有记下任何人或事")} hint={tr("聊天时提到家人、同事、朋友或项目，它会给每个人、每件事建一页。")} action={<Button variant="secondary" onClick={() => void overview.load()}>{tr(tr(tr(tr(tr(tr(tr(`重新读取`)))))))}</Button>} />;
  const people = pages.filter((p) => p.kind === 'person');
  const things = pages.filter((p) => p.kind === 'thing');
  const item = (p: PageSummary) => <button type="button" key={p.path} className="row grid-cols-[minmax(0,1fr)_auto]" aria-selected={p.path === active} onClick={() => setSelected(p.path)}>
    <div className="min-w-0"><p>{p.title}</p><small>{p.aliases.length ? tr(tr(tr(tr(tr(tr(tr(`也叫 ${p.aliases.join('、')}`))))))) : tr(tr(tr(tr(tr(tr(tr(`${p.count} 条`)))))))}</small></div>
    <small className="tabular-nums">{p.count}</small>
  </button>;
  return <section aria-label={tr("人和事")} className="grid gap-4 lg:grid-cols-[minmax(160px,220px)_minmax(0,1fr)] lg:items-start">
    <div className="min-w-0">
      {people.length > 0 && <><h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`人`)))))))}</h3><div className="list">{people.map(item)}</div></>}
      {things.length > 0 && <><h3 className="cap">{tr(tr(tr(tr(tr(tr(tr(`事`)))))))}</h3><div className="list">{things.map(item)}</div></>}
    </div>
    <div className="min-w-0">
      {page.data && <>
        <h2 className="m-0 mb-1.5 flex items-center gap-2 text-[15px] font-semibold text-heading"><UserRound size={17} className="text-brand" />{page.data.title}</h2>
        <div className="mb-2.5 flex flex-wrap items-center gap-2">
          <PathChip value={page.data.path} className="max-w-[28ch]" />
          <span className="text-[11.5px] text-fg-3">{tr(tr(tr(tr(tr(tr(tr(`别名`)))))))}</span>
          <input value={aliasText} onChange={(e) => setAliasText(e.target.value)} placeholder={tr("用顿号分开，比如：王总、王建国")} aria-label={tr("别名")} className={`${INPUT} flex-1`} />
          <Button variant="ghost" onClick={() => void saveAliases()}>{tr(tr(tr(tr(tr(tr(tr(`保存`)))))))}</Button>
        </div>
        <PageBlock page={page.data} apiBaseUrl={apiBaseUrl} conversationId={conversationId} onChanged={() => { void page.load(); void overview.load(); }} onToast={onToast} emptyText={tr("这一页现在是空的。")} />
      </>}
    </div>
  </section>;
}

export function LibChangesView({ apiBaseUrl, connected, onToast, sourceFilter = [] }: Props & { sourceFilter?: string[] }) {
  const [diary, setDiary] = useState(false);
  const changes = useLoad(() => api<{ changes: Change[] }>(apiBaseUrl, `/api/memlib/changes?limit=100&diary=${diary ? 1 : 0}`), [apiBaseUrl, connected, diary]);
  if (!connected) return <EmptyState icon={<Database size={18} />} title={tr("记忆服务未连接")} hint={tr("等待 Atlas 后端连接后读取变动记录。")} />;
  return <section aria-label={tr("变动记录")}>
    <div className="mb-2 flex flex-wrap items-center gap-2">
      <p className="m-0 mr-auto min-w-0 text-[12.5px] leading-relaxed text-fg-3">{tr(tr(tr(tr(tr(tr(tr(`每次变动都是记忆库里的一次 git 提交，可以撤销。`)))))))}</p>
      <Button variant={diary ? 'secondary' : 'ghost'} aria-pressed={diary} onClick={() => setDiary((v) => !v)}><GitCommitHorizontal size={14} />{diary ? tr(tr(tr(tr(tr(tr(tr("隐藏日记提交"))))))) : tr(tr(tr(tr(tr(tr(tr("显示日记提交")))))))}</Button>
      <Button variant="ghost" onClick={() => void changes.load()}><RefreshCw size={14} className={changes.loading ? 'animate-spin' : undefined} />{tr(tr(tr(tr(tr(tr(tr("刷新")))))))}</Button>
    </div>
    {changes.error && <div className="error-note" role="alert"><span>{tr(tr(tr(tr(tr(tr(tr(`读取失败：${changes.error}`)))))))}</span></div>}
    {!changes.data && !changes.error && <LoadingState />}
    {changes.data && (() => {
      const visible = changes.data.changes.filter((change) => !sourceFilter.length || sourceFilter.some((source) => {
        const names: Record<string, string[]> = { '你说的': ['said', '你说的', '记下'], '你改的': ['edited', '你改的', '修改'], '推测': ['guess', '推测'], '经历': ['episode', '经历'], '整理': ['dream', '整理'], '原对话': ['raw', '原对话', '对话'] };
        return (names[source] ?? [source]).some((name) => change.message.toLocaleLowerCase().includes(name.toLocaleLowerCase()));
      }));
      return visible.length
        ? <div className="list">{visible.map((c) => <ChangeCard key={c.sha} change={c} apiBaseUrl={apiBaseUrl} onChanged={() => void changes.load()} onToast={onToast} />)}</div>
        : <EmptyState icon={<Undo2 size={18} />} title={sourceFilter.length ? '没有符合来源筛选的变动' : '还没有变动'} hint={sourceFilter.length ? '换个来源筛选，或清除筛选再看。' : '聊几轮之后，这里会列出它每次记下、改掉、忘掉了什么。'} action={<Button variant="secondary" onClick={() => void changes.load()}>{tr(tr(tr(tr(tr(tr(tr(`重新读取`)))))))}</Button>} />;
    })()}
  </section>;
}