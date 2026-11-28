import { t } from '../services/i18n';
import { useEffect, useState, type FormEvent } from 'react';
import { CircleAlert, FileArchive, LoaderCircle, Search, ShieldCheck, WandSparkles } from 'lucide-react';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';
import { buildSkillDiscoveryUrl, canActivateLocalSkill } from './skillDiscoveryUrl';
import { approveSkillInstallation, formatCanonicalDependencies, lifecycleUpdateAction, localPackageReviewState, remoteSkillLabel, reviewGateState, type CanonicalDependency } from './skillAcquisitionReview';

type SkillResult = {
  name: string; version: string; description: string; capabilities: string[]; tools: string[];
  requirements: unknown; source: string; status: string; category?: string; tags?: string[];
  relevance_score: number; match_reasons: string[]; matched_fields: string[];
};
type RemoteSkill = { provider: string; external_id: string; name: string; description: string; source: string; source_type: string; source_url: string; install_url: string; remote_hash?: string | null; provider_computed_hash?: string | null; audit?: unknown; provider_integrity?: { provider_hash?: string | null; provider_computed_hash?: string | null; provider_mismatch?: boolean; fallback_reason?: string; github_source?: string; github_source_revision?: string; github_tree_sha?: string }; integrity_diagnostic?: { status?: string; message?: string; provider_hash?: string | null; provider_computed_hash?: string | null; github_source?: string; github_source_revision?: string; github_tree_sha?: string; github_source_error?: string }; installed: boolean; state: string };
type Review = { acquisition_id: string; record: RemoteSkill & { version: string; description: string }; files: Record<string, string>; validation: { result: string; dependencies: CanonicalDependency[] }; security: { result: 'PASS' | 'WARN' | 'BLOCK'; risks: string[]; note: string }; computed_sha256: string; already_installed: boolean; existing_local?: Record<string, unknown> | null; install_target: string; dependency_state?: { name: string; state: string }[]; file_diff?: { added: string[]; removed: string[]; changed: string[]; unchanged: string[] } };
type Lifecycle = { lifecycle: { state: string; trust_state: string; pin_policy: string; pinned_hash?: string | null; content_hash?: string | null; actual_hash?: string | null; drifted: boolean }; provenance: Record<string, unknown>; dependency_state: { name: string; state: string }[]; history: { event_id: string; action: string; skill_version: string; previous_hash?: string; resulting_hash?: string; timestamp: string; result: string; details?: Record<string, unknown> }[] };
type Dependency = { name: string; kind: string; requested?: string | null; detected: unknown; state: string; source: string; blocking_reason?: string | null };
type LocalPackageReview = { acquisition_id: string; record: { name: string; version: string; description: string; provider: string; source_url: string }; files: Record<string, string>; security: { result: string; risks: string[]; note: string }; computed_sha256: string; dependency_state: Dependency[]; already_installed: boolean; name_conflict: boolean; exact_version_conflict: boolean; same_name_existing: boolean; import_state: 'new_skill' | 'exact_version_conflict' | 'update_candidate'; existing_version?: string | null; install_target: string };
interface Props {
  apiBaseUrl: string;
  activeSkills: string[];
  onApplySkill: (name: string) => void;
}

async function skillCenterHeaders(): Promise<Record<string, string>> {
  const token = await window.atlasDesktop?.getSkillCenterToken();
  if (!token) throw new Error(t("可信 Skill Center 会话不可用"));
  return { 'Content-Type': 'application/json', 'X-Atlas-Skill-Center-Token': token };
}

const panel = 'rounded-2xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]';
const field = 'h-9 w-full rounded-lg bg-sunken px-2.5 text-[13px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const codeBlock = 'm-0 max-h-60 overflow-auto scroll-contain whitespace-pre-wrap break-words rounded-lg bg-code p-3 font-mono text-[12px] leading-[1.6] text-fg-2';
const overlay = 'fixed inset-0 z-50 overflow-y-auto bg-[color-mix(in_srgb,var(--heading)_34%,transparent)] p-4 scroll-contain';
const sheet = 'mx-auto my-4 grid w-full max-w-[880px] gap-3 rounded-2xl bg-overlay p-6 text-[13px] text-fg-2 ring-1 ring-line shadow-pop';
const sectionTitle = 'm-0 text-[15px] font-semibold text-heading';
const blockTitle = 'text-[12.5px] font-semibold text-fg';
const friendlyError = (text: string) => /failed to fetch/i.test(text)
  ? '后端暂时没有回应，确认 Atlas 后端已启动后再试一次。'
  : text;

