import { localizeTable, t } from '../../services/i18n';
/**
 * Version facts for one installed extension, read through the Atlas HTTP entry.
 *
 * The panel shows the installed version, the published versions newer than it,
 * the peerDependencies/deprecated/dsh facts of the selected target, whether that
 * target is a prerelease, and every check/install failure. Installing the
 * selected version goes through the same cancellable backend installer the
 * console uses; the renderer never contacts a package registry.
 */
import { useEffect, useRef, useState } from 'react';
import { ArrowUpCircle, CircleAlert, LoaderCircle, RefreshCw, X } from 'lucide-react';
import type { PluginInstallSnapshot, PluginRegistryVersions } from '@atlas/backend-adapter';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import {
  cancelPluginInstall, checkPluginVersions, grantPluginBuildApproval, installPluginVersion,
  isPrereleaseVersion, isSemverVersion, parseRegistryList, queryPluginInstall, waitPluginInstall,
} from '../../services/pluginVersions';

type CheckedEntry = { result: PluginRegistryVersions; registry: string; fallbacks: string[] };
type Props = { apiBaseUrl: string; name: string; version: string; onInstalled?: () => void | Promise<void> };

const TERMINAL = new Set(['completed', 'failed', 'cancelled', 'too_late', 'unknown']);
const IN_FLIGHT = new Set(['queued', 'running', 'awaiting_approval', 'cancelling']);
const POLL_ATTEMPTS = 120;
const STATUS_LABELS: Record<string, string> = localizeTable({
  queued: '排队中', running: '安装中', awaiting_approval: '等待构建批准', cancelling: '正在取消',
  cancelled: '已取消', completed: '安装完成', failed: '安装失败', too_late: '操作已结束', unknown: '无法确认请求',
});
const field = 'h-8 rounded-lg bg-sunken px-2.5 text-[12px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]';
const describe = (cause: unknown) => cause instanceof Error ? cause.message : String(cause);
const isAbort = (cause: unknown) => (cause as { name?: string } | null)?.name === 'AbortError';

function factsLabels(facts: PluginRegistryVersions['facts']) {
  const peers = Object.entries(facts.peerDependencies ?? {}).map(([peer, range]) => `${peer}@${range}`);
  const deprecated = facts.deprecated === true ? '是（未提供说明）'
    : typeof facts.deprecated === 'string' && facts.deprecated.trim() ? facts.deprecated : '否';
  const dsh = facts.dsh ?? {};
  const bundle = dsh.bundle;
  const entry = typeof bundle === 'object' && bundle !== null && typeof (bundle as Record<string, unknown>).entry === 'string'
    ? String((bundle as Record<string, unknown>).entry) : '';
  const dshLabel = bundle !== undefined
    ? `已声明 bundle${entry ? `（entry: ${entry}）` : ''}`
    : Object.keys(dsh).length ? JSON.stringify(dsh) : '未声明';
  return { peers: peers.length ? peers.join('、') : '未声明', deprecated, dshLabel };
}

