import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Boxes, Download, FolderPlus, Inbox, Layers, Library, LoaderCircle, Pencil, Search, Sparkles, Store, Trash2, Wand2, Wrench, X } from 'lucide-react';
import { Button } from '../ui/Button';
import { Dialog } from '../ui/Dialog';
import { cn } from '../ui/cn';
import { libraryApi, type LibraryItem, type LibraryKind, type LibrarySnapshot, type OrganizeReport } from '../services/libraryApi';
import ScenarioBundlesPanel from './ScenarioBundlesPanel';

const ALL = '__all__';
const UNSORTED = '__unsorted__';
const PAGE = 150;
const BY_LABEL: Record<string, string> = localizeTable({ manual: '手动', declared: '自带', rule: '规则', model: '模型', fallback: '兜底' });
const field = 'h-9 rounded-lg bg-sunken px-2.5 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const surface = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
const codeChip = 'inline-block max-w-full rounded-md bg-code px-1.5 py-0.5 align-middle font-mono text-[12px] leading-5 text-fg-2 [overflow-wrap:anywhere]';
const readKind = (): LibraryKind => { try { return localStorage.getItem('atlas.library.kind') === 'tool' ? 'tool' : 'skill'; } catch { return 'skill'; } };

/**
 * 技能与工具库：所有技能 / 工具按分类摆放。新加进来的先进「未整理」，点「一键整理」自动归类，
 * 放不进已有分类的会新建分类；手动改过分类的条目以后整理也不会被挪动。
 */