export default function SkillDiscoveryPage({ apiBaseUrl, activeSkills, onApplySkill }: Props) {
  const [query, setQuery] = useState('');
  const [capability, setCapability] = useState('');
  const [tool, setTool] = useState('');
  const [source, setSource] = useState('');
  const [results, setResults] = useState<SkillResult[]>([]);
  const [selected, setSelected] = useState<SkillResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [activation, setActivation] = useState('');
  const [mode, setMode] = useState<'local' | 'external' | 'all'>('local');
  const [remoteResults, setRemoteResults] = useState<RemoteSkill[]>([]);
  const [catalogStatus, setCatalogStatus] = useState('');
  const [review, setReview] = useState<Review | null>(null);
  const [confirmWarnings, setConfirmWarnings] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [installState, setInstallState] = useState('');
  const [githubSource, setGithubSource] = useState('');
  const [githubPath, setGithubPath] = useState('');
  const [lifecycle, setLifecycle] = useState<Lifecycle | null>(null);
  const [dependencies, setDependencies] = useState<Dependency[]>([]);
  const [dependenciesReady, setDependenciesReady] = useState(false);
  const [dependencyLoadError, setDependencyLoadError] = useState(false);
  const [dependencyReloadKey, setDependencyReloadKey] = useState(0);
  const [dependencyPlan, setDependencyPlan] = useState<Record<string, unknown> | null>(null);
  const [packageReview, setPackageReview] = useState<LocalPackageReview | null>(null);
  const [packageBusy, setPackageBusy] = useState(false);

  const search = async (event?: FormEvent, requestedMode = mode) => {
    event?.preventDefault();
    setLoading(true);
    setError('');
    setActivation('');
    try {
      if (requestedMode !== 'external') {
        try {
          const response = await fetch(buildSkillDiscoveryUrl(apiBaseUrl, { query, capability, tool, source }));
          if (!response.ok) throw new Error(t(`技能检索失败（HTTP ${response.status}）`));
          const data = await response.json() as { results: SkillResult[] };
          setResults(data.results); setSelected(data.results[0] ?? null);
        } catch (cause) {
          setError(cause instanceof Error ? cause.message : t("本地技能检索暂不可用"));
          setResults([]); setSelected(null);
        }
      } else { setResults([]); setSelected(null); }
      if (requestedMode !== 'local') {
        try {
          const response = await fetch(`${apiBaseUrl}/api/skill-catalog/search?q=${encodeURIComponent(query.trim() || 'skills')}`);
          const data = await response.json() as { results: RemoteSkill[]; status: string };
          setRemoteResults(data.results ?? []); setCatalogStatus(data.status === 'available' ? '外部目录在线' : 'external-catalog-unavailable');
        } catch {
          setRemoteResults([]); setCatalogStatus('external-catalog-unavailable');
        }
      } else { setRemoteResults([]); setCatalogStatus(''); }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : t("技能检索暂不可用"));
      setResults([]);
      setSelected(null);
    } finally { setLoading(false); }
  };

  useEffect(() => { void search(); }, [apiBaseUrl]);

  useEffect(() => {
    setLifecycle(null);
    if (!selected) return;
    void fetch(`${apiBaseUrl}/api/skills/lifecycle/${encodeURIComponent(selected.name)}/${encodeURIComponent(selected.version)}`)
      .then(async (response) => response.ok ? response.json() as Promise<Lifecycle> : null)
      .then((value) => setLifecycle(value))
      .catch(() => setLifecycle(null));
  }, [apiBaseUrl, selected?.name, selected?.version]);

  useEffect(() => {
    setDependencies([]);
    setDependenciesReady(false);
    setDependencyLoadError(false);
    if (!selected) return;
    void fetch(`${apiBaseUrl}/api/skills/${encodeURIComponent(selected.name)}/dependencies`)
      .then(async (response) => {
        if (!response.ok) throw new Error('dependency preflight unavailable');
        return await response.json() as { dependencies: Dependency[] };
      })
      .then((value) => {
        setDependencies(value.dependencies ?? []);
        setDependenciesReady(true);
      })
      .catch(() => {
        setDependencies([]);
        setDependencyLoadError(true);
      });
  }, [apiBaseUrl, selected?.name, selected?.version, dependencyReloadKey]);

  const lifecycleAction = async (action: 'remove' | 'trust' | 'pin' | 'unpin' | 'rollback', extra: Record<string, unknown> = {}) => {
    if (!selected) return;
    const reason = window.prompt(`确认 ${action} 操作的审计原因`, `在 Skill Center 明确确认 ${action}`);
    if (!reason?.trim()) return;
    if (!window.confirm(t(`确认对 ${selected.name}@${selected.version} 执行 ${action}？`))) return;
    try {
      const headers = await skillCenterHeaders();
      const decision = await fetch(`${apiBaseUrl}/api/skills/lifecycle/decision`, {
        method: 'POST', headers,
        body: JSON.stringify({ action: action === 'trust' ? 'trust' : action, name: selected.name,
          version: selected.version, reason, ...extra }),
      });
      const decisionResult = await decision.json() as { decision_id?: string; detail?: string };
      if (!decision.ok || !decisionResult.decision_id) throw new Error(decisionResult.detail ?? t("生命周期决策绑定失败"));
      const approval = await fetch(`${apiBaseUrl}/api/skills/lifecycle/approve`, {
        method: 'POST', headers,
        body: JSON.stringify({ decision_id: decisionResult.decision_id }),
      });
      const auth = await approval.json() as { approval_token?: string; detail?: string };
      if (!approval.ok || !auth.approval_token) throw new Error(auth.detail ?? t("生命周期批准失败"));
      const endpoint = action === 'remove' ? 'remove' : action === 'rollback' ? 'rollback' : action === 'trust' ? 'trust' : 'pin';
      const response = await fetch(`${apiBaseUrl}/api/skills/lifecycle/${endpoint}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: selected.name, version: selected.version,
          approval_token: auth.approval_token, ...extra }),
      });
      const result = await response.json() as { detail?: string; status?: string };
      if (!response.ok) throw new Error(result.detail ?? t(`${action} 失败`));
      setInstallState(`生命周期操作完成：${result.status ?? action}`);
      await search();
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : `${action} 失败`); }
  };

  const updateReviewed = async (warningsConfirmed = false) => {
    if (!review || !review.existing_local || review.security.result === 'BLOCK') return;
    if (review.security.result === 'WARN' && !warningsConfirmed) { setConfirmWarnings(true); return; }
    const existing = review.existing_local as { name: string; version: string };
    const action = lifecycleUpdateAction(existing.version, review.record.version);
    const reason = window.prompt('确认更新的审计原因', `审查并批准更新到 ${review.record.version}`);
    if (!reason?.trim()) return;
    setInstalling(true);
    try {
      const headers = await skillCenterHeaders();
      const decision = await fetch(`${apiBaseUrl}/api/skills/lifecycle/decision`, {
        method: 'POST', headers,
        body: JSON.stringify({ action, name: existing.name, version: existing.version,
          acquisition_id: review.acquisition_id, reason,
          warnings_confirmed: warningsConfirmed }),
      });
      const decisionResult = await decision.json() as { decision_id?: string; detail?: string };
      if (!decision.ok || !decisionResult.decision_id) throw new Error(decisionResult.detail ?? t("更新决策绑定失败"));
      const approval = await fetch(`${apiBaseUrl}/api/skills/lifecycle/approve`, {
        method: 'POST', headers,
        body: JSON.stringify({ decision_id: decisionResult.decision_id }),
      });
      const auth = await approval.json() as { approval_token?: string; detail?: string };
      if (!approval.ok || !auth.approval_token) throw new Error(auth.detail ?? t("更新批准失败"));
      const response = await fetch(`${apiBaseUrl}/api/skills/lifecycle/update`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ acquisition_id: review.acquisition_id, version: existing.version,
          approval_token: auth.approval_token }),
      });
      const result = await response.json() as { detail?: string; version?: string };
      if (!response.ok) throw new Error(result.detail ?? t("更新失败"));
      setReview(null); setConfirmWarnings(false);
      setInstallState(`已更新到 ${result.version}，更新前版本已生成回滚快照。`);
      await search();
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : '更新失败'); }
    finally { setInstalling(false); }
  };

  const inspectRemote = async (skill: RemoteSkill) => {
    setReview(null); setInstallState('正在获取不可信内容并执行预检…');
    try {
      const response = await fetch(`${apiBaseUrl}/api/skill-catalog/inspect`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider: skill.provider, external_id: skill.external_id }) });
      const data = await response.json() as Review;
      if (!response.ok) throw new Error((data as unknown as { detail?: string }).detail ?? t("预览获取失败"));
      setReview(data); setInstallState('');
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : '预览获取失败'); }
  };

  const inspectGithub = async () => {
    setReview(null); setInstallState('正在解析公开 GitHub 来源…');
    try {
      const response = await fetch(`${apiBaseUrl}/api/skill-catalog/inspect`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider: 'github', source_url: githubSource, skill_path: githubPath }) });
      const data = await response.json() as Review;
      if (!response.ok) throw new Error((data as unknown as { detail?: string }).detail ?? t("GitHub Skill 获取失败"));
      setReview(data); setInstallState('');
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : 'GitHub Skill 获取失败'); }
  };

  const installReviewed = async (warningsConfirmed = false) => {
    if (!review) return;
    if (review.existing_local
      && (review.existing_local.provenance as Record<string, unknown> | undefined)?.external_id === review.record.external_id) {
      await updateReviewed(warningsConfirmed);
      return;
    }
    const gate = reviewGateState(review.security.result, review.already_installed);
    if (!gate.canInstall) return;
    if (gate.requiresWarningConfirmation && !warningsConfirmed) { setConfirmWarnings(true); return; }
    setInstalling(true); setInstallState('正在记录明确批准并安全安装…');
    try {
      const response = await approveSkillInstallation(apiBaseUrl, review.acquisition_id, warningsConfirmed);
      const data = await response.json() as { detail?: string; name?: string };
      if (!response.ok) throw new Error(data.detail ?? t("安装失败"));
      setInstallState(`已安装 ${data.name}，本地索引已刷新。`); setReview(null); setConfirmWarnings(false); await search();
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : '安装失败'); }
    finally { setInstalling(false); }
  };

  const activate = async (skill: SkillResult) => {
    setActivation('');
    try {
      const response = await fetch(`${apiBaseUrl}/api/skills/${encodeURIComponent(skill.name)}/activate`);
      if (!response.ok) throw new Error(t(`无法打开本地技能（HTTP ${response.status}）`));
      const data = await response.json() as { content: string; dependencies?: { missing?: string[] } };
      const missingItems = Object.entries(data.dependencies ?? {})
        .filter(([, satisfied]) => !satisfied)
        .map(([name]) => name);
      const missing = missingItems.length ? `\n\n缺少依赖：${missingItems.join(', ')}` : '';
      setActivation(`${data.content}${missing}`);
    } catch (cause) {
      setActivation(cause instanceof Error ? cause.message : '无法打开本地技能');
    }
  };

  const inspectPackage = async (file?: File) => {
    if (!file) return;
    setPackageBusy(true); setPackageReview(null); setInstallState('正在本地检查 Skill package…');
    try {
      const response = await fetch(`${apiBaseUrl}/api/skill-packages/inspect`, {
        method: 'POST', headers: { 'Content-Type': 'application/octet-stream', 'X-Atlas-Package-Name': file.name },
        body: await file.arrayBuffer(),
      });
      const data = await response.json() as LocalPackageReview & { detail?: string };
      if (!response.ok) throw new Error(data.detail ?? t("package 检查失败"));
      setPackageReview(data); setInstallState('');
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : 'package 检查失败'); }
    finally { setPackageBusy(false); }
  };

  const importReviewedPackage = async () => {
    if (!packageReview || packageReview.exact_version_conflict || packageReview.security.result === 'BLOCK') return;
    setPackageBusy(true);
    try {
      const headers = await skillCenterHeaders();
      const confirmed = packageReview.security.result !== 'WARN' || confirmWarnings;
      const isUpdate = packageReview.import_state === 'update_candidate';
      const currentVersion = packageReview.existing_version;
      if (isUpdate && !currentVersion) throw new Error(t("已安装版本信息不可用，无法创建更新审查"));
      const action = isUpdate && currentVersion
        ? lifecycleUpdateAction(currentVersion, packageReview.record.version) : 'install';
      const decision = await fetch(`${apiBaseUrl}/api/skills/lifecycle/decision`, {
        method: 'POST', headers,
        body: JSON.stringify({ action, name: packageReview.record.name,
          version: isUpdate ? currentVersion : packageReview.record.version,
          acquisition_id: packageReview.acquisition_id,
          reason: isUpdate ? t("在 Skill Center 审查本地 package 更新/降级候选") : t("在 Skill Center 审查本地 package 并批准导入"),
          warnings_confirmed: confirmed }),
      });
      const choice = await decision.json() as { decision_id?: string; detail?: string };
      if (!decision.ok || !choice.decision_id) throw new Error(choice.detail ?? t("导入决策创建失败"));
      const approval = await fetch(`${apiBaseUrl}/api/skills/lifecycle/approve`, {
        method: 'POST', headers, body: JSON.stringify({ decision_id: choice.decision_id }),
      });
      const auth = await approval.json() as { approval_token?: string; detail?: string };
      if (!approval.ok || !auth.approval_token) throw new Error(auth.detail ?? t("导入审批失败"));
      const response = await fetch(`${apiBaseUrl}/api/skills/lifecycle/${isUpdate ? 'update' : 'install'}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ acquisition_id: packageReview.acquisition_id,
          ...(isUpdate ? { version: currentVersion } : {}),
          approval_token: auth.approval_token, warnings_confirmed: confirmed }),
      });
      const result = await response.json() as { detail?: string; name?: string };
      if (!response.ok) throw new Error(result.detail ?? t("package 导入失败"));
      setPackageReview(null); setConfirmWarnings(false);
      setInstallState(`${isUpdate ? '已更新' : '已导入'} ${result.name ?? packageReview.record.name}，lifecycle 审批已记录。`);
      await search();
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : 'package 导入失败'); }
    finally { setPackageBusy(false); }
  };

  const updatingReview = Boolean(review?.existing_local
    && (review.existing_local.provenance as Record<string, unknown> | undefined)?.external_id === review.record.external_id);

  const prepareDependencies = async () => {
    if (!selected) return;
    setDependencyPlan(null);
    try {
      const headers = await skillCenterHeaders();
      const response = await fetch(`${apiBaseUrl}/api/skills/${encodeURIComponent(selected.name)}/dependencies/prepare`, {
        method: 'POST', headers, body: JSON.stringify({}),
      });
      const data = await response.json() as Record<string, unknown> & { detail?: string };
      if (!response.ok) throw new Error(data.detail ?? t("依赖准备计划失败"));
      setDependencyPlan(data);
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : '依赖准备计划失败'); }
  };

  const approveDependencyPlan = async () => {
    if (!selected || !dependencyPlan) return;
    try {
      const headers = await skillCenterHeaders();
      const decision = await fetch(`${apiBaseUrl}/api/skills/lifecycle/decision`, {
        method: 'POST', headers,
        body: JSON.stringify({ action: 'dependency-install', name: selected.name,
          version: selected.version, dependency_plan_id: dependencyPlan.plan_id,
          reason: t("在 Skill Center 审查并批准依赖准备计划") }),
      });
      const choice = await decision.json() as { decision_id?: string; detail?: string };
      if (!decision.ok || !choice.decision_id) throw new Error(choice.detail ?? t("依赖决策创建失败"));
      const approval = await fetch(`${apiBaseUrl}/api/skills/lifecycle/approve`, {
        method: 'POST', headers, body: JSON.stringify({ decision_id: choice.decision_id }),
      });
      const auth = await approval.json() as { approval_token?: string; detail?: string };
      if (!approval.ok || !auth.approval_token) throw new Error(auth.detail ?? t("依赖审批失败"));
      const response = await fetch(`${apiBaseUrl}/api/skills/dependencies/install`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dependency_plan_id: dependencyPlan.plan_id, approval_token: auth.approval_token }),
      });
      const result = await response.json() as { detail?: string; status?: string; results?: { name: string; status: string }[] };
      if (!response.ok) throw new Error(result.detail ?? t("依赖安装失败"));
      setInstallState(`依赖处理结果：${result.results?.map((item) => `${item.name} ${item.status}`).join('，') ?? result.status}`);
      setDependencyPlan(null);
      const refreshed = await fetch(`${apiBaseUrl}/api/skills/${encodeURIComponent(selected.name)}/dependencies`);
      if (refreshed.ok) setDependencies(((await refreshed.json()) as { dependencies: Dependency[] }).dependencies);
    } catch (cause) { setInstallState(cause instanceof Error ? cause.message : '依赖安装失败'); }
  };

  return <section aria-label={t("技能发现")} className="grid min-w-0 gap-4">
    <header className="flex flex-wrap items-end gap-3">
      <div className="min-w-0 flex-1">
        <h2 className="m-0 text-[17px] font-semibold text-heading">{t(`技能发现`)}</h2>
        <p className="m-0 mt-1 max-w-[70ch] text-[12.5px] leading-relaxed text-fg-3">{t(`本地搜索离线也能用。在线技能要先经过安全审查、你明确批准后才会安装。`)}</p>
      </div>
    </header>

    <div className={cn(panel, 'grid min-w-0 gap-3 p-4')}>
      <div className="flex flex-wrap items-center gap-3">
        <nav className="seg" aria-label={t("技能来源")}>
          {(['local', 'external', 'all'] as const).map((item) => <button type="button" key={item} aria-pressed={mode === item} onClick={() => { setMode(item); void search(undefined, item); }}>{item === 'local' ? t("本地") : item === 'external' ? t("在线目录") : t("全部")}</button>)}
        </nav>
        <label className="ml-auto flex cursor-pointer items-center gap-1.5 rounded-lg bg-card px-2.5 py-1.5 text-[12px] text-fg-2 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)] transition-[background-color,color] duration-150 ease-[var(--ease-out)] hover:bg-hover hover:text-fg">
          <FileArchive size={14} className="text-fg-3" />{packageBusy ? t("正在检查…") : t("选择 ZIP 技能包")}
          <input className="sr-only" aria-label={t("导入技能包")} type="file" accept=".zip,application/zip" disabled={packageBusy} onChange={(event) => void inspectPackage(event.target.files?.[0])} />
        </label>
      </div>
      <form className="grid gap-3" onSubmit={(event) => void search(event)}>
        <div className="flex h-11 min-w-0 items-center gap-2 rounded-xl bg-raised px-3 shadow-[inset_0_1px_0_var(--surface-edge)] ring-1 ring-line focus-within:ring-brand">
          <Search size={17} className="shrink-0 text-fg-3" />
          <input aria-label={t("任务或技能搜索")} value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("描述你要完成的任务…")}
            className="min-w-0 flex-1 border-0 bg-transparent text-[15px] text-fg outline-none placeholder:text-fg-3" />
          <Button type="submit" variant="secondary" size="sm" disabled={loading} className="shrink-0">
            {loading ? <LoaderCircle size={13} className="animate-spin" /> : null}{loading ? t("搜索中…") : t("搜索技能")}
          </Button>
        </div>
        <div className="grid gap-2 sm:grid-cols-3">
          <label className="grid gap-1 text-[12px] text-fg-2">{t("能力")}<input aria-label={t("能力筛选")} value={capability} onChange={(event) => setCapability(event.target.value)} placeholder={t("全部能力")} className={field} /></label>
          <label className="grid gap-1 text-[12px] text-fg-2">{t("工具")}<input aria-label={t("工具筛选")} value={tool} onChange={(event) => setTool(event.target.value)} placeholder={t("全部工具")} className={field} /></label>
          <label className="grid gap-1 text-[12px] text-fg-2">{t("来源")}<input aria-label={t("来源筛选")} value={source} onChange={(event) => setSource(event.target.value)} placeholder={t("全部来源")} className={field} /></label>
        </div>
      </form>
      <p className="m-0 text-[11.5px] leading-[1.6] text-fg-3">{t(`导入本地技能包：导入前会检查清单、路径、链接和哈希，并做安全扫描；安装前还需要你批准。`)}</p>
    </div>

    {mode !== 'local' && <div className="grid gap-2 rounded-xl bg-sunken p-3">
      <div className="flex items-center gap-2 text-[12.5px] font-medium text-fg"><ShieldCheck size={14} className="text-brand" />{t("直接检查 GitHub 上的公开技能")}</div>
      <div className="grid gap-2 sm:grid-cols-2">
        <label className="grid gap-1 text-[12px] text-fg-2">{t("仓库地址")}<input aria-label={t("公开 GitHub 仓库")} value={githubSource} onChange={(event) => setGithubSource(event.target.value)} placeholder="https://github.com/owner/repo" className={field} /></label>
        <label className="grid gap-1 text-[12px] text-fg-2">{t("技能路径")}<input aria-label={t("GitHub Skill 路径")} value={githubPath} onChange={(event) => setGithubPath(event.target.value)} placeholder="skills/example-skill" className={field} /></label>
      </div>
      <div><Button size="sm" variant="secondary" disabled={!githubSource} onClick={() => void inspectGithub()}>{t(`检查这个技能`)}</Button></div>
    </div>}

    {error && <div className="error-note" role="alert">
      <CircleAlert size={16} className="shrink-0" />
      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{t(`${friendlyError(error)}。你仍可继续正常聊天。`)}</span>
      <Button variant="ghost" size="sm" onClick={() => void search()} disabled={loading}>{t(`重试`)}</Button>
    </div>}
    {mode !== 'local' && <div role="status" className="rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-3">{t(`在线目录：${catalogStatus || '等待搜索'}`)}</div>}

    <div className="grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(260px,.85fr)_minmax(320px,1.15fr)]">
      <div className="grid min-w-0 gap-3">
        {mode !== 'external' && <div className={cn(panel, 'overflow-hidden')} aria-label={t("技能检索结果")}>
          {results.map((item) => {
            const active = selected?.name === item.name && selected.version === item.version;
            return <button className={cn('block w-full px-4 py-3 text-left transition-[background-color] duration-150 ease-[var(--ease-out)] hover:bg-hover [&+&]:shadow-[inset_0_1px_0_var(--line)]', active && 'bg-selected')}
              key={`${item.name}@${item.version}`} aria-pressed={active} onClick={() => { setSelected(item); setActivation(''); }}>
              <span className="flex min-w-0 items-center gap-2">
                <strong className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={item.name}>{item.name}</strong>
                <small className="shrink-0 text-[11.5px] tabular-nums text-fg-3">v{item.version} · {item.status}</small>
              </span>
              <p className="m-0 mt-1 line-clamp-2 text-[12.5px] leading-[1.5] text-fg-2">{item.description}</p>
              <small className="mt-1 block truncate text-[11px] tabular-nums text-fg-3" title={t(`匹配分 ${item.relevance_score}`)}>{t(`匹配分 ${item.relevance_score} · ${item.matched_fields.join('、') || '筛选匹配'}`)}</small>
            </button>;
          })}
          {!results.length && !loading && <p role="status" className="m-0 px-4 py-3 text-[12.5px] text-fg-3">{t(`没有匹配的本地技能。可调整关键词或筛选条件。`)}</p>}
          {loading && !results.length && <p role="status" className="m-0 flex items-center gap-2 px-4 py-3 text-[12.5px] text-fg-3"><LoaderCircle size={13} className="animate-spin" />{t("正在检索本地技能…")}</p>}
        </div>}

        {mode !== 'local' && <div className={cn(panel, 'overflow-hidden')} aria-label={t("外部未安装技能")}>
          {remoteResults.map((item) => <article className="grid gap-1 px-4 py-3 [&+&]:shadow-[inset_0_1px_0_var(--line)]" key={`${item.provider}:${item.external_id}`}>
            <div className="flex min-w-0 items-center gap-2">
              <strong className="min-w-0 flex-1 truncate text-[13px] font-medium text-fg" title={item.name}>{item.name}</strong>
              <small className="shrink-0 text-[11.5px] text-fg-3">{item.provider} · {remoteSkillLabel(item.installed)}</small>
            </div>
            <p className="m-0 text-[12px] text-fg-2 [overflow-wrap:anywhere]">{item.source}</p>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <a href={item.source_url} target="_blank" rel="noreferrer" className="min-w-0 [overflow-wrap:anywhere] text-[12px] text-brand hover:underline" title={item.source_url}>{t(`来源仓库`)}</a>
              <span className="flex-1" />
              <Button size="sm" variant="secondary" onClick={() => void inspectRemote(item)}>{item.installed ? t("查看版本冲突") : t("检查与预览")}</Button>
            </div>
          </article>)}
          {!remoteResults.length && <p className="m-0 px-4 py-3 text-[12.5px] text-fg-3">{t(`外部目录没有返回候选。`)}</p>}
        </div>}
      </div>

      {selected ? <article className={cn(panel, 'min-w-0 p-5')} aria-label={t("技能详情")}>
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <small className="block truncate text-[12px] text-fg-3">{selected.source} · {selected.status}</small>
            <h2 className="m-0 mt-0.5 truncate text-[19px] font-semibold text-heading" title={selected.name}>{selected.name}</h2>
          </div>
          <span className="shrink-0 font-mono text-[12.5px] text-fg-3">v{selected.version}</span>
        </div>
        <p className="mb-0 mt-3 text-[13.5px] leading-relaxed text-fg-2">{selected.description}</p>

        <div className="mt-4 grid gap-1">
          <strong className={blockTitle}>{t(`匹配原因`)}</strong>
          {selected.match_reasons.length ? <ul className="m-0 grid gap-1 pl-5 text-[12.5px] leading-relaxed text-fg-2">{selected.match_reasons.map((reason) => <li key={reason}>{reason}</li>)}</ul> : <small className="text-[12.5px] text-fg-3">{t(`该技能符合当前筛选条件。`)}</small>}
        </div>
        <div className="mt-4 grid gap-1">
          <strong className={blockTitle}>{t(`能力 / 工具`)}</strong>
          <p className="m-0 text-[12.5px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{selected.capabilities.join(' · ') || t("未声明能力")} / {selected.tools.join(' · ') || t("未声明工具")}</p>
        </div>

        <div className="mt-4 grid gap-1.5" aria-label={t("依赖预检")}>
          <strong className={blockTitle}>{t(`依赖预检`)}</strong>
          {!dependenciesReady && (dependencyLoadError
            ? <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg bg-danger-soft px-2.5 py-2 text-[12px] text-danger">
                <CircleAlert size={14} className="shrink-0" />
                <span className="min-w-0 flex-1">{t(`依赖预检读取失败，暂不允许激活。`)}</span>
                <Button size="sm" variant="ghost" className="text-danger hover:text-danger" onClick={() => setDependencyReloadKey((value) => value + 1)}>{t(`重试`)}</Button>
              </div>
            : <p className="m-0 text-[12.5px] text-fg-3" role="status">{t(`正在读取依赖状态…`)}</p>)}
          {dependenciesReady && (dependencies.length ? <ul className="m-0 grid gap-1.5 pl-0 list-none">
            {dependencies.map((item) => <li key={`${item.kind}:${item.name}`} className="rounded-lg bg-sunken px-2.5 py-2 text-[12px] leading-[1.5] text-fg-2">
              <strong className="font-mono text-[11.5px] text-fg">{item.kind}: {item.name}</strong> · {item.state}{item.requested ? ` · ${item.requested}` : ''}
              <small className="block text-[11.5px] text-fg-3 [overflow-wrap:anywhere]">{item.source}{item.blocking_reason ? ` · ${item.blocking_reason}` : ''}</small>
            </li>)}
          </ul> : <p className="m-0 text-[12.5px] text-fg-3">{t(`无声明依赖。`)}</p>)}
          {dependenciesReady && dependencies.some((item) => item.state !== 'satisfied') &&
            <div><Button size="sm" variant="secondary" onClick={() => void prepareDependencies()}>{t(`生成依赖准备计划`)}</Button></div>}
          {dependencyPlan && <div role="dialog" aria-label={t("依赖准备计划")} className="rounded-xl bg-sunken p-3">
            <h3 className={sectionTitle}>{t(`依赖准备计划`)}</h3>
            <pre className={cn(codeBlock, 'mt-2 max-h-40')}>{JSON.stringify(dependencyPlan.items, null, 2)}</pre>
            <p className="mb-2 mt-2 text-[12px] leading-relaxed text-fg-3">{t(`仅受支持的 Python package adapter 会执行，其他依赖保持阻塞。执行需要 Skill Center lifecycle 审批。`)}</p>
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="ghost" onClick={() => setDependencyPlan(null)}>{t(`取消`)}</Button>
              <Button size="sm" variant="secondary" onClick={() => void approveDependencyPlan()}>{t(`审查并批准计划`)}</Button>
            </div>
          </div>}
        </div>

        {lifecycle && <div className="mt-4 grid gap-1.5" aria-label={t("生命周期状态")}>
          <strong className={blockTitle}>{t(`生命周期 / Trust / Pin`)}</strong>
          <p className="m-0 text-[12px] leading-relaxed text-fg-2">{t(`状态：${lifecycle.lifecycle.state} · Trust：${lifecycle.lifecycle.trust_state} · Pin：${lifecycle.lifecycle.pin_policy}`)}</p>
          <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] leading-[1.6] text-fg-3">{t(`记录哈希：${lifecycle.lifecycle.content_hash ?? '未知'} · 实际哈希：${lifecycle.lifecycle.actual_hash ?? '不可读取'}`)}</p>
          {lifecycle.lifecycle.drifted && <p role="alert" className="m-0 rounded-lg bg-danger-soft px-2.5 py-1.5 text-[12px] text-danger">{t(`检测到文件漂移；更新、回滚和移除已阻止。`)}</p>}
          <p className="m-0 [overflow-wrap:anywhere] text-[12px] text-fg-3">{t(`来源：${String(lifecycle.provenance.source_url ?? lifecycle.provenance.provider ?? '本地来源')}`)}</p>
          <p className="m-0 text-[12px] leading-relaxed text-fg-3">{t(`依赖状态：${lifecycle.dependency_state.map((item) => `${item.name}: ${item.state}`).join(' · ') || '无声明依赖'}`)}</p>
          <div className="flex flex-wrap gap-2">
            {lifecycle.lifecycle.trust_state === 'unreviewed' && <Button size="sm" variant="secondary" onClick={() => void lifecycleAction('trust', { trust_state: 'trusted' })}>{t(`审查并信任`)}</Button>}
            {lifecycle.lifecycle.trust_state === 'trusted' && <Button size="sm" variant="ghost" onClick={() => void lifecycleAction('trust', { trust_state: 'revoked' })}>{t(`撤销信任`)}</Button>}
            {lifecycle.lifecycle.pin_policy === 'unpinned' ? <><Button size="sm" variant="ghost" onClick={() => void lifecycleAction('pin', { policy: 'exact' })}>{t(`固定版本`)}</Button><Button size="sm" variant="ghost" onClick={() => void lifecycleAction('pin', { policy: 'hash' })}>{t(`固定哈希`)}</Button></> : <Button size="sm" variant="ghost" onClick={() => void lifecycleAction('unpin', { policy: 'unpinned' })}>{t(`解除固定`)}</Button>}
            <Button size="sm" variant="ghost" disabled={lifecycle.lifecycle.drifted} onClick={() => void lifecycleAction('remove')}>{t(`移除 Skill`)}</Button>
          </div>
          <strong className={cn(blockTitle, 'mt-1')}>{t(`生命周期历史`)}</strong>
          <ul className="m-0 grid list-none gap-1 p-0 text-[11.5px] leading-[1.6] text-fg-3">
            {lifecycle.history.map((event) => <li key={event.event_id} className="flex min-w-0 flex-wrap items-center gap-1.5 rounded-lg bg-sunken px-2.5 py-1.5">
              <span className="min-w-0 flex-1 tabular-nums [overflow-wrap:anywhere]">{event.timestamp} · {event.action} · {event.skill_version} · {event.result}</span>
              {Boolean(event.details?.snapshot) && <Button size="sm" variant="ghost" className="px-2" onClick={() => void lifecycleAction('rollback', { event_id: event.event_id })}>{t(`回滚到 ${String(event.details?.snapshot_version ?? event.skill_version)}（${String(event.details?.snapshot_hash ?? '').slice(0, 12)}）`)}</Button>}
            </li>)}
          </ul>
        </div>}

        {dependenciesReady && dependencies.some((item) => item.state !== 'satisfied') && <p role="alert" className="mb-0 mt-3 text-[12px] leading-relaxed text-danger">{t(`依赖状态包含阻塞项；缺失、不兼容或未知的依赖必须先解决，技能不会启动。`)}</p>}
        {canActivateLocalSkill(selected, lifecycle?.lifecycle) && <div className="mt-4"><Button variant="primary" disabled={!dependenciesReady || dependencies.some((item) => item.state !== 'satisfied')} onClick={() => void activate(selected)}><WandSparkles />{t("打开本地技能")}</Button></div>}
        {activation && <>
          <pre className={cn(codeBlock, 'mt-3 max-h-[340px]')} role="status">{activation}</pre>
          <div className="mt-2"><Button size="sm" variant="secondary" onClick={() => onApplySkill(selected.name)}>
            {activeSkills.includes(selected.name) ? t("从后续对话移除此技能") : t("应用到后续 Agent 对话")}
          </Button></div>
          {activeSkills.includes(selected.name) && <p role="status" className="mb-0 mt-2 text-[11.5px] text-fg-3">{t(`此技能会在后续运行时由 Registry 重新校验并应用。`)}</p>}
        </>}
      </article> : <aside className={cn(panel, 'hidden p-4 text-[12.5px] leading-relaxed text-fg-3 lg:block')}>
        <span className="flex items-center gap-1.5 text-fg-2"><Search size={14} className="text-fg-3" />{t("在左侧选择一个技能")}</span>
        <p className="mb-0 mt-2">{t(`这里会显示它的匹配原因、依赖预检和生命周期状态，再决定是否激活。`)}</p>
      </aside>}
    </div>

    {installState && <div role="status" className="rounded-lg bg-sunken px-3 py-2 text-[12px] leading-relaxed text-fg-2 [overflow-wrap:anywhere]">{friendlyError(installState)}</div>}

    {review?.existing_local && (review.existing_local.provenance as Record<string, unknown> | undefined)?.external_id === review.record.external_id && <div className={overlay}>
      <div role="dialog" aria-modal="true" aria-label={t("更新审查")} className={sheet}>
        <h2 className={sectionTitle}>{t(`更新审查：${review.record.name}`)}</h2>
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] leading-[1.6] text-fg-3">{t(`当前版本 ${String(review.existing_local.version)} · 当前哈希 ${String((review.existing_local.provenance as Record<string, unknown> | undefined)?.computed_sha256 ?? '未知')}`)}</p>
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] leading-[1.6] text-fg-3">{t(`候选版本 ${review.record.version} · 候选来源 ${review.record.source_url} · 候选哈希 ${review.computed_sha256}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed">{t(`依赖状态：${review.dependency_state?.map((item) => `${item.name}: ${item.state}`).join(' · ') || '无声明依赖'} · 风险：${review.security.risks.join(', ') || '未发现已知风险模式'}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed">{t(`文件变化：新增 ${review.file_diff?.added.join(', ') || '无'} · 修改 ${review.file_diff?.changed.join(', ') || '无'} · 移除 ${review.file_diff?.removed.join(', ') || '无'}`)}</p>
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={() => setReview(null)}>{t(`取消更新`)}</Button>
          {review.security.result === 'WARN' && <Button variant="secondary" disabled={installing} onClick={() => void updateReviewed(true)}>{t(`二次确认风险并更新`)}</Button>}
          <Button variant="primary" disabled={installing || review.security.result === 'BLOCK'} onClick={() => void updateReviewed()}>{review.security.result === 'BLOCK' ? t("已阻止更新") : t("我已审查并批准更新")}</Button>
        </div>
      </div>
    </div>}

    {review && !updatingReview && !confirmWarnings && <div className={overlay}>
      <div role="dialog" aria-modal="true" aria-label={t("安装前安全审查")} className={sheet}>
        <h2 className={sectionTitle}>{t(`安装前审查：${review.record.name}`)}</h2>
        <p className="m-0 [overflow-wrap:anywhere] text-[12px] text-fg-3">{t(`版本 ${review.record.version} · ${review.record.provider} · ${review.record.source_url}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed">{review.record.description}</p>
        {review.record.integrity_diagnostic?.message && <p role="alert" className="m-0 rounded-lg bg-warn-soft px-3 py-2 text-[12px] leading-relaxed text-warn">{t(`完整性诊断：${review.record.integrity_diagnostic.message}${review.record.integrity_diagnostic.github_source_revision ? ` GitHub revision ${review.record.integrity_diagnostic.github_source_revision}.` : ''}${review.record.integrity_diagnostic.github_tree_sha ? ` Tree ${review.record.integrity_diagnostic.github_tree_sha}.` : ''}${review.record.integrity_diagnostic.github_source_error ? ` ${review.record.integrity_diagnostic.github_source_error}` : ''}`)}</p>}
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{t(`Provider 参考哈希：${review.record.provider_integrity?.provider_computed_hash ?? review.record.integrity_diagnostic?.provider_computed_hash ?? review.record.provider_computed_hash ?? '不可用'}`)}</p>
        <p className="m-0 text-[12.5px]">{t(`安全检查：${review.security.result} · ${review.security.risks.join(', ') || '未发现已知风险模式'}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed">{review.security.note}</p>
        <p className="m-0 [overflow-wrap:anywhere] text-[11.5px] text-fg-3">{t(`审计：${JSON.stringify(review.record.audit ?? '无可用审计')}`)}</p>
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{t(`远程哈希：${review.record.remote_hash ?? '未提供'}`)}</p>
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{t(`本地 SHA-256：${review.computed_sha256}`)}</p>
        <p className="m-0 text-[12.5px]">{t(`验证：${review.validation.result} · 声明依赖：${formatCanonicalDependencies(review.validation.dependencies) || '无'}`)}</p>
        <p className="m-0 text-[12.5px]">{t(`已安装：${review.already_installed ? '是' : '否'} · 目标：${review.install_target}`)}</p>
        {review.already_installed && <section aria-label={t("已安装版本冲突")}>
          <h3 className={cn(sectionTitle, 'text-[13.5px]')}>{t(`本地版本与来源`)}</h3>
          <pre className={cn(codeBlock, 'max-h-40')}>{JSON.stringify({ existing: review.existing_local, incoming: { source: review.record.source_url, hash: review.computed_sha256 } }, null, 2)}</pre>
        </section>}
        <h3 className={cn(sectionTitle, 'text-[13.5px]')}>{t(`文件树与内容预览`)}</h3>
        <ul className="m-0 grid list-none gap-1 p-0 font-mono text-[11.5px] text-fg-2">{Object.keys(review.files).map((file) => <li key={file} className="truncate" title={file}>{file}</li>)}</ul>
        {Object.entries(review.files).map(([file, content]) => <details key={file}>
          <summary className="cursor-pointer select-none text-[12px] text-fg-2 transition-[color] duration-150 ease-[var(--ease-out)] hover:text-fg">{file}</summary>
          <pre className={cn(codeBlock, 'mt-1.5 max-h-52')}>{content}</pre>
        </details>)}
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={() => { setReview(null); setConfirmWarnings(false); }}>{t(`取消`)}</Button>
          <Button variant="primary" disabled={installing || review.security.result === 'BLOCK' || review.already_installed} onClick={() => void installReviewed()}>{review.security.result === 'BLOCK' ? t("已阻止安装") : t("我已审查并批准安装")}</Button>
        </div>
      </div>
    </div>}

    {confirmWarnings && review && <div className={overlay}>
      <div role="dialog" aria-modal="true" aria-label={t("确认风险后安装")} className={cn(sheet, 'max-w-[520px]')}>
        <h2 className={sectionTitle}>{t(`此 Skill 包含风险提示`)}</h2>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{review.security.risks.join('、')}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`风险扫描只提供证据，不能证明内容绝对安全。确认后将安装到 ${review.install_target}。`)}</p>
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={() => setConfirmWarnings(false)}>{t(`返回审查`)}</Button>
          <Button variant="primary" disabled={installing} onClick={() => void installReviewed(true)}>{t(`我理解风险，仍然安装`)}</Button>
        </div>
      </div>
    </div>}

    {packageReview && <div className={overlay}>
      <div role="dialog" aria-modal="true" aria-label={t("本地 Skill package 审查")} className={sheet}>
        <h2 className={sectionTitle}>{t(`本地 package 审查：${packageReview.record.name}`)}</h2>
        <p className="m-0 [overflow-wrap:anywhere] text-[12px] text-fg-3">{t(`版本 ${packageReview.record.version} · 来源 ${packageReview.record.source_url}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{packageReview.record.description}</p>
        <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{t(`内容 SHA-256：${packageReview.computed_sha256}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`安全检查：${packageReview.security.result} · ${packageReview.security.risks.join(', ') || '无已知风险'}`)}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-3">{packageReview.security.note}</p>
        <p className="m-0 text-[12.5px] leading-relaxed text-fg-2">{t(`依赖：${packageReview.dependency_state.map((item) => `${item.kind}:${item.name} ${item.state}`).join(' · ') || '无'}`)}</p>
        <pre className={codeBlock}>{Object.keys(packageReview.files).join('\n')}</pre>
        {packageReview.import_state !== 'new_skill' && <p className="m-0 text-[12px] leading-relaxed" role={packageReview.exact_version_conflict ? 'alert' : 'status'}>{packageReview.import_state === 'update_candidate' ? t(`当前 ${packageReview.record.name}@${packageReview.existing_version} → 候选 ${packageReview.record.version}。`) : ''}{localPackageReviewState(packageReview.import_state).message}</p>}
        {packageReview.security.result === 'WARN' && <label className="flex items-center gap-2 text-[12.5px] text-fg-2"><input type="checkbox" checked={confirmWarnings} onChange={(event) => setConfirmWarnings(event.target.checked)} />{t("我已审查并理解风险")}</label>}
        <div className="flex flex-wrap justify-end gap-2">
          <Button variant="ghost" onClick={() => setPackageReview(null)}>{t(`取消`)}</Button>
          <Button variant="primary" disabled={packageBusy || !localPackageReviewState(packageReview.import_state).canProceed || packageReview.security.result === 'BLOCK' || (packageReview.security.result === 'WARN' && !confirmWarnings)} onClick={() => void importReviewedPackage()}>{localPackageReviewState(packageReview.import_state).action}</Button>
        </div>
      </div>
    </div>}
  </section>;
}