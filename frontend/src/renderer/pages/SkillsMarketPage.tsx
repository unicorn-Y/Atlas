import { localizeTable, t } from '../services/i18n';
import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { LoaderCircle, RefreshCw, Search, X } from 'lucide-react';
import {
  listInstalledSkills, searchMarket, setSkillEnabled, SOURCE_KIND_LABEL,
  uninstallMarketSkill, type InstalledSkillRecord, type MarketSearchHit, type MarketTap,
  getSkillUsageOverview, removeSkillFromAgent,
  getSkillSourcePolicy, saveSkillSourcePolicy, type SkillSourcePolicy,
} from '../services/skillsMarketApi';
import SkillCard from '../components/skills/SkillCard';
import SkillDetail from '../components/skills/SkillDetail';
import InstalledSkillCard from '../components/skills/InstalledSkillCard';
import UpdatesTab from '../components/skills/UpdatesTab';
import SourcesManager from '../components/skills/SourcesManager';
import SkillDiscoveryPage from './SkillDiscoveryPage';
import { useAtlasStore } from '../store/useAtlasStore';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';

export type SkillsTabId = 'market' | 'installed' | 'updates' | 'discovery' | 'doctor' | 'sources-policy';

const TABS: Array<{ id: SkillsTabId; label: string }> = localizeTable([
  { id: 'market', label: t("市场") },
  { id: 'installed', label: t("已安装") },
  { id: 'updates', label: t("更新") },
  { id: 'discovery', label: t("安全发现") },
  { id: 'doctor', label: t("使用体检") },
  { id: 'sources-policy', label: t("来源策略") },
]);

const field = 'h-9 rounded-lg bg-sunken px-2.5 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const panel = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';

const isTab = (value: unknown): value is SkillsTabId => value === 'market' || value === 'installed' || value === 'updates' || value === 'discovery' || value === 'doctor' || value === 'sources-policy';