export default function LibraryPage({ apiBaseUrl, connected, onToast, market, onApplySkills, onRemoveSkills }: { apiBaseUrl: string; connected: boolean; onToast: (text: string) => void; market?: ReactNode; onApplySkills: (names: string[]) => void; onRemoveSkills: (names: string[]) => void }) {
  const api = useMemo(() => libraryApi(apiBaseUrl), [apiBaseUrl]);
  const [kind, setKind] = useState<LibraryKind>(readKind);
  const [showMarket, setShowMarket] = useState(false);
  const [showBundles, setShowBundles] = useState(false);
  const [data, setData] = useState<LibrarySnapshot | null>(null);
  const [loading, setLoading] = useState(connected);
  const [category, setCategory] = useState<string>(ALL);
  const [query, setQuery] = useState('');
  const [status, setStatus] = useState<'all' | 'installed' | 'available'>('all');
  const [limit, setLimit] = useState(PAGE);
  const [organizing, setOrganizing] = useState(false);
  const [report, setReport] = useState<OrganizeReport | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [installing, setInstalling] = useState<string | null>(null);
  const [envFor, setEnvFor] = useState<LibraryItem | null>(null);

  const [loadError, setLoadError] = useState('');
  const refresh = useCallback(() => {
    setLoading(true);
    setLoadError('');
    return api.snapshot(kind).then(setData).catch((cause: Error) => setLoadError(cause.message)).finally(() => setLoading(false));
  }, [api, kind]);
  useEffect(() => { if (connected) void refresh(); }, [connected, refresh]);
  useEffect(() => { try { localStorage.setItem('atlas.library.kind', kind); } catch { /* storage unavailable */ } setCategory(ALL); setLimit(PAGE); }, [kind]);
  useEffect(() => setLimit(PAGE), [category, query, status]);

  const items = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (data?.items ?? []).filter((item) =>
      (category === ALL || (category === UNSORTED ? !item.category : item.category === category))
      && (status === 'all' || item.status === status)
      && (!needle || `${item.name} ${item.title ?? ''} ${item.description} ${item.tags.join(' ')}`.toLowerCase().includes(needle)));
  }, [data, category, query, status]);

  const organize = async (full: boolean) => {
    setOrganizing(true);
    try {
      const result = await api.organize(full);
      setReport(result);
      await refresh();
      if (result.model_error) onToast(t(`模型分类失败，已用规则兜底：${result.model_error}`));
    } catch (cause) { onToast((cause as Error).message); }
    finally { setOrganizing(false); }
  };

  const assign = async (item: LibraryItem, target: string) => {
    try { await api.assign(item.key, target || null); await refresh(); } catch (cause) { onToast((cause as Error).message); }
  };

  const install = async (item: LibraryItem, env: Record<string, string> = {}) => {
    if (item.type === 'tool' && (item.env_required?.length ?? 0) > 0 && !Object.keys(env).length) { setEnvFor(item); return; }
    setInstalling(item.key);
    try {
      if (item.type === 'skill') await api.installSkill(item.name);
      else { const res = await api.installTool(item.name, env); onToast(t(`已安装 ${item.name}，带来 ${res.tool_count} 个工具`)); }
      setEnvFor(null);
      await refresh();
    } catch (cause) { onToast((cause as Error).message); }
    finally { setInstalling(null); }
  };

  const addCategory = async () => {
    const name = window.prompt('新分类的名字');
    if (!name?.trim()) return;
    try { const row = await api.addCategory(name.trim()); await refresh(); setCategory(row.id); } catch (cause) { onToast((cause as Error).message); }
  };
  const renameCategory = async (categoryId: string, current: string) => {
    const name = window.prompt('改成什么名字', current);
    if (!name?.trim() || name.trim() === current) return;
    try { await api.renameCategory(categoryId, name.trim()); await refresh(); } catch (cause) { onToast((cause as Error).message); }
  };
  const deleteCategory = async (categoryId: string, name: string) => {
    if (!window.confirm(t(`删除分类「${name}」？里面的条目会回到「未整理」，下次一键整理重新归类。`))) return;
    try { await api.deleteCategory(categoryId); setCategory(ALL); await refresh(); } catch (cause) { onToast((cause as Error).message); }
  };

  const categories = (data?.categories ?? []).filter((row) => row.count > 0 || !row.builtin);
  const hidden = (data?.categories.length ?? 0) - categories.length;
  const label = kind === 'skill' ? '技能' : '工具';
  const mode = showMarket && market ? 'market' : showBundles ? 'bundles' : 'library';

  const railTab = (active: boolean) => cn('flex h-8 min-w-0 items-center gap-1.5 rounded-lg px-2 text-left text-[12.5px]', active ? 'bg-raised font-medium text-heading shadow-sm' : 'text-fg-3 hover:bg-hover hover:text-fg');
  const RailIcon = ({ icon: Icon, active }: { icon: typeof Library; active: boolean }) => <Icon size={14} className={cn('shrink-0', active ? 'text-brand' : 'text-fg-3')} />;

  const rail = <aside className="flex min-w-0 flex-col gap-3 lg:sticky lg:top-0">
    <div className={cn('grid gap-1 p-1', market ? 'grid-cols-2' : 'grid-cols-3', 'rounded-xl bg-sunken ring-1 ring-line')} role="group" aria-label={t("技能与工具分区")}>
      {(['skill', 'tool'] as const).map((value) => {
        const active = mode === 'library' && kind === value;
        return <button key={value} type="button" aria-pressed={active} onClick={() => { setKind(value); setShowMarket(false); setShowBundles(false); }} className={railTab(active)}>
          <RailIcon icon={value === 'skill' ? Library : Wrench} active={active} />
          <span className="truncate">{value === 'skill' ? t("技能库") : t("工具库")}</span>
        </button>;
      })}
      {market && <button type="button" aria-pressed={mode === 'market'} onClick={() => { setShowMarket(true); setShowBundles(false); }} title={t("在线搜索、安装、更新技能（外部技能先过安全复核）")} className={railTab(mode === 'market')}>
        <RailIcon icon={Store} active={mode === 'market'} /><span className="truncate">{t(`技能市场`)}</span>
      </button>}
      <button type="button" aria-pressed={mode === 'bundles'} onClick={() => { setShowBundles(true); setShowMarket(false); }} className={railTab(mode === 'bundles')}>
        <RailIcon icon={Boxes} active={mode === 'bundles'} /><span className="truncate">{t(`场景包`)}</span>
      </button>
    </div>

    {mode === 'library' ? <div className={cn(surface, 'flex min-w-0 flex-col p-1')}>
      <div className="grid min-w-0 content-start gap-0.5">
        <CategoryRow icon={Layers} active={category === ALL} name={t(`全部${label}`)} count={data?.items.length ?? 0} onClick={() => setCategory(ALL)} />
        {(data?.unorganized ?? 0) > 0 && <CategoryRow icon={Inbox} active={category === UNSORTED} name={t("未整理")} count={data?.unorganized ?? 0} warn onClick={() => setCategory(UNSORTED)} />}
        <div className="mx-1 my-1 h-px bg-line" />
        {categories.map((row) => <CategoryRow key={row.id} active={category === row.id} name={row.name} count={row.count} title={row.description}
          isNew={!row.builtin} onClick={() => setCategory(row.id)}
          onRename={() => void renameCategory(row.id, row.name)} onDelete={row.id === 'other' ? undefined : () => void deleteCategory(row.id, row.name)} />)}
        {hidden > 0 && <p className="m-0 px-2.5 pb-1 pt-1 text-[11px] text-fg-3">{t(`另有 ${hidden} 个空的内置分类未显示`)}</p>}
      </div>
      <div className="mt-1 border-t border-line px-1 pt-1">
        <Button size="sm" variant="ghost" className="w-full justify-start" onClick={() => void addCategory()} disabled={!connected}><FolderPlus />{t("新建分类")}</Button>
      </div>
    </div> : <p className="m-0 px-1 text-[11.5px] leading-relaxed text-fg-3">
      {mode === 'market' ? t("从在线市场搜索和安装技能。装好的技能会出现在「技能库」里，点「一键整理」归类。") : t("按场景组合技能、记忆集合和可选工具配置；加载后可随时卸载。")}
    </p>}
  </aside>;

  return <div className="screen page"><div className="page-inner">
    <header className="page-head">
      <div>
        <h1>{t(`技能与工具`)}</h1>
        <p>{t(`技能、工具、市场与场景包集中在这里：新条目先进「未整理」，再一键归到合适的分类。`)}</p>
      </div>
    </header>

    <div className="page-split items-start">
      {rail}

      {mode === 'market' && market ? <div className="min-w-0">{market}</div> : mode === 'bundles'
        ? <div className="min-w-0"><ScenarioBundlesPanel apiBaseUrl={apiBaseUrl} onToast={onToast} onApplySkills={onApplySkills} onRemoveSkills={onRemoveSkills} /></div>
        : <section className={cn(surface, 'min-w-0 overflow-hidden')} aria-label={t(`${label}库`)}>
          <header className="flex flex-wrap items-end gap-2 border-b border-line px-4 py-3">
            <div className="min-w-0 flex-1">
              <h2 className="m-0 text-[15px] font-semibold text-heading">{category === ALL ? t(`全部${label}`) : category === UNSORTED ? t("未整理") : data?.categories.find((c) => c.id === category)?.name}</h2>
              <p className="m-0 mt-0.5 text-[11.5px] tabular-nums text-fg-3">{t("已安装")} <span className="text-fg-2">{data?.installed ?? 0}</span> {t("· 库里可装")} <span className="text-fg-2">{data?.available ?? 0}</span> {t("· 未整理")} <span className="text-fg-2">{data?.unorganized ?? 0}</span></p>
            </div>
            <Button variant="ghost" onClick={() => setImportOpen(true)} disabled={!connected}><Inbox />{t("导入")}</Button>
            <Button variant="ghost" onClick={() => void organize(true)} disabled={!connected || organizing}
              title={t("除了手动改过的，全部重新归类一遍（新建分类后想重排时用）")}>{t("全部重排")}</Button>
            <Button variant="primary" onClick={() => void organize(false)} disabled={!connected || organizing}
              title={t("把未整理的技能和工具放进合适的分类；没有合适的分类会自动新建")}>
              {organizing ? <LoaderCircle className="animate-spin" /> : <Wand2 />}{t("一键整理")}</Button>
          </header>

          {report && <div className="mx-4 mt-3 flex items-start gap-2 rounded-lg bg-brand-soft px-3 py-2 text-[12.5px] leading-relaxed text-fg">
            <Sparkles size={14} className="mt-0.5 shrink-0 text-brand" />
            <div className="min-w-0 flex-1">
              {report.assigned
                ? <>{t("归类了")} {report.assigned} {t("条（自带分类")} {report.by_declared}{t("、规则")} {report.by_rule}{t("、模型")} {report.by_model}{t("、兜底")} {report.by_fallback}{t("），用时")} {report.seconds} 秒{report.model === 'off' ? t("（没配模型，只用了规则）") : ''}。</>
                : <>{t("没有需要整理的条目。")}</>}
              {report.new_categories.length > 0 && <> {t("新建分类：")}{report.new_categories.map((c) => c.name).join('、')}。</>}
            </div>
            <button aria-label={t("关闭")} onClick={() => setReport(null)} className="grid size-6 shrink-0 place-items-center rounded-md text-fg-3 transition-[background-color,color] duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg"><X size={14} /></button>
          </div>}

          <div className="flex flex-wrap items-center gap-2 px-4 py-3">
            <label className="field">
              <Search size={14} className="shrink-0 text-fg-3" />
              <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={t(`搜索${label}名字、描述、标签`)} />
            </label>
            <select value={status} onChange={(e) => setStatus(e.target.value as typeof status)} className={cn(field, 'w-auto')} aria-label={t("按安装状态筛选")}>
              <option value="all">{t(`全部`)}</option><option value="installed">{t(`已安装`)}</option><option value="available">{t(`库里可装`)}</option>
            </select>
          </div>

          <div className="border-t border-line">
            {connected && loading && <p role="status" className="m-0 flex items-center gap-2 px-4 py-3 text-[12.5px] text-fg-3"><LoaderCircle size={13} className="animate-spin" />{t("加载中…")}</p>}
            {!connected && !data && <p role="status" className="m-0 px-4 py-4 text-[13px] text-fg-2">{t(`连接 Atlas 后端后即可浏览和整理${label}。`)}</p>}
            {connected && loadError && <div role="alert" className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-[13px] text-danger"><span className="min-w-0 [overflow-wrap:anywhere]">{t(`读取${label}库失败，${loadError}`)}</span><Button variant="secondary" size="sm" onClick={() => void refresh()}>{t(`重试`)}</Button></div>}
            {connected && !loading && !loadError && !items.length && <div className="px-4 py-3">
              <div className="rounded-xl bg-sunken px-4 py-3 text-[12.5px] leading-relaxed text-fg-2">
                {data?.items.length ? t("没有符合条件的条目。") : <><b className="block text-[13px] font-medium text-fg">{t(`库还是空的`)}</b>{t("把网页 GPT 搜罗出的 JSONL 文件放进")} <code className={codeChip} title={data?.inbox}>{data?.inbox}</code>{t("，再点「导入」→「从收件箱导入」，然后「一键整理」。")}</>}
              </div>
            </div>}
            {items.slice(0, limit).map((item) => <ItemRow key={item.key} item={item} categories={data?.categories ?? []}
              installing={installing === item.key} onAssign={(target) => void assign(item, target)} onInstall={() => void install(item)} />)}
            {items.length > limit && <div className="px-4 py-2"><Button size="sm" variant="ghost" onClick={() => setLimit((n) => n + PAGE)}>{t(`再显示 ${Math.min(PAGE, items.length - limit)} 条（共 ${items.length}）`)}</Button></div>}
          </div>
        </section>}
    </div>

    <ImportDialog open={importOpen} onOpenChange={setImportOpen} inbox={data?.inbox ?? ''} api={api} onToast={onToast}
      onDone={async () => { await refresh(); setCategory(UNSORTED); }} />
    <EnvDialog item={envFor} busy={!!installing} onClose={() => setEnvFor(null)} onSubmit={(env) => envFor && void install(envFor, env)} />
  </div></div>;
}

