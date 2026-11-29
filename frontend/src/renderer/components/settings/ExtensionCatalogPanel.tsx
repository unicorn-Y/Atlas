import { localizeTable, t } from '../../services/i18n';
/**
 * Extension catalog backed by Atlas PluginRuntime and Skill Market state.
 * Pi package references: https://github.com/badlogic/pi-mono/blob/e37cdc420669e48b4df4bbce0fb2617fc3c71328/packages/coding-agent/docs/packages.md
 * Cline Marketplace reference: https://github.com/cline/marketplace
 */
import { useEffect, useMemo, useState } from 'react';
import { ExternalLink, PackageSearch, RefreshCw, RotateCcw, ToggleLeft, ToggleRight } from 'lucide-react';
import { api } from '../../services/api';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import PluginVersionPanel from './PluginVersionPanel';
import PluginConfigControls, { type PluginConfigField } from './PluginConfigControls';
import type { ExtensionPackageSource, PackageResourceKind } from './ExtensionPackagesPanel';
import { usePanelAlive } from './panelLifecycle';

type CatalogKind = PackageResourceKind | 'all';
type Resource = {
  id: string;
  name: string;
  description: string;
  kind: PackageResourceKind;
  source: string;
  scope: string;
  state: string;
  details?: string;
  version?: string;
  toggle?: 'plugin' | 'skill' | 'source';
  enabled?: boolean;
  toggleDisabled?: boolean;
  enabledInherited?: boolean;
  userConfig?: PluginConfigField[];
};
type PackageSource = ExtensionPackageSource & {
  runtime_supported?: boolean;
  runtime_source_name?: string | null;
  runtime_enabled?: boolean;
  runtime_source_managed?: boolean;
};
type SkillMarketSource = { name: string; enabled: boolean; kind: string };
type Project = { project_id: string; name: string; workspace_path?: string };
type SkillInstall = Record<string, unknown> & { name?: string; scope?: string; status?: string; source?: string; origin_kind?: string };
const kindLabels: Record<PackageResourceKind, string> = localizeTable({ extension: '扩展', skill: '技能', prompt: '提示词', theme: '主题' });
const clineMarketplace = 'https://github.com/cline/marketplace';