/** 侧栏「技能」入口的主页面：市场 / 已安装 / 更新 / 安全发现 / 体检 / 来源策略。 */
export default function SkillsMarketPage({ apiBaseUrl, onToast, onTryInConversation, initialTab = 'market' }: {
  apiBaseUrl: string;
  onToast?: (message: string) => void;
  onTryInConversation?: (name: string) => void;
  initialTab?: SkillsTabId;
}) {
  const activeSkills = useAtlasStore((state) => state.activeSkills);
  const [tab, setTab] = useState<SkillsTabId>(() => (isTab(initialTab) ? initialTab : 'market'));
  const [taps, setTaps] = useState<MarketTap[]>([]);
  const [query, setQuery] = useState('');
  const [sourceFilter, setSourceFilter] = useState('');
  const [hits, setHits] = useState<MarketSearchHit[]>([]);
  const [selected, setSelected] = useState<MarketSearchHit | null>(null);
  const [marketLoading, setMarketLoading] = useState(false);
  const [marketError, setMarketError] = useState('');
  const [installed, setInstalled] = useState<InstalledSkillRecord[]>([]);
  const [installedLoading, setInstalledLoading] = useState(false);
  const [installedError, setInstalledError] = useState('');
  const [busyName, setBusyName] = useState('');
  const [usageRows, setUsageRows] = useState<Awaited<ReturnType<typeof getSkillUsageOverview>>['skills']>([]);
  const [usageError, setUsageError] = useState('');
  const [usageFilter, setUsageFilter] = useState<'all' | 'unused' | 'stale'>('all');
  const [sourcePolicy, setSourcePolicy] = useState<SkillSourcePolicy | null>(null);
  const [overrideName, setOverrideName] = useState('');
  const loadSourcePolicy = useCallback(async () => { try { setSourcePolicy(await getSkillSourcePolicy(apiBaseUrl)); } catch (error) { onToast?.(error instanceof Error ? error.message : '来源策略加载失败'); } }, [apiBaseUrl, onToast]);
  const loadUsage = useCallback(async () => {
    try { setUsageError(''); setUsageRows((await getSkillUsageOverview(apiBaseUrl)).skills); }
    catch (error) { setUsageError(error instanceof Error ? error.message : '技能使用数据读取失败'); }
  }, [apiBaseUrl]);

  const loadMarket = useCallback(async (q: string, source: string) => {
    setMarketLoading(true);
    setMarketError('');
    try {
      setHits(await searchMarket(apiBaseUrl, { q, source }));
    } catch (cause) {
      setMarketError(cause instanceof Error ? cause.message : '技能市场暂时打不开，请稍后重试。');
      setHits([]);
    } finally { setMarketLoading(false); }
  }, [apiBaseUrl]);

  const loadInstalled = useCallback(async () => {
    setInstalledLoading(true);
    setInstalledError('');
    try {
      setInstalled(await listInstalledSkills(apiBaseUrl));
    } catch (cause) {
      setInstalledError(cause instanceof Error ? cause.message : '已安装技能读取失败，可以稍后重试。');
    } finally { setInstalledLoading(false); }
  }, [apiBaseUrl]);

  useEffect(() => { void loadInstalled(); }, [loadInstalled]);
  // 挂载时先拉一份默认市场列表；之后的搜索都由表单提交 / 切换来源触发。
  useEffect(() => { void loadMarket('', ''); }, [loadMarket]);

  const submitSearch = (event: FormEvent) => { event.preventDefault(); void loadMarket(query, sourceFilter); };
  const refreshAll = async () => { await Promise.all([loadMarket(query, sourceFilter), loadInstalled()]); onToast?.('技能列表已刷新'); };

  const changeFilter = (next: string) => { setSourceFilter(next); void loadMarket(query, next); };

  const toggleInstalled = async (name: string, enabled: boolean) => {
    setBusyName(name);
    try {
      // 后端尚未实现时会返回 false：开关照常生效，并温和提示，不阻塞界面。
      const applied = await setSkillEnabled(apiBaseUrl, name, enabled);
      setInstalled((current) => current.map((item) => item.name === name ? { ...item, enabled } : item));
      if (!applied) onToast?.('当前后端版本还不支持启用开关，先记住你的选择');
      else onToast?.(enabled ? `已启用 ${name}` : `已停用 ${name}`);
    } catch (cause) {
      onToast?.(cause instanceof Error ? cause.message : '开关没有设置成功，请稍后再试。');
    } finally { setBusyName(''); }
  };

  const uninstall = async (name: string) => {
    setBusyName(name);
    try {
      await uninstallMarketSkill(apiBaseUrl, name);
      setInstalled((current) => current.filter((item) => item.name !== name));
      onToast?.(`已卸载 ${name}`);
      void loadMarket(query, sourceFilter);
    } catch (cause) {
      onToast?.(cause instanceof Error ? cause.message : `${name} 卸载失败，请稍后再试。`);
    } finally { setBusyName(''); }
  };

  const applyDiscoveredSkill = (name: string) => {
    if (activeSkills.includes(name)) {
      useAtlasStore.getState().removeSkill(name);
      onToast?.(`已从后续对话移除技能 ${name}`);
      return;
    }
    if (onTryInConversation) {
      onTryInConversation(name);
      return;
    }
    useAtlasStore.getState().applySkill(name);
    onToast?.(`已将 ${name} 应用到后续对话`);
  };

  const installedNameSet = new Set(installed.map((item) => item.name));
  const shownInstalled = installed.filter((item) => !query.trim() || `${item.name} ${item.description ?? ''}`.toLowerCase().includes(query.trim().toLowerCase()));

  return <div className="grid min-w-0 gap-4">
    <header className="flex flex-wrap items-end gap-3">
      <div className="min-w-0 flex-1">
        <h2 className="m-0 text-[17px] font-semibold text-heading">{t(`技能市场`)}</h2>
        <p className="m-0 mt-1 max-w-[70ch] text-[12.5px] leading-relaxed text-fg-3">{t(`从市场找技能、管理已经装好的技能，有新版本时在这里更新。安装前可以看到 SKILL.md 和文件清单。`)}</p>
      </div>
      <div className="btns">
        <Button variant="ghost" onClick={() => void refreshAll()} disabled={marketLoading || installedLoading}>
          {(marketLoading || installedLoading) ? <LoaderCircle className="animate-spin" /> : <RefreshCw />}{t("刷新")}
        </Button>
      </div>
    </header>

    <div className="flex flex-wrap items-center gap-2">
      <div className="seg" role="group" aria-label={t("技能页签")}>
        {TABS.map((item) => <button key={item.id} type="button" aria-pressed={tab === item.id}
          onClick={() => setTab(item.id)}>
          {item.label}{item.id === 'installed' && installed.length ? <span className="tabular-nums"> {installed.length}</span> : ''}
        </button>)}
      </div>
      {tab === 'market' && <>
        <form className="field" onSubmit={submitSearch} role="search">
          <Search size={16} />
          <input value={query} onChange={(event) => setQuery(event.target.value)}
            placeholder={t("搜索市场里的技能，例如：代码审查、周报")} aria-label={t("搜索市场技能")} />
        </form>
        <select className={cn(field, 'w-auto')} aria-label={t("按来源筛选")}
          value={sourceFilter} onChange={(event) => changeFilter(event.target.value)}>
          <option value="">{t(`全部来源`)}</option>
          {taps.map((tap) => <option key={tap.id} value={tap.kind}>{SOURCE_KIND_LABEL[tap.kind]}</option>)}
        </select>
      </>}
      {tab === 'installed' && <label className="field"><Search size={16} />
        <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("过滤已安装的技能")} aria-label={t("过滤已安装技能")} />
      </label>}
    </div>

    {marketError && tab === 'market' && <div role="alert" className="error-note">
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{marketError}</span>
      <Button variant="ghost" size="sm" onClick={() => void loadMarket(query, sourceFilter)}>{t(`重试`)}</Button>
      <Button variant="ghost" size="icon" aria-label={t("关闭错误提示")} onClick={() => setMarketError('')}><X size={15} /></Button>
    </div>}
    {installedError && tab === 'installed' && <div role="alert" className="error-note">
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{installedError}</span>
      <Button variant="ghost" size="sm" onClick={() => void loadInstalled()}>{t(`重试`)}</Button>
      <Button variant="ghost" size="icon" aria-label={t("关闭错误提示")} onClick={() => setInstalledError('')}><X size={15} /></Button>
    </div>}

    {tab === 'market' && <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(300px,380px)]">
      <section aria-label={t("市场搜索结果")} aria-busy={marketLoading} className="min-w-0">
        {marketLoading && <div className="mb-2 rounded-xl bg-sunken p-4 text-[12.5px] text-fg-3" role="status">{t(`正在搜索技能市场…`)}</div>}
        {!marketLoading && !hits.length && !marketError && <div className="rounded-xl bg-sunken p-4 text-[12.5px] leading-relaxed text-fg-3" role="status">
          {t("没有找到匹配的技能。换个关键词，或在下面的「技能来源」里添加更多来源再试。")}
        </div>}
        <div className="grid gap-2.5 sm:grid-cols-2">
          {hits.map((hit) => {
            const known = installedNameSet.has(hit.name);
            const decorated = known || hit.installed ? { ...hit, installed: true } : hit;
            return <SkillCard key={`${decorated.source}:${decorated.id}`} hit={decorated}
              selected={selected?.source === decorated.source && selected?.id === decorated.id}
              onSelect={(item) => setSelected(item)} />;
          })}
        </div>
      </section>
      {selected
        ? <SkillDetail apiBaseUrl={apiBaseUrl} hit={selected} onClose={() => setSelected(null)}
          onInstalled={() => { void loadInstalled(); void loadMarket(query, sourceFilter); onToast?.(`${selected.name} 安装完成`); }} />
        : <aside aria-label={t("技能详情")} className="hidden rounded-2xl bg-card p-4 text-[12.5px] leading-relaxed text-fg-3 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)] lg:block">
          {t("在左边点一个技能，这里会显示它的介绍、SKILL.md 预览和文件清单，然后可以选择装到用户目录还是当前项目。")}
        </aside>}
      <div className="min-w-0 lg:col-span-2"><SourcesManager apiBaseUrl={apiBaseUrl} onTapsChange={setTaps} /></div>
    </div>}

    {tab === 'installed' && <section aria-label={t("已安装技能")} className="min-w-0">
      {installedLoading && <div className="rounded-xl bg-sunken p-4 text-[12.5px] text-fg-3" role="status">{t(`正在读取已安装的技能…`)}</div>}
      {!installedLoading && !shownInstalled.length && !installedError && <div className="rounded-xl bg-sunken p-4 text-[12.5px] leading-relaxed text-fg-3" role="status">
        {installed.length ? t("没有匹配的技能，换个过滤词试试。") : t("这里还是空的。去「市场」标签页找一个技能装上，或把技能包放进技能目录。")}
      </div>}
      {!installedLoading && !!shownInstalled.length && <div className={cn(panel, 'overflow-hidden')}>
        {shownInstalled.map((skill) => <InstalledSkillCard key={skill.name} skill={skill} busy={busyName === skill.name}
          onToggle={(enabled) => void toggleInstalled(skill.name, enabled)}
          onUninstall={() => void uninstall(skill.name)}
          onTryInConversation={onTryInConversation} />)}
      </div>}
    </section>}

    {tab === 'updates' && <UpdatesTab apiBaseUrl={apiBaseUrl} onDone={onToast} />}
    {tab === 'doctor' && <section aria-label={t("技能使用体检")} className="grid min-w-0 gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <p className="m-0 min-w-0 flex-1 text-[12.5px] leading-relaxed text-fg-3">{t(`按 Agent 查看使用次数、最后使用时间和 SKILL.md 上下文估算。`)}</p>
        <select className={cn(field, 'w-auto')} aria-label={t("技能使用筛选")} value={usageFilter} onChange={(event) => setUsageFilter(event.target.value as typeof usageFilter)}><option value="all">{t(`全部`)}</option><option value="unused">{t(`从未使用`)}</option><option value="stale">{t(`久未使用（30 天）`)}</option></select>
        <Button variant="ghost" onClick={() => void loadUsage()}>{t(`检查使用情况`)}</Button>
      </div>
      {usageError && <div role="alert" className="error-note"><span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{usageError}</span><Button variant="ghost" size="sm" onClick={() => void loadUsage()}>{t(`重试`)}</Button></div>}
      {!!usageRows.length && <div className={cn(panel, 'overflow-hidden')}>
        {usageRows.filter((row) => usageFilter === 'all' || (usageFilter === 'unused' ? row.total_use_count === 0 : !row.last_used_at || Date.now() - Date.parse(row.last_used_at) > 30 * 86400000)).map((row) => <article key={row.skill_name} className="grid gap-2 px-4 py-3 [&+&]:shadow-[inset_0_1px_0_var(--line)]">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <b className="min-w-0 truncate text-[13px] font-medium text-heading" title={row.skill_name}>{row.skill_name}</b>
            <span className="text-[12px] tabular-nums text-fg-3">{t(`使用 ${row.total_use_count} 次 · 约 ${row.estimated_tokens} tokens`)}</span>
            <span className="text-[12px] tabular-nums text-fg-3">{t(`最后使用：${row.last_used_at ? new Date(row.last_used_at).toLocaleString() : '从未使用'}`)}</span>
          </div>
          <div className="grid gap-1 rounded-lg bg-sunken p-2 text-[12px] text-fg-2">{row.agents.map((agent) => <div key={agent.agent_id} className="flex flex-wrap items-center gap-2">
            <span className="min-w-0 flex-1 [overflow-wrap:anywhere]"><span className="font-mono text-[11.5px]">{agent.agent_id}</span> · <span className="tabular-nums">{t(`${agent.use_count} 次`)}</span> · {agent.last_used_at ? new Date(agent.last_used_at).toLocaleString() : t("未记录")}</span>
            <Button variant="ghost" size="sm" disabled={busyName === row.skill_name} onClick={async () => { await removeSkillFromAgent(apiBaseUrl, agent.agent_id, row.skill_name); await loadUsage(); onToast?.(`已从 ${agent.agent_id} 移除 ${row.skill_name}`); }}>{t(`从 Agent 移除`)}</Button>
          </div>)}</div>
        </article>)}
      </div>}
      {!usageRows.length && !usageError && <div className="rounded-xl bg-sunken p-4 text-[12.5px] text-fg-3">{t(`点击「检查使用情况」加载技能体检数据。`)}</div>}
    </section>}
    {tab === 'sources-policy' && <section aria-label={t("技能来源策略")} className="grid min-w-0 gap-3">
      <div className="flex items-center gap-2"><p className="m-0 min-w-0 flex-1 text-[12.5px] leading-relaxed text-fg-3">{t(`分别控制各来源技能能否创建和加载；按名称的加载覆盖优先于来源设置。`)}</p><Button variant="ghost" onClick={() => void loadSourcePolicy()}>{t(`读取策略`)}</Button></div>
      {!sourcePolicy && <div className="rounded-xl bg-sunken p-4 text-[12.5px] text-fg-3">{t(`读取当前策略后可修改。`)}</div>}
      {sourcePolicy && <>
        <div className={cn(panel, 'overflow-hidden')}>
          {(['bundled', 'local', 'marketplace', 'evolved'] as const).map((source) => <div key={source} className="flex flex-wrap items-center gap-4 px-4 py-3 text-[12.5px] text-fg-2 [&+&]:shadow-[inset_0_1px_0_var(--line)]">
            <b className="min-w-28 text-[13px] font-medium text-fg">{{ bundled: '内置', local: '本地', marketplace: '市场', evolved: '演化' }[source]}</b>
            <label className="flex items-center gap-1.5"><input type="checkbox" checked={sourcePolicy.create[source]} onChange={(event) => setSourcePolicy({ ...sourcePolicy, create: { ...sourcePolicy.create, [source]: event.target.checked } })} /> {t("允许创建/安装")}</label>
            <label className="flex items-center gap-1.5"><input type="checkbox" checked={sourcePolicy.load[source]} onChange={(event) => setSourcePolicy({ ...sourcePolicy, load: { ...sourcePolicy.load, [source]: event.target.checked } })} /> {t("允许运行时加载")}</label>
          </div>)}
        </div>
        <div className="flex flex-wrap items-center gap-2 rounded-xl bg-sunken p-3">
          <input className={cn(field, 'min-w-48 flex-1')} value={overrideName} onChange={(event) => setOverrideName(event.target.value)} placeholder={t("技能名称（覆盖加载策略）")} aria-label={t("技能策略覆盖名称")} />
          <Button variant="ghost" size="sm" disabled={!overrideName.trim()} onClick={() => { setSourcePolicy({ ...sourcePolicy, overrides: { ...sourcePolicy.overrides, [overrideName.trim()]: true } }); setOverrideName(''); }}>{t(`允许此技能加载`)}</Button>
          <Button variant="ghost" size="sm" disabled={!overrideName.trim()} onClick={() => { setSourcePolicy({ ...sourcePolicy, overrides: { ...sourcePolicy.overrides, [overrideName.trim()]: false } }); setOverrideName(''); }}>{t(`禁用此技能加载`)}</Button>
        </div>
        <Button variant="primary" className="justify-self-start" onClick={async () => { try { setSourcePolicy(await saveSkillSourcePolicy(apiBaseUrl, sourcePolicy)); onToast?.('技能来源策略已保存'); } catch (error) { onToast?.(error instanceof Error ? error.message : '策略保存失败'); } }}>{t(`保存来源策略`)}</Button>
      </>}
    </section>}
    {tab === 'discovery' && <section aria-label={t("技能安全发现与信任审查")} className="min-w-0">
      <div className="mb-3 rounded-xl bg-sunken px-3 py-2 text-[12.5px] leading-relaxed text-fg-2">
        {t("外部来源的技能会先经过内容与依赖审查；风险项需要明确确认，信任、固定版本和回滚操作会留下审计记录。")}
      </div>
      <SkillDiscoveryPage apiBaseUrl={apiBaseUrl} activeSkills={activeSkills} onApplySkill={applyDiscoveredSkill} />
    </section>}
  </div>;
}