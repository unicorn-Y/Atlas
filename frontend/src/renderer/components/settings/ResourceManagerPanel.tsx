import { localizeTable, t } from '../../services/i18n';
import { Fragment, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Cpu, ListTree, RefreshCw, Server } from 'lucide-react';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';
import type { ElectronAppMetric } from '../../../shared/ipc';

/** Auto-refresh cadence while the panel is visible. */
export const RESOURCE_POLL_MS = 3000;

export type ResourceRole = 'host' | 'electron' | 'renderer' | 'gpu' | 'utility' | 'mcp' | 'agent' | 'task' | 'other';

export type ResourceProcess = {
  pid: number;
  ppid: number;
  name: string;
  cmdline: string;
  cpu_percent: number | null;
  memory_rss: number | null;
  role: ResourceRole | string;
  /** Owning plugin for a plugin-contributed MCP process; null when unattributed. */
  plugin?: string | null;
};

export type ResourceGroup = {
  role: string;
  label: string;
  count: number;
  cpu_percent: number;
  memory_rss: number;
};

/** Per-plugin rollup across every role (MCP servers and their helper processes). */
export type ResourcePluginSummary = {
  name: string;
  count: number;
  cpu_percent: number;
  memory_rss: number;
};

export type ResourceSnapshot = {
  schema_version?: number;
  generated_at?: string;
  sample_seconds?: number;
  scope?: string;
  remote_sampled?: boolean;
  system: {
    cpu_percent: number | null;
    memory_total: number | null;
    memory_used: number | null;
    logical_cpus: number | null;
  };
  atlas: {
    pid: number;
    cpu_percent: number | null;
    memory_rss: number | null;
  };
  processes: ResourceProcess[];
  groups: ResourceGroup[];
  totals: {
    count: number;
    cpu_percent: number;
    memory_rss: number;
  };
  /** Absent on backends that predate plugin attribution. */
  plugins?: ResourcePluginSummary[] | null;
};

const ROLE_LABELS: Record<string, string> = localizeTable({
  host: '基础服务',
  electron: 'Electron 主进程',
  renderer: '渲染进程',
  gpu: 'GPU 进程',
  utility: 'Utility 进程',
  mcp: 'MCP 服务',
  agent: 'Agent 进程',
  task: '任务进程',
  other: '其他进程',
});