/** Catalog rows show real lifecycle state. Safe skill catalogs use the existing Skill Market; plugin toggles call PluginRuntime. */
export default function ExtensionCatalogPanel({ apiBaseUrl, onToast }: { apiBaseUrl: string; onToast?: (text: string) => void }) {
  const alive = usePanelAlive();
  const [resources, setResources] = useState<Resource[]>([]);
  const [errors, setErrors] = useState<string[]>([]);
  const [kind, setKind] = useState<CatalogKind>('all');
  const [search, setSearch] = useState('');
  const [busy, setBusy] = useState(false);
  const [lastLoaded, setLastLoaded] = useState('');
  const [resetArmed, setResetArmed] = useState(false);
  const [scope, setScope] = useState<'user' | 'workspace'>('user');
  const [projects, setProjects] = useState<Project[]>([]);
  const [workspace, setWorkspace] = useState('');
  const [officialCatalog, setOfficialCatalog] = useState<{ plugins?: Array<Record<string, unknown>>; counts?: Record<string, number>; cdnUrl?: string } | null>(null);
  const [referenceSummary, setReferenceSummary] = useState<{ total: number; conflicts: number; disabled: number; untrusted: number } | null>(null);

  useEffect(() => {
    let active = true;
    void api<{ projects: Project[] }>(apiBaseUrl, '/api/projects').then((data) => {
      if (!active) return;
      const available = (data.projects ?? []).filter((item) => item.workspace_path);
      setProjects(available);
      setWorkspace((current) => current || available[0]?.workspace_path || '');
    }).catch((error) => {
      if (active) setErrors((current) => [...current, t(`项目列表：${error instanceof Error ? error.message : String(error)}`)]);
    });
    return () => { active = false; };
  }, [apiBaseUrl]);

  const load = async (announce = false) => {
    setBusy(true);
    const [pluginsResult, skillsResult, installedResult, skillSourcesResult, sourcesResult, officialResult, referencesResult] = await Promise.allSettled([
      api<{ plugins: Record<string, unknown>[] }>(apiBaseUrl, `/api/plugins${scope === 'workspace' && workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`),
      api<{ skills: Record<string, unknown>[] }>(apiBaseUrl, '/api/skills?include_disabled=true'),
      api<{ skills: SkillInstall[] }>(apiBaseUrl, '/api/skills/market/installed'),
      api<{ sources: SkillMarketSource[] }>(apiBaseUrl, '/api/skills/market/sources'),
      api<{ sources: PackageSource[]; scope_capabilities?: { project?: { available: boolean; reason: string } } }>(apiBaseUrl, '/api/extension-packages'),
      api<{ plugins?: Array<Record<string, unknown>>; counts?: Record<string, number>; cdnUrl?: string }>(apiBaseUrl, '/api/plugins/official/catalog'),
      api<{ references?: Array<Record<string, unknown>> }>(apiBaseUrl, `/api/plugins/references?include_disabled=true${workspace ? `&workspace=${encodeURIComponent(workspace)}` : ''}`),
    ]);
    const rows: Resource[] = [];
    const nextErrors: string[] = [];
    const installedByName = new Map<string, SkillInstall[]>();
    if (installedResult.status === 'fulfilled') {
      for (const item of installedResult.value.skills ?? []) {
        const name = String(item.name ?? '');
        if (name) installedByName.set(name, [...(installedByName.get(name) ?? []), item]);
      }
    } else nextErrors.push(`已安装技能状态：${installedResult.reason instanceof Error ? installedResult.reason.message : String(installedResult.reason)}`);
    const runtimeSkillSources = skillSourcesResult.status === 'fulfilled'
      ? new Map(skillSourcesResult.value.sources.map((item) => [item.name, item]))
      : new Map<string, SkillMarketSource>();
    if (skillSourcesResult.status === 'rejected') nextErrors.push(`技能来源运行状态：${skillSourcesResult.reason instanceof Error ? skillSourcesResult.reason.message : String(skillSourcesResult.reason)}`);

    if (pluginsResult.status === 'fulfilled') {
      for (const item of pluginsResult.value.plugins ?? []) {
        const name = String(item.name ?? item.id ?? rows.length);
        const enabled = item.enabled !== false;
        rows.push({
          id: `plugin:${name}`, name: String(item.display_name ?? name), description: String(item.description ?? ''),
          kind: 'extension', source: String(item.source ?? item.path ?? 'Atlas PluginRuntime'),
          scope: scope === 'workspace' ? `项目 · ${item.enabled_inherited === false ? '项目覆盖' : '继承用户设置'}` : '用户 · PluginRuntime',
          state: String(item.loaded ? '进程已加载' : enabled ? '已启用' : '已停用'),
          details: [item.version ? `版本 ${String(item.version)}${item.manifest ? ` · ${String(item.manifest)}` : ''}` : String(item.manifest ?? ''), scope === 'workspace' && item.enabled_inherited === false ? '此工作区已覆盖用户级开关。' : ''].filter(Boolean).join(' · '),
          version: item.version === undefined ? undefined : String(item.version),
          toggle: 'plugin', enabled,
          toggleDisabled: scope === 'workspace' && !workspace,
          enabledInherited: item.enabled_inherited !== false,
          userConfig: Array.isArray(item.user_config) ? item.user_config as PluginConfigField[] : [],
        });
      }
    } else nextErrors.push(`扩展目录：${pluginsResult.reason instanceof Error ? pluginsResult.reason.message : String(pluginsResult.reason)}`);
    if (officialResult.status === 'fulfilled') {
      setOfficialCatalog(officialResult.value);
    } else nextErrors.push(`官方插件种子：${officialResult.reason instanceof Error ? officialResult.reason.message : String(officialResult.reason)}`);
    if (referencesResult.status === 'fulfilled') {
      const refs = referencesResult.value.references ?? [];
      setReferenceSummary({
        total: refs.length,
        conflicts: refs.filter((item) => item.conflict === true || item.ambiguous === true).length,
        disabled: refs.filter((item) => item.disabled_in_session === true).length,
        untrusted: refs.filter((item) => item.untrusted_source === true).length,
      });
    } else nextErrors.push(`插件引用目录：${referencesResult.reason instanceof Error ? referencesResult.reason.message : String(referencesResult.reason)}`);

    if (skillsResult.status === 'fulfilled') {
      for (const item of skillsResult.value.skills ?? []) {
        const name = String(item.name ?? item.id ?? rows.length);
        const installs = installedByName.get(name) ?? [];
        const install = installs.length === 1 ? installs[0] : undefined;
        const status = String(install?.status ?? item.status ?? 'available');
        const skillEnabled = item.enabled !== false;
        rows.push({
          id: `skill:${name}`, name, description: String(item.description ?? ''), kind: 'skill',
          source: String(item.source ?? item.origin_kind ?? install?.source ?? 'Atlas SkillManager'),
          scope: install?.scope === 'project' ? '项目 · SkillMarket 使用配置的默认工作区' : '用户 · SkillManager',
          state: skillEnabled ? (status === 'active' ? '已启用' : status === 'disabled' ? '已停用' : status) : '已停用',
          details: installs.length > 1 ? '同名技能有多个安装范围；目录只切换当前 SkillManager 的可见性。' : String(install?.origin_kind ?? ''),
          toggle: 'skill',
          enabled: skillEnabled,
          toggleDisabled: false,
        });
      }
    } else nextErrors.push(`技能目录：${skillsResult.reason instanceof Error ? skillsResult.reason.message : String(skillsResult.reason)}`);

    if (sourcesResult.status === 'fulfilled') {
      for (const source of sourcesResult.value.sources ?? []) {
        for (const resourceKind of source.resource_kinds ?? []) {
          const runtimeSource = source.runtime_source_name ? runtimeSkillSources.get(source.runtime_source_name) : undefined;
          const runtimeSupportedKind = source.runtime_supported && resourceKind === 'skill';
          const metadata = Object.entries(source.registry_metadata ?? {}).map(([key, value]) => `${key}: ${String(value)}`).join(' · ');
          const details = [source.diagnostics?.join(' · '), metadata].filter(Boolean).join(' · ');
          rows.push({
            id: `source:${source.id}:${resourceKind}`, name: source.name,
            description: runtimeSupportedKind
              ? t("已接入 Atlas Skill Market；启用状态控制该来源是否参与技能检索。")
              : t("该来源已登记，但没有安全可用的加载器。"),
            kind: resourceKind, source: `${source.source_type}: ${source.source}`, scope: source.scope,
            state: runtimeSupportedKind ? (runtimeSource?.enabled === false ? '来源已停用' : '来源已启用') : source.validation_state,
            details,
            toggle: runtimeSupportedKind ? 'source' : undefined,
            enabled: runtimeSource?.enabled ?? source.runtime_enabled ?? false,
          });
        }
      }
    } else nextErrors.push(`包来源目录：${sourcesResult.reason instanceof Error ? sourcesResult.reason.message : String(sourcesResult.reason)}`);
    if (!alive.current) return;
    setResources(rows); setErrors(nextErrors); setLastLoaded(new Date().toLocaleTimeString()); setBusy(false);
    if (announce) onToast?.(nextErrors.length ? `扩展目录已刷新，${nextErrors.length} 项读取失败` : `扩展目录已刷新（${rows.length} 项）`);
  };
  useEffect(() => { void load(); }, [alive, apiBaseUrl, scope, workspace]);

  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase();
    return resources.filter((item) => (kind === 'all' || item.kind === kind)
      && (!query || `${item.name} ${item.description} ${item.source} ${item.state}`.toLowerCase().includes(query)));
  }, [resources, kind, search]);
  const control = 'h-8 rounded-lg bg-sunken px-2.5 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';

  const toggle = async (item: Resource) => {
    if (!item.toggle || item.enabled === undefined) return;
    setBusy(true);
    try {
      if (item.toggle === 'plugin') {
        const name = item.id.slice('plugin:'.length);
        await api(apiBaseUrl, `/api/plugins/${encodeURIComponent(name)}/enabled`, {
          method: 'POST', json: { enabled: !item.enabled, scope, ...(scope === 'workspace' ? { workspace } : {}) },
        });
      } else if (item.toggle === 'skill') {
        const name = item.id.slice('skill:'.length);
        await api(apiBaseUrl, `/api/skills/${encodeURIComponent(name)}/enabled`, { method: 'POST', json: { enabled: !item.enabled } });
      } else {
        const sourceId = item.id.slice('source:'.length, item.id.lastIndexOf(':'));
        await api(apiBaseUrl, `/api/extension-packages/${encodeURIComponent(sourceId)}/enabled`, { method: 'POST', json: { enabled: !item.enabled } });
      }
      await load();
    } catch (error) {
      setErrors((current) => [...current, error instanceof Error ? error.message : String(error)]);
      setBusy(false);
    }
  };

  const restorePluginInheritance = async (item: Resource) => {
    const name = item.id.slice('plugin:'.length);
    setBusy(true);
    try {
      await api(apiBaseUrl, `/api/plugins/${encodeURIComponent(name)}/enabled?workspace=${encodeURIComponent(workspace)}`, { method: 'DELETE' });
      await load();
    } catch (error) {
      setErrors((current) => [...current, error instanceof Error ? error.message : String(error)]);
      setBusy(false);
    }
  };

  const resetDefaults = async () => {
    if (!resetArmed) { setResetArmed(true); return; }
    setBusy(true);
    try {
      await api(apiBaseUrl, '/api/extension-packages/reset', { method: 'POST', json: { scope: 'user' } });
      setResetArmed(false);
      await load();
    } catch (error) {
      setErrors((current) => [...current, error instanceof Error ? error.message : String(error)]);
      setBusy(false);
    }
  };

  return <section className="grid gap-4" aria-label={t("扩展目录")}>
    <header className="flex flex-wrap items-start justify-between gap-3"><div><h2 className="text-[15px] font-semibold text-fg">{t(`扩展目录`)}</h2><p className="mt-1 text-[12.5px] text-fg-3">{t(`扩展开关调用现有 PluginRuntime；技能开关与来源状态调用 Atlas Skill Market。`)}</p></div><div className="flex gap-2"><Button size="sm" variant={resetArmed ? 'danger' : 'ghost'} disabled={busy} onClick={() => void resetDefaults()}><RotateCcw />{resetArmed ? t("再次点击恢复默认来源") : t("恢复默认来源")}</Button><Button size="sm" disabled={busy} onClick={() => void load(true)}><RefreshCw className={busy ? 'animate-spin' : ''} />{t("刷新")}</Button></div></header>

    <section className="grid gap-2 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]">
      <div className="flex flex-wrap items-center justify-between gap-3"><div className="flex items-center gap-2"><PackageSearch size={17} className="text-brand" /><div><p className="text-[12.5px] font-medium text-fg">Cline Marketplace</p><p className="text-[11px] text-fg-3">{t(`GitHub catalog reference · 不可直接作为 Atlas 插件加载源`)}</p></div></div><a href={clineMarketplace} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 text-[12px] text-brand hover:underline">{t("查看目录仓库")}<ExternalLink size={13} /></a></div>
      <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-fg-2">
        <label className="flex items-center gap-1.5">{t("插件开关范围")}
          <select aria-label={t("插件开关范围")} value={scope} onChange={(event) => setScope(event.target.value as 'user' | 'workspace')} className={control}>
            <option value="user">{t(`用户`)}</option><option value="workspace">{t(`当前项目`)}</option>
          </select>
        </label>
        {scope === 'workspace' && <label className="flex items-center gap-1.5">{t("项目")}
          <select aria-label={t("插件项目")} value={workspace} onChange={(event) => setWorkspace(event.target.value)} className={control}>
            <option value="">{t(`选择项目…`)}</option>{projects.map((project) => <option key={project.project_id} value={project.workspace_path}>{project.name || project.workspace_path}</option>)}
          </select>
        </label>}
      </div>
      <p className="text-[11.5px] leading-relaxed text-fg-3">{t(`项目开关作为独立覆盖保存；清除覆盖后会继承用户设置。实际插件贡献仍由当前进程按用户级配置加载。`)}</p>
    </section>

    <section className="grid gap-2 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]">
      <div className="flex flex-wrap items-center justify-between gap-3"><div className="flex items-center gap-2"><PackageSearch size={17} className="text-brand" /><div><p className="text-[12.5px] font-medium text-fg">{t("官方插件种子")}</p><p className="text-[11px] text-fg-3">{t(`内置第一方插件定义；不会把同名本地插件自动标记为官方。CDN：${officialCatalog?.cdnUrl || '未配置'}`)}</p></div></div><span className="text-[11px] text-fg-3">{t(`已安装 ${officialCatalog?.counts?.installed ?? 0} / ${officialCatalog?.counts?.seeds ?? 0}`)}</span></div>
      {officialCatalog?.plugins?.length ? <div className="flex flex-wrap gap-1.5">{officialCatalog.plugins.map((entry) => {
        const name = String(entry.name ?? '');
        const installed = Boolean(entry.installed);
        const complete = Boolean(entry.complete);
        return <span key={name} data-official-seed={name} className={cn('inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[10.5px]', installed ? (complete ? 'bg-ok/10 text-ok' : 'bg-warn-soft text-warn') : 'bg-sunken text-fg-3')} title={String(entry.displayName ?? name)}>
          {name}{installed ? (complete ? ` ${String(entry.installedVersion ?? '')}` : ` ${t("缺少种子文件")}`) : ` · ${t("仅种子")}`}
        </span>;
      })}</div> : <p className="m-0 text-[11.5px] text-fg-3">{t("官方插件种子目录暂不可用。")}</p>}
      {referenceSummary && <p className="m-0 text-[11px] text-fg-3">{t(`引用目录 ${referenceSummary.total} 项 · 冲突 ${referenceSummary.conflicts} · 会话停用 ${referenceSummary.disabled} · 非官方来源 ${referenceSummary.untrusted}`)}</p>}
    </section>

    <div className="flex flex-wrap gap-2"><select aria-label={t("资源类型筛选")} value={kind} onChange={(event) => setKind(event.target.value as CatalogKind)} className={control}><option value="all">{t(`所有类型`)}</option>{Object.entries(kindLabels).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select><input aria-label={t("搜索目录")} value={search} onChange={(event) => setSearch(event.target.value)} placeholder={t("搜索名称、说明或来源")} className={cn(control, 'min-w-60 flex-1')} /><span className="self-center text-[11px] text-fg-3">{t(`${filtered.length} 项${lastLoaded && ` · ${lastLoaded} 更新`}`)}</span></div>

    {errors.length > 0 && <div role="status" className="grid gap-1 rounded-lg bg-danger-soft p-2.5 text-[11.5px] text-danger">{errors.map((error, index) => <p key={`${index}-${error}`}>{error}</p>)}</div>}
    {filtered.length ? <div className="grid gap-2">{filtered.map((item) => <article key={item.id} className="grid grid-cols-[minmax(0,1fr)_auto] gap-3 rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]">
      <div className="min-w-0"><div className="flex flex-wrap items-center gap-2"><h3 className="truncate text-[13px] font-medium text-fg">{item.name}</h3><span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10px] text-fg-3">{kindLabels[item.kind]}</span>{item.kind === 'extension' && <span className="rounded-md bg-sunken px-1.5 py-0.5 font-mono text-[10px] text-fg-2">{t(`版本 ${item.version || '未声明'}`)}</span>}<span className="text-[10px] text-fg-3">{item.scope} · {item.state}</span></div><p className="mt-1 text-[11.5px] text-fg-3">{item.description || '—'}</p><p className="mt-1 truncate font-mono text-[10.5px] text-fg-3" title={item.source}>{item.source}</p>{item.details && <p className="mt-1 text-[10.5px] leading-relaxed text-fg-3">{item.details}</p>}</div>
      {item.toggle ? <div className="flex items-center gap-1"><Button size="sm" variant={item.enabled ? 'primary' : 'ghost'} disabled={busy || item.toggleDisabled} onClick={() => void toggle(item)}>{item.enabled ? <ToggleRight /> : <ToggleLeft />}{item.enabled ? t("停用") : t("启用")}</Button>{scope === 'workspace' && item.enabledInherited === false && <Button size="sm" variant="ghost" disabled={busy} onClick={() => void restorePluginInheritance(item)}>{t(`恢复继承`)}</Button>}</div> : <span className="self-center text-[10px] uppercase tracking-wide text-fg-3">{item.id.startsWith('source:') ? 'metadata' : 'local'}</span>}
      {item.kind === 'extension' && <PluginVersionPanel apiBaseUrl={apiBaseUrl} name={item.id.slice('plugin:'.length)} version={item.version ?? ''} onInstalled={load} />}
      {item.kind === 'extension' && Boolean(item.userConfig?.length) && <div className="col-span-2"><PluginConfigControls apiBaseUrl={apiBaseUrl} pluginName={item.id.slice('plugin:'.length)} onSaved={onToast} /></div>}
    </article>)}</div> : <div className="grid min-h-32 place-items-center rounded-xl border border-dashed border-line text-[12px] text-fg-3">{busy ? t("正在读取目录…") : t("没有符合筛选条件的资源。")}</div>}
  </section>;
}