export default function PluginVersionPanel({ apiBaseUrl, name, version, onInstalled }: Props) {
  const [open, setOpen] = useState(false);
  const [registry, setRegistry] = useState('');
  const [fallbacksText, setFallbacksText] = useState('');
  const [checked, setChecked] = useState<CheckedEntry | null>(null);
  const [checkError, setCheckError] = useState('');
  const [checking, setChecking] = useState(false);
  const [install, setInstall] = useState<PluginInstallSnapshot | null>(null);
  const [installError, setInstallError] = useState('');
  const [starting, setStarting] = useState(false);
  const [following, setFollowing] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [approving, setApproving] = useState(false);
  const [timedOut, setTimedOut] = useState(false);
  /** Synchronous guards: a second click in the same tick must not send a second request. */
  const installGuard = useRef(false);
  const cancelGuard = useRef(false);
  const approveGuard = useRef(false);
  const queryGuard = useRef(false);
  /** Every start/cancel/approve/query owns a generation; older responses are discarded. */
  const generation = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const validVersion = isSemverVersion(version);
  const result = checked?.result ?? null;
  const dirty = Boolean(checked && (registry.trim() !== checked.registry
    || parseRegistryList(fallbacksText).join('\n') !== checked.fallbacks.join('\n')));
  const pendingInstall = Boolean(install && IN_FLIGHT.has(install.status));
  const operationBusy = starting || following || cancelling || approving;

  // The catalog reloads after a completed install. A changed installed version
  // makes the old comparison stale; keep the registry inputs and install status.
  useEffect(() => { setChecked(null); setCheckError(''); setInstallError(''); setTimedOut(false); }, [version]);
  useEffect(() => () => {
    generation.current += 1;
    abortRef.current?.abort();
  }, []);

  const releaseOperation = (gen: number) => {
    if (gen !== generation.current) return;
    installGuard.current = false;
    setStarting(false); setFollowing(false); setCancelling(false); setApproving(false);
  };

  const settle = async (snapshot: PluginInstallSnapshot, gen: number) => {
    if (snapshot.status === 'completed') await onInstalled?.();
    if (gen !== generation.current) return;
    installGuard.current = false;
    setStarting(false); setFollowing(false); setCancelling(false); setApproving(false);
    setTimedOut(false);
  };

  const runCheck = async (selectedVersion?: string) => {
    if (!registry.trim()) { setCheckError('请填写注册表 URL。'); return; }
    const fallbacks = parseRegistryList(fallbacksText);
    setChecking(true); setCheckError('');
    try {
      const response = await checkPluginVersions(apiBaseUrl, {
        name, registry: registry.trim(), installed: version,
        ...(selectedVersion ? { version: selectedVersion } : {}),
        fallbackRegistries: fallbacks,
      });
      setChecked({ result: response, registry: registry.trim(), fallbacks });
    } catch (cause) {
      // Keep the entered registry/fallbacks and the last successful answer.
      setCheckError(describe(cause));
    } finally { setChecking(false); }
  };

  const follow = async (requestId: string, gen: number, signal: AbortSignal) => {
    try {
      for (let attempt = 0; attempt < POLL_ATTEMPTS; attempt += 1) {
        const snapshot = await waitPluginInstall(apiBaseUrl, requestId, 1000, signal);
        if (gen !== generation.current) return;
        setInstall(snapshot);
        if (snapshot.status === 'awaiting_approval') { setFollowing(false); return; }
        if (TERMINAL.has(snapshot.status)) { await settle(snapshot, gen); return; }
      }
      if (gen !== generation.current) return;
      setFollowing(false);
      setTimedOut(true);
    } catch (cause) {
      if (gen !== generation.current || isAbort(cause)) return;
      setInstallError(describe(cause));
      releaseOperation(gen);
    }
  };

  const installSelected = async () => {
    if (!checked || installGuard.current) return;
    installGuard.current = true;
    const entry = checked;
    const gen = ++generation.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setInstallError(''); setTimedOut(false); setInstall(null); setStarting(true);
    try {
      const snapshot = await installPluginVersion(apiBaseUrl, {
        name, version: entry.result.target_version, registry: entry.registry,
        fallbackRegistries: entry.fallbacks,
      });
      if (gen !== generation.current) return;
      setInstall(snapshot);
      setStarting(false);
      await follow(snapshot.requestId, gen, controller.signal);
    } catch (cause) {
      if (gen !== generation.current) return;
      if (!isAbort(cause)) setInstallError(describe(cause));
      releaseOperation(gen);
    }
  };

  const cancelInstall = async () => {
    if (!install || cancelGuard.current) return;
    cancelGuard.current = true;
    const requestId = install.requestId;
    const gen = ++generation.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    // The cancellation owns completion now; the follow loop was aborted above.
    installGuard.current = false;
    setCancelling(true); setTimedOut(false);
    try {
      const snapshot = await cancelPluginInstall(apiBaseUrl, requestId);
      if (gen !== generation.current) return;
      setInstall(snapshot);
      if (TERMINAL.has(snapshot.status)) {
        // A terminal cancel response never reaches follow's finally: settle here.
        await settle(snapshot, gen);
        return;
      }
      setCancelling(false);
      await follow(requestId, gen, controller.signal);
    } catch (cause) {
      if (gen !== generation.current) return;
      if (!isAbort(cause)) setInstallError(describe(cause));
      releaseOperation(gen);
    } finally { cancelGuard.current = false; }
  };

  const approveBuild = async (packageName: string) => {
    if (!install || approveGuard.current) return;
    approveGuard.current = true;
    const requestId = install.requestId;
    const gen = ++generation.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setApproving(true); setInstallError(''); setTimedOut(false);
    try {
      await grantPluginBuildApproval(apiBaseUrl, requestId, packageName);
      if (gen !== generation.current) return;
      setApproving(false);
      await follow(requestId, gen, controller.signal);
    } catch (cause) {
      if (gen !== generation.current) return;
      if (!isAbort(cause)) setInstallError(describe(cause));
      releaseOperation(gen);
    } finally { approveGuard.current = false; }
  };

  const queryInstall = async () => {
    if (!install || queryGuard.current) return;
    queryGuard.current = true;
    const requestId = install.requestId;
    const gen = ++generation.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setFollowing(true); setTimedOut(false); setInstallError('');
    try {
      const snapshot = await queryPluginInstall(apiBaseUrl, requestId);
      if (gen !== generation.current) return;
      setInstall(snapshot);
      if (snapshot.status === 'awaiting_approval') { setFollowing(false); return; }
      if (TERMINAL.has(snapshot.status)) { await settle(snapshot, gen); return; }
      await follow(requestId, gen, controller.signal);
    } catch (cause) {
      if (gen !== generation.current) return;
      if (!isAbort(cause)) { setInstallError(describe(cause)); setTimedOut(true); }
      releaseOperation(gen);
    } finally { queryGuard.current = false; }
  };

  return <section className="col-span-2 grid gap-2 rounded-xl bg-sunken/70 p-3 shadow-[inset_0_0_0_1px_var(--line)]" aria-label={t(`${name} 插件版本`)}>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="flex flex-wrap items-center gap-2 text-[11.5px] text-fg-3">
        <span>{t(`当前版本`)}</span>
        <span className="rounded-md bg-sunken px-1.5 py-0.5 font-mono text-[11px] text-fg">{version || t("未声明")}</span>
        {validVersion && isPrereleaseVersion(version) && <span className="rounded-md bg-selected px-1.5 py-0.5 text-[10px] text-brand">{t(`预发布`)}</span>}
        {!validVersion && <span className="text-danger">{t(`不是语义化版本，无法读取升级`)}</span>}
      </div>
      <Button size="sm" variant="ghost" disabled={!validVersion} aria-expanded={open} onClick={() => setOpen((value) => !value)}>
        <ArrowUpCircle />{open ? t("收起版本区") : t("检查升级")}
      </Button>
    </div>

    {open && <div className="grid gap-2">
      <div className="grid gap-2 md:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] md:items-end">
        <label className="grid gap-1 text-[11px] text-fg-3">{t("注册表 URL")}
          <input aria-label={t("注册表 URL")} value={registry} onChange={(event) => setRegistry(event.target.value)} placeholder="https://registry.example.com/" className={cn(field, 'font-mono text-[11.5px]')} />
        </label>
        <label className="grid gap-1 text-[11px] text-fg-3">{t("回退注册表（可选，逗号或换行分隔）")}
          <input aria-label={t("回退注册表")} value={fallbacksText} onChange={(event) => setFallbacksText(event.target.value)} placeholder="https://mirror.example.com/" className={cn(field, 'font-mono text-[11.5px]')} />
        </label>
        <Button size="sm" disabled={checking || !validVersion} onClick={() => void runCheck()}><RefreshCw className={checking ? 'animate-spin' : ''} />{checking ? t("正在读取…") : t("读取版本")}</Button>
      </div>

      {checkError && <p role="alert" className="rounded-lg bg-danger-soft p-2 text-[11.5px] text-danger">{t(`版本检查失败：${checkError}${result && '（下面是上一次成功读取的结果，注册表输入保持不变。）'}`)}</p>}

      {result && <div className="grid gap-2 rounded-lg bg-sunken p-2.5" role="status" aria-label={t("插件版本结果")}>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-fg-3">
          <span>{t("当前安装")} <b className="font-mono text-fg">{result.installed}</b></span>
          <span>{t("目标版本")} <b className="font-mono text-fg">{result.target_version}</b>{isPrereleaseVersion(result.target_version) && <span className="ml-1 rounded-md bg-selected px-1.5 py-0.5 text-[10px] text-brand">{t(`预发布`)}</span>}</span>
          <span>{t("来源")} <span className="font-mono">{result.registry}</span></span>
          <span>{t(`计划 ${result.registryPlan.registries.map((item) => item ?? 'pnpm 默认').join(' → ')}`)}</span>
        </div>
        {dirty && <p className="rounded-lg bg-danger-soft p-2 text-[11.5px] text-danger">{t(`注册表输入已修改；请重新读取版本后再安装，安装会沿用检查时的来源。`)}</p>}
        <div className="grid gap-1">
          <p className="text-[11.5px] text-fg-2">{t(`可用升级`)}</p>
          {result.newer_versions.length
            ? <div className="flex flex-wrap gap-1.5">{result.newer_versions.map((item) => <button key={item} type="button" aria-pressed={item === result.target_version}
              onClick={() => void runCheck(item)}
              className={cn('inline-flex items-center gap-1 rounded-md px-2 py-1 font-mono text-[11px] shadow-[inset_0_0_0_1px_var(--line)]', item === result.target_version ? 'bg-selected text-brand' : 'bg-sunken text-fg-2 hover:bg-hover')}>
              {item}{isPrereleaseVersion(item) && <span className="rounded bg-sunken px-1 text-[9px]">{t(`预发布`)}</span>}
            </button>)}</div>
            : <p className="text-[11px] text-fg-3">{t(`没有比当前版本更新的版本。`)}</p>}
        </div>
        <dl className="grid gap-1 text-[11px] sm:grid-cols-2">
          <div className="flex gap-1"><dt className="text-fg-3">{t(`预发布：`)}</dt><dd className="text-fg-2">{isPrereleaseVersion(result.target_version) ? '是' : '否'}</dd></div>
          <div className="flex gap-1"><dt className="text-fg-3">peerDependencies：</dt><dd className="min-w-0 break-words text-fg-2">{factsLabels(result.facts).peers}</dd></div>
          <div className="flex gap-1"><dt className="text-fg-3">deprecated：</dt><dd className={cn('min-w-0 break-words', result.facts.deprecated === true || typeof result.facts.deprecated === 'string' ? 'text-danger' : 'text-fg-2')}>{factsLabels(result.facts).deprecated}</dd></div>
          <div className="flex gap-1"><dt className="text-fg-3">dsh：</dt><dd className="min-w-0 break-words text-fg-2">{factsLabels(result.facts).dshLabel}</dd></div>
        </dl>
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="primary" disabled={dirty || operationBusy || pendingInstall} onClick={() => void installSelected()}><ArrowUpCircle />{t("安装所选版本")} {result.target_version}</Button>
          {install && IN_FLIGHT.has(install.status) && <Button size="sm" variant="danger" disabled={cancelling || install.status === 'cancelling'} onClick={() => void cancelInstall()}><X />{t("取消安装")}</Button>}
        </div>
        {install && <div className="grid gap-1 rounded-lg bg-sunken p-2 text-[11.5px]" role="status" aria-label={t("插件安装状态")}>
          <p className="flex items-center gap-1.5 text-fg-2">{IN_FLIGHT.has(install.status) && <LoaderCircle size={12} className="animate-spin" />}{install.status === 'failed' && <CircleAlert size={12} className="text-danger" />}
            {STATUS_LABELS[install.status] ?? install.status}{install.phase ? ` · ${install.phase}` : ''}
            <span className="font-mono text-[10px] text-fg-3">{install.requestId}</span></p>
          {install.status === 'awaiting_approval' && <div className="grid gap-1"><p className="text-fg-3">{t(`依赖构建脚本需要批准；批准只作用于本次安装请求。`)}</p>
            {(install.approvalRequired ?? []).map((packageName) => <Button key={packageName} size="sm" disabled={approving || cancelling} onClick={() => void approveBuild(packageName)}>{t(`允许构建 ${packageName}`)}</Button>)}</div>}
          {install.status === 'failed' && <p className="whitespace-pre-wrap text-danger">{install.failureSummary || install.failureKind || t("安装失败")}{install.failureAttribution ? t(`（归因：${install.failureAttribution}）`) : ''}</p>}
          {install.registryAttempts && install.registryAttempts.length > 0 && <p className="font-mono text-[10px] text-fg-3">{install.registryAttempts.map((attempt) => `${attempt.registry ?? t("pnpm 默认")}: ${attempt.ok ? 'ok' : attempt.failureKind ?? 'failed'}`).join(' · ')}</p>}
        </div>}
        {timedOut && install && <div role="status" aria-label={t("安装状态查询")} className="grid gap-1 rounded-lg bg-sunken p-2 text-[11.5px] text-fg-2">
          <p>{t(`已停止轮询；安装可能仍在后台进行。可查询当前状态，无需刷新整个目录。`)}</p>
          <Button size="sm" disabled={following || cancelling || approving} onClick={() => void queryInstall()}>{t(`查询安装状态`)}</Button>
        </div>}
      </div>}
      {installError && <p role="alert" className="rounded-lg bg-danger-soft p-2 text-[11.5px] text-danger">{t(`安装失败：${installError}`)}</p>}
    </div>}
  </section>;
}