function CategoryRow({ icon: Icon = Layers, name, count, active, warn, isNew, title, onClick, onRename, onDelete }: {
  icon?: typeof Library; name: string; count: number; active: boolean; warn?: boolean; isNew?: boolean; title?: string;
  onClick: () => void; onRename?: () => void; onDelete?: () => void;
}) {
  return <div className={cn('group flex h-8 items-center gap-1 rounded-lg px-2', active ? 'bg-raised shadow-sm' : 'hover:bg-hover')} title={title}>
    <button onClick={onClick} className="flex min-w-0 flex-1 items-center gap-1.5 text-left text-[12.5px] text-fg" aria-current={active ? 'true' : undefined}>
      <Icon size={13} className={cn('shrink-0', active ? 'text-brand' : 'text-fg-3')} />
      <span className="truncate" title={name}>{name}</span>
      {isNew && <span className="shrink-0 rounded bg-brand-soft px-1 text-[10px] text-brand">{t(`新`)}</span>}
    </button>
    {onRename && <button aria-label={t("重命名")} onClick={onRename} className="hidden size-6 shrink-0 place-items-center rounded-md text-fg-3 transition-[background-color,color] duration-150 ease-[var(--ease-out)] group-hover:grid hover:bg-hover hover:text-fg"><Pencil size={11} /></button>}
    {onDelete && <button aria-label={t("删除分类")} onClick={onDelete} className="hidden size-6 shrink-0 place-items-center rounded-md text-fg-3 transition-[background-color,color] duration-150 ease-[var(--ease-out)] group-hover:grid hover:bg-hover hover:text-danger"><Trash2 size={11} /></button>}
    <span className={cn('shrink-0 text-[11px] tabular-nums', warn ? 'font-semibold text-brand' : 'text-fg-3')}>{count}</span>
  </div>;
}