function isNumber(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function isValidPid(pid: number | null | undefined): pid is number {
  return isNumber(pid) && Number.isInteger(pid) && pid > 0;
}

function sumOf(values: Array<number | null | undefined>): number {
  return values.reduce<number>((total, value) => total + (isNumber(value) ? value : 0), 0);
}

function normalizedRole(role: ElectronAppMetric['role'] | string): ResourceRole {
  return role === 'electron' || role === 'renderer' || role === 'gpu' || role === 'utility' ? role : 'other';
}

/** One Electron process as a table row. It carries no command line or path. */
function electronRow(metric: ElectronAppMetric): ResourceProcess {
  const role = normalizedRole(metric?.role);
  return {
    pid: metric.pid,
    ppid: 0,
    name: metric.name?.trim() || ROLE_LABELS[role] || role,
    cmdline: '',
    cpu_percent: isNumber(metric.cpu_percent) ? metric.cpu_percent : null,
    memory_rss: isNumber(metric.memory_rss) ? metric.memory_rss : null,
    role,
  };
}

/** Recompute per-role aggregates from merged rows, keeping the backend's group order/labels. */
function aggregateGroups(rows: ResourceProcess[], previous: ResourceGroup[]): ResourceGroup[] {
  const labels = new Map<string, string>();
  const order: string[] = [];
  for (const group of previous) {
    if (!labels.has(group.role)) { labels.set(group.role, group.label); order.push(group.role); }
  }
  for (const row of rows) {
    if (!labels.has(row.role)) { labels.set(row.role, ROLE_LABELS[row.role] ?? row.role); order.push(row.role); }
  }
  return order.map((role) => {
    const roleRows = rows.filter((row) => row.role === role);
    return {
      role,
      label: labels.get(role) ?? role,
      count: roleRows.length,
      cpu_percent: sumOf(roleRows.map((row) => row.cpu_percent)),
      memory_rss: sumOf(roleRows.map((row) => row.memory_rss)),
    };
  }).filter((group) => group.count > 0);
}

/** Fold Electron's own metrics (Browser/renderer/GPU/utility) into the backend
 * psutil tree. A pid already present keeps the backend row, its name and its
 * role group, while CPU/memory take Electron's fresher sample. New pids become
 * extra rows in their Electron role group. Groups and totals are recomputed
 * from the merged rows; without usable metrics the snapshot is returned as-is,
 * so web builds and tests without a desktop bridge render exactly as before.
 */
export function mergeElectronMetrics(
  snapshot: ResourceSnapshot,
  metrics: readonly ElectronAppMetric[] | null | undefined,
): ResourceSnapshot {
  if (!Array.isArray(metrics) || metrics.length === 0) return snapshot;
  const rows = snapshot.processes.map((process) => ({ ...process }));
  const indexByPid = new Map<number, number>();
  rows.forEach((row, index) => { if (!indexByPid.has(row.pid)) indexByPid.set(row.pid, index); });
  let merged = false;
  for (const metric of metrics) {
    if (!isValidPid(metric?.pid)) continue;
    const existingIndex = indexByPid.get(metric.pid);
    if (existingIndex !== undefined) {
      const existing = rows[existingIndex];
      const cpu = isNumber(metric.cpu_percent) ? metric.cpu_percent : existing.cpu_percent;
      const memory = isNumber(metric.memory_rss) ? metric.memory_rss : existing.memory_rss;
      if (cpu !== existing.cpu_percent || memory !== existing.memory_rss) {
        rows[existingIndex] = { ...existing, cpu_percent: cpu, memory_rss: memory };
        merged = true;
      }
      continue;
    }
    indexByPid.set(metric.pid, rows.length);
    rows.push(electronRow(metric));
    merged = true;
  }
  if (!merged) return snapshot;
  return {
    ...snapshot,
    processes: rows,
    groups: aggregateGroups(rows, snapshot.groups),
    totals: {
      count: rows.length,
      cpu_percent: sumOf(rows.map((row) => row.cpu_percent)),
      memory_rss: sumOf(rows.map((row) => row.memory_rss)),
    },
  };
}

/**
 * The "MCP 插件" summary: the backend's rollup when present, otherwise derived
 * from attributed rows so a partial snapshot still gets a useful section.
 * An empty result means "no plugin data" and keeps the pre-plugin UI.
 */
export function summarizePlugins(
  rows: readonly ResourceProcess[],
  provided: readonly ResourcePluginSummary[] | null | undefined,
): ResourcePluginSummary[] {
  const declared = Array.isArray(provided)
    ? provided.filter((item): item is ResourcePluginSummary => (
      item !== null && typeof item === 'object'
      && typeof item.name === 'string' && item.name.length > 0
    ))
    : [];
  if (declared.length) return [...declared];
  const buckets = new Map<string, ResourcePluginSummary>();
  for (const row of rows) {
    const name = row.plugin?.trim();
    if (!name) continue;
    const bucket = buckets.get(name) ?? { name, count: 0, cpu_percent: 0, memory_rss: 0 };
    bucket.count += 1;
    bucket.cpu_percent += isNumber(row.cpu_percent) ? row.cpu_percent : 0;
    bucket.memory_rss += isNumber(row.memory_rss) ? row.memory_rss : 0;
    buckets.set(name, bucket);
  }
  return Array.from(buckets.values()).sort((left, right) => left.name.localeCompare(right.name));
}

/** Plugin owner counts inside one role group, used as MCP sub-labels. */
function pluginBreakdown(rows: readonly ResourceProcess[]): Array<{ name: string; count: number }> {
  const counts = new Map<string, number>();
  for (const row of rows) {
    const name = row.plugin?.trim();
    if (!name) continue;
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  return Array.from(counts.entries())
    .map(([name, count]) => ({ name, count }))
    .sort((left, right) => left.name.localeCompare(right.name));
}

/** Read the desktop bridge's metric sample; Web builds and errors yield no extra rows. */
async function readElectronMetrics(): Promise<ElectronAppMetric[]> {
  if (typeof window === 'undefined') return [];
  try {
    const value = await window.atlasDesktop?.getAppMetrics?.();
    return Array.isArray(value) ? value : [];
  } catch {
    return [];
  }
}

function formatCpu(value: number | null | undefined): string {
  return isNumber(value) ? `${value.toFixed(1)}%` : '未知';
}

function megabytesOf(bytes: number | null | undefined): number | null {
  return isNumber(bytes) ? bytes / 1048576 : null;
}

function formatMegabytes(bytes: number | null | undefined): string {
  const value = megabytesOf(bytes);
  return value === null ? '未知' : `${value.toFixed(1)} MB`;
}

function formatGigabytes(bytes: number | null | undefined): string {
  return isNumber(bytes) ? `${(bytes / 1073741824).toFixed(1)} GB` : '未知';
}

function memorySharePercent(used: number | null | undefined, total: number | null | undefined): number | null {
  if (!isNumber(used) || !isNumber(total) || total <= 0) return null;
  return Math.min(100, Math.max(0, (used / total) * 100));
}

function MetricCard({ label, icon, children }: { label: string; icon: ReactNode; children: ReactNode }) {
  return <article aria-label={label} className="grid min-w-0 content-start gap-0.5 rounded-xl bg-sunken p-3">
    <div className="flex items-center gap-1.5 text-[11.5px] text-fg-3">{icon}{label}</div>
    {children}
  </article>;
}

export default function ResourceManagerPanel({ apiBaseUrl, pollIntervalMs = RESOURCE_POLL_MS }: { apiBaseUrl: string; pollIntervalMs?: number }) {
  const alive = usePanelAlive();
  const [snapshot, setSnapshot] = useState<ResourceSnapshot | null>(null);
  const [appMetrics, setAppMetrics] = useState<ElectronAppMetric[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  // Rendering in a non-DOM context (SSR markdown tests) still mounts the
  // component; there is no visibility signal there, so treat it as visible.
  const [visible, setVisible] = useState(() => (
    typeof document === 'undefined' || document.visibilityState !== 'hidden'
  ));

  const refresh = useCallback(async () => {
    // Both samples belong to the same poll: the backend psutil tree plus the
    // desktop bridge's Chromium metrics when Electron is present.
    const metricsRequest = readElectronMetrics();
    try {
      const next = await api<ResourceSnapshot>(apiBaseUrl, '/api/resources/snapshot');
      const metrics = await metricsRequest;
      if (!alive.current) return;
      setSnapshot(next);
      setAppMetrics(metrics);
      setError('');
    } catch (cause) {
      if (alive.current) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [alive, apiBaseUrl]);

  const manualRefresh = useCallback(async () => {
    if (refreshing) return;
    setRefreshing(true);
    await refresh();
    if (alive.current) setRefreshing(false);
  }, [alive, refresh, refreshing]);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const onVisibilityChange = () => setVisible(document.visibilityState !== 'hidden');
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, []);

  // The interval only exists while the page is visible. Hiding the page tears
  // it down; coming back refreshes once immediately and then resumes the poll.
  useEffect(() => {
    if (!visible || typeof window === 'undefined') return;
    void refresh();
    const timer = window.setInterval(() => { if (alive.current) void refresh(); }, pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [alive, pollIntervalMs, refresh, visible]);

  // The display snapshot folds in Electron's own process metrics on every poll.
  // With no desktop bridge (web/tests) this is exactly the backend snapshot.
  const display = useMemo(
    () => (snapshot ? mergeElectronMetrics(snapshot, appMetrics) : null),
    [appMetrics, snapshot],
  );

  const electronSummary = useMemo(() => {
    const metrics = appMetrics.filter((metric) => isValidPid(metric?.pid));
    if (!metrics.length) return null;
    return {
      count: metrics.length,
      cpu_percent: sumOf(metrics.map((metric) => metric.cpu_percent)),
      memory_rss: sumOf(metrics.map((metric) => metric.memory_rss)),
    };
  }, [appMetrics]);

  const grouped = useMemo(() => {
    if (!display) return [];
    const known = new Set(display.groups.map((group) => group.role));
    const order = display.groups.map((group) => group.role);
    for (const process of display.processes) {
      if (!known.has(process.role)) { known.add(process.role); order.push(process.role); }
    }
    return order.map((role) => ({
      role,
      label: display.groups.find((group) => group.role === role)?.label ?? ROLE_LABELS[role] ?? role,
      group: display.groups.find((group) => group.role === role),
      rows: display.processes.filter((process) => process.role === role),
    })).filter((entry) => entry.rows.length > 0);
  }, [display]);

  // Older backends send no plugin data at all; then the table keeps its
  // original five columns and the plugin summary is not rendered.
  const plugins = useMemo(
    () => (display ? summarizePlugins(display.processes, display.plugins) : []),
    [display],
  );
  const showPlugins = plugins.length > 0
    || (display?.processes.some((process) => Boolean(process.plugin?.trim())) ?? false);
  const columnCount = showPlugins ? 6 : 5;

  const share = display
    ? memorySharePercent(display.system.memory_used, display.system.memory_total)
    : null;

  return <section aria-label={t("资源管理器")} className="grid gap-3 rounded-2xl bg-surface p-4 shadow-[inset_0_0_0_1px_var(--line)]">
    <header className="flex flex-wrap items-center gap-2">
      <div className="min-w-0 flex-1">
        <h3 className="m-0 text-[15px] font-semibold text-heading">{t(`资源管理器`)}</h3>
        <p className="m-0 mt-0.5 text-[11.5px] text-fg-3">
          {visible ? t(`本机进程树 · 每 ${RESOURCE_POLL_MS / 1000} 秒自动刷新`) : t("本机进程树 · 页面隐藏，自动刷新已暂停")}
        </p>
      </div>
      {typeof window !== 'undefined' && window.atlasDesktop?.openResourceManagerWindow && (
        <button type="button" onClick={() => window.atlasDesktop?.openResourceManagerWindow?.()}
          className="pressable inline-flex h-8 items-center gap-1.5 rounded-lg bg-sunken px-2.5 text-[11.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg">
          {t("在新窗口打开")}
        </button>
      )}
      <button type="button" aria-label={t("刷新资源占用")} disabled={refreshing}
        onClick={() => void manualRefresh()}
        className="pressable inline-flex h-8 items-center gap-1.5 rounded-lg bg-sunken px-2.5 text-[11.5px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg disabled:opacity-50">
        <RefreshCw size={13} className={refreshing ? 'spin' : undefined} />{refreshing ? t("刷新中…") : t("刷新")}
      </button>
    </header>

    {error && <p role="alert" className="m-0 text-[11.5px] text-danger [overflow-wrap:anywhere]">{t(`读取资源占用失败：${error}`)}</p>}
    {loading && !snapshot && <p role="status" className="m-0 text-[12px] text-fg-3">{t(`正在读取资源占用…`)}</p>}
    {!loading && !snapshot && <button type="button" onClick={() => void manualRefresh()}
      className="justify-self-start rounded-lg border border-line px-2.5 py-1 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">{t("重新读取")}</button>}

    {display && <>
      <div aria-label={t("资源指标")} className="grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(170px,1fr))]">
        <MetricCard label={t("整机资源")} icon={<Cpu size={13} />}>
          <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatCpu(display.system.cpu_percent)}</p>
          <p className="m-0 text-[11px] tabular-nums text-fg-3">{isNumber(display.system.logical_cpus) ? t(`${display.system.logical_cpus} 个逻辑核心`) : t("逻辑核心未知")}</p>
          <p className="m-0 mt-1 text-[11.5px] tabular-nums text-fg-2">{t(`内存 ${formatGigabytes(display.system.memory_used)} / ${formatGigabytes(display.system.memory_total)}${share === null ? '' : `（${share.toFixed(0)}%）`}`)}</p>
          <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-line" role="img"
            aria-label={share === null ? '整机内存占用未知' : `整机内存占用 ${share.toFixed(0)}%`}>
            <div className="h-full rounded-full bg-brand" style={{ width: `${share ?? 0}%` }} />
          </div>
        </MetricCard>
        <MetricCard label={t("Atlas 自身资源")} icon={<Server size={13} />}>
          <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatCpu(display.atlas.cpu_percent)}</p>
          <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`内存 ${formatMegabytes(display.atlas.memory_rss)}`)}</p>
          <p className="m-0 text-[11px] tabular-nums text-fg-3">PID {display.atlas.pid}</p>
          {electronSummary && <p className="m-0 text-[11px] tabular-nums text-fg-3">
            {t(`Electron ${electronSummary.count} 个进程 · CPU ${formatCpu(electronSummary.cpu_percent)} · 内存 ${formatMegabytes(electronSummary.memory_rss)}`)}
          </p>}
        </MetricCard>
        <MetricCard label={t("进程总数")} icon={<ListTree size={13} />}>
          <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{display.totals.count}</p>
          <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`CPU 合计 ${formatCpu(display.totals.cpu_percent)}`)}</p>
          <p className="m-0 text-[11px] tabular-nums text-fg-3">{t(`内存合计 ${formatMegabytes(display.totals.memory_rss)}`)}</p>
        </MetricCard>
      </div>

      {display.processes.length ? <div className="overflow-auto rounded-xl border border-line" aria-label={t("进程列表")}>
        <table className={`w-full ${showPlugins ? 'min-w-[640px]' : 'min-w-[560px]'} border-collapse text-left text-[11.5px] tabular-nums`}>
          <thead>
            <tr className="bg-sunken text-fg-3">
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`角色`)}</th>
              {showPlugins && <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`插件`)}</th>}
              <th scope="col" className="px-2.5 py-1.5 font-medium">PID</th>
              <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`名称`)}</th>
              <th scope="col" className="px-2.5 py-1.5 text-right font-medium">CPU</th>
              <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t(`内存（MB）`)}</th>
            </tr>
          </thead>
          <tbody>
            {grouped.map(({ role, label, group, rows }) => {
              // The MCP group keeps role grouping but shows which plugin owns
              // each contributed server (#sub-labels), so mixed ownership is
              // visible without opening the rows.
              const breakdown = role === 'mcp' && showPlugins ? pluginBreakdown(rows) : [];
              return <Fragment key={role}>
                <tr className="border-t border-line bg-sunken/60">
                  <th scope="rowgroup" colSpan={columnCount} className="px-2.5 py-1.5 text-left text-[11px] font-medium text-fg-2">{t(`
 ${label} · ${rows.length} 个 · CPU ${formatCpu(group?.cpu_percent)} · 内存 ${formatMegabytes(group?.memory_rss)}
 `)}{breakdown.length > 0 && <span className="ml-1.5 font-normal text-fg-3">{t(`插件 ${breakdown.map((item) => `${item.name} ×${item.count}`).join(' · ')}`)}</span>}</th>
                </tr>
                {rows.map((process) => <tr key={process.pid} className="border-t border-line/70">
                  <td className="px-2.5 py-1.5 text-fg-3">{label}</td>
                  {showPlugins && <td className="max-w-[150px] px-2.5 py-1.5 text-fg-2">
                    {process.plugin
                      ? <span className="block truncate" title={process.plugin}>{process.plugin}</span>
                      : '—'}
                  </td>}
                  <td className="px-2.5 py-1.5 text-fg-2">{process.pid}</td>
                  <td className="max-w-[280px] px-2.5 py-1.5">
                    <span className="block truncate text-fg" title={process.cmdline || process.name}>{process.name || t("未知进程")}</span>
                    {process.cmdline && <span className="block truncate text-[10px] text-fg-3" title={process.cmdline}>{process.cmdline}</span>}
                  </td>
                  <td className="px-2.5 py-1.5 text-right text-fg-2">{formatCpu(process.cpu_percent)}</td>
                  <td className="px-2.5 py-1.5 text-right text-fg-2">{megabytesOf(process.memory_rss)?.toFixed(1) ?? t("未知")}</td>
                </tr>)}
              </Fragment>;
            })}
          </tbody>
        </table>
      </div> : <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t(`当前没有可枚举的进程。`)}</p>}

      {plugins.length > 0 && <section aria-label={t("MCP 插件")} className="rounded-xl border border-line p-2.5">
        <h4 className="m-0 text-[11.5px] font-medium text-fg-2">{t("MCP 插件")}</h4>
        <ul className="m-0 mt-1 grid list-none gap-1 p-0">
          {plugins.map((plugin) => <li key={plugin.name} className="flex flex-wrap items-baseline gap-x-2 text-[11.5px] tabular-nums text-fg-2">
            <span className="max-w-[220px] truncate text-fg" title={plugin.name}>{plugin.name}</span>
            <span className="text-fg-3">{t(`${plugin.count} 个进程`)}</span>
            <span className="text-fg-3">CPU {formatCpu(plugin.cpu_percent)}</span>
            <span className="text-fg-3">{t(`内存 ${formatMegabytes(plugin.memory_rss)}`)}</span>
          </li>)}
        </ul>
      </section>}

      {display.generated_at && <p className="m-0 text-[10.5px] tabular-nums text-fg-3">{t(`
 更新于 ${new Date(display.generated_at).toLocaleTimeString()} · 仅采样本机进程树，远程进程不会出现在这里。
 `)}</p>}
    </>}
  </section>;
}