function ItemRow({ item, categories, installing, onAssign, onInstall }: {
  item: LibraryItem; categories: LibrarySnapshot['categories']; installing: boolean; onAssign: (category: string) => void; onInstall: () => void;
}) {
  return <div className="flex items-start gap-3 px-4 py-3 transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]">
    <div className="min-w-0 flex-1">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="min-w-0 truncate font-mono text-[12.5px] font-medium text-fg" title={item.name}>{item.name}</span>
        {item.title && <span className="min-w-0 truncate text-[12.5px] text-fg-2" title={item.title}>{item.title}</span>}
        {item.status === 'installed'
          ? <span className="rounded bg-ok-soft px-1 text-[10.5px] text-ok">{t(`已安装`)}</span>
          : <span className="rounded bg-sunken px-1 text-[10.5px] text-fg-3">{t(`库里可装`)}</span>}
        {item.kind === 'mcp' && <span className="rounded bg-sunken px-1 text-[10.5px] text-fg-3">MCP{item.server ? ` · ${item.server}` : ''}</span>}
        {item.official && <span className="rounded bg-brand-soft px-1 text-[10.5px] text-brand">{t(`官方`)}</span>}
        {item.windows === false && <span className="rounded bg-danger-soft px-1 text-[10.5px] text-danger">{t(`不支持 Windows`)}</span>}
      </div>
      <p className="m-0 mt-1 line-clamp-2 text-[12px] leading-relaxed text-fg-2">{item.description}</p>
      <p className="m-0 mt-1 flex flex-wrap gap-x-2 gap-y-0.5 text-[11px] text-fg-3">
        {item.source && <span className="min-w-0 break-words">{item.source}</span>}
        {item.stars != null && <span className="tabular-nums">★ {item.stars}</span>}
        {item.last_updated && <span className="tabular-nums">{t(`更新于 ${item.last_updated}`)}</span>}
        {item.env_required && item.env_required.length > 0 && <span>{t(`需要 ${item.env_required.join('、')}`)}</span>}
        {item.homepage && <a href={item.homepage} target="_blank" rel="noreferrer" className="text-brand hover:underline" title={item.homepage}>{t(`主页`)}</a>}
      </p>
    </div>
    <div className="flex shrink-0 flex-col items-end gap-1.5">
      <select value={item.category ?? ''} onChange={(e) => onAssign(e.target.value)} className="max-w-[150px] rounded-lg bg-sunken px-2 py-1 text-[12px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] outline-none focus:shadow-[inset_0_0_0_1px_var(--brand)]"
        aria-label={t(`${item.name} 的分类`)}
        title={item.assigned_by ? `归类方式：${BY_LABEL[item.assigned_by] ?? item.assigned_by}` : '还没整理'}>
        <option value="">{t(`未整理`)}</option>
        {categories.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}
      </select>
      {item.status === 'available' && item.kind !== 'cli' && <Button size="sm" variant="secondary" disabled={installing} onClick={onInstall}
        title={item.type === 'skill' ? '下载到本地；不装也行，Atlas 用到时会自动下载' : '添加为 MCP 服务器'}>
        {installing ? <LoaderCircle className="animate-spin" /> : <Download />}{t("安装")}</Button>}
    </div>
  </div>;
}

function ImportDialog({ open, onOpenChange, inbox, api, onToast, onDone }: {
  open: boolean; onOpenChange: (open: boolean) => void; inbox: string; api: ReturnType<typeof libraryApi>;
  onToast: (text: string) => void; onDone: () => Promise<void>;
}) {
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<string>('');
  const run = async (fromInbox: boolean) => {
    setBusy(true); setResult('');
    try {
      const res = fromInbox ? await api.importInbox() : await api.importText(text);
      setResult(`${fromInbox ? `读了 ${res.files ?? 0} 个文件，` : ''}新增 ${res.added} 条，更新 ${res.updated} 条，库里共 ${res.total} 条。`
        + (res.errors.length ? `\n跳过 ${res.errors.length} 处：\n${res.errors.slice(0, 12).join('\n')}` : ''));
      if (!fromInbox) setText('');
      await onDone();
    } catch (cause) { onToast((cause as Error).message); }
    finally { setBusy(false); }
  };
  return <Dialog open={open} onOpenChange={onOpenChange} label={t("导入技能和工具")} className="w-[min(640px,94vw)]">
    <div className="grid gap-3 p-5">
      <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`导入技能和工具`)}</h2>
      <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t("把网页 GPT 按任务书交付的")} <code className={codeChip}>skills-*.jsonl</code>、<code className={codeChip}>tools-*.jsonl</code> {t("放进收件箱再点「从收件箱导入」，或者直接把内容粘到下面。导入后条目进「未整理」，点「一键整理」归类。")}</p>
      <code className={cn(codeChip, 'block')} title={inbox}>{inbox}</code>
      <textarea value={text} onChange={(e) => setText(e.target.value)} rows={8} placeholder={t("{\"type\": \"skill\", \"name\": \"示例技能\", \"description\": \"一句话说明\"}（每行一条）")}
        className={cn(field, 'h-auto min-h-40 py-2 font-mono text-[12px] leading-[1.6]')} />
      {result && <pre className="m-0 max-h-40 overflow-auto whitespace-pre-wrap rounded-lg bg-sunken p-2.5 text-[12px] text-fg-2 scroll-contain">{result}</pre>}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" onClick={() => onOpenChange(false)}>{t(`关闭`)}</Button>
        <Button variant="secondary" disabled={busy} onClick={() => void run(true)}><Inbox />{t("从收件箱导入")}</Button>
        <Button variant="primary" disabled={busy || !text.trim()} onClick={() => void run(false)}>{t(`${busy ? <LoaderCircle className="animate-spin" /> : null}导入粘贴的内容`)}</Button>
      </div>
    </div>
  </Dialog>;
}

function EnvDialog({ item, busy, onClose, onSubmit }: { item: LibraryItem | null; busy: boolean; onClose: () => void; onSubmit: (env: Record<string, string>) => void }) {
  const [env, setEnv] = useState<Record<string, string>>({});
  useEffect(() => setEnv({}), [item?.key]);
  const keys = item?.env_required ?? [];
  return <Dialog open={!!item} onOpenChange={(open) => { if (!open) onClose(); }} label={t("填写工具需要的密钥")} className="w-[min(480px,94vw)]">
    <div className="grid gap-3 p-5">
      <h2 className="m-0 text-[15px] font-semibold text-heading">{t(`安装 ${item?.name}`)}</h2>
      <p className="m-0 text-[12.5px] text-fg-2">{t(`这个工具需要下面这些环境变量，只保存在本机的 Atlas 配置里。`)}</p>
      {keys.map((key) => <label key={key} className="grid gap-1 text-[12.5px] text-fg-2">{key}
        <input type="password" value={env[key] ?? ''} onChange={(e) => setEnv((m) => ({ ...m, [key]: e.target.value }))} className={field} /></label>)}
      <div className="flex justify-end gap-2">
        <Button variant="ghost" onClick={onClose}>{t(`取消`)}</Button>
        <Button variant="primary" disabled={busy || keys.some((key) => !env[key]?.trim())} onClick={() => onSubmit(env)}>
          {busy ? <LoaderCircle className="animate-spin" /> : <Download />}{t("安装")}</Button>
      </div>
    </div>
  </Dialog>;
}