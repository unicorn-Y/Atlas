import { localizeTable, t } from '../../services/i18n';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  Activity, Cpu, FolderOpen, HardDrive, ListTree, Network, RefreshCw, Server, Trash2,
} from 'lucide-react';
import { api } from '../../services/api';
import { usePanelAlive } from './panelLifecycle';
import type { ElectronAppMetric } from '../../../shared/ipc';
import { networkProcessRows, networkRoleRows, requestRows, sortProcessRows, storageCategoryRows, type ProcessSort, type RequestRow } from './resourceManager';
import {
  createResourceFanOut, sampleFailureMessage, singleHostValue,
} from './resourceRuntime';
import {
  RESOURCE_HISTORY_LIMIT, appendResourceHistory, seriesExtent, sparklinePoints,
  type NetworkHistorySample, type ResourceHistorySample,
} from './resourceHistory';

/** Auto-refresh cadence while the panel is visible (ZCode parity: 1 s). */
export const RESOURCE_POLL_MS = 1000;

type ResourceTab = 'processes' | 'requests' | 'storage' | 'network';

/** Sampling deadlines: fast JSON views get ZCode's 900 ms; walks get longer. */
const SNAPSHOT_TIMEOUT_MS = 900;
const REQUESTS_TIMEOUT_MS = 900;
const NETWORK_TIMEOUT_MS = 3_000;
const STORAGE_TIMEOUT_MS = 12_000;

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
  /** Declared MCP server name matched from the command line; null when unknown. */
  mcp_server?: string | null;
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
  /** `whole_machine` when process CPU is normalized to the 0–100 system scale. */
  cpu_scale?: 'whole_machine';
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
  /** Per-server rollup including the owning plugin and member pids. */
  mcp_servers?: Array<{
    server: string;
    plugin: string | null;
    count: number;
    pids: number[];
    cpu_percent: number;
    memory_rss: number;
  }> | null;
};

/** One DATA_ROOT category from `GET /api/resources/storage`. */
export type StorageCategory = {
  id: string;
  bytes: number;
  file_count: number;
  truncated: boolean;
};

export type StorageSnapshot = {
  schema_version?: number;
  generated_at?: string;
  categories: StorageCategory[];
  total: { bytes: number; file_count: number; truncated: boolean };
  disk: {
    total_bytes: number;
    free_bytes: number;
    used_bytes: number;
    free_percent?: number | null;
    used_percent?: number | null;
  } | null;
  /** Category id -> absolute root, used only for the desktop "reveal" action. */
  locations?: Record<string, string>;
  /** Categories the maintenance endpoint allows clearing (currently `cache`). */
  clearable?: string[];
  limits?: { max_files?: number; max_depth?: number; deadline_seconds?: number };
};

/** One HTTP or WebSocket entry from `GET /api/resources/requests`. */
export type RequestEntry = {
  id: string;
  ws?: boolean;
  method: string;
  path: string;
  query?: string;
  status?: number | null;
  duration_ms?: number | null;
  elapsed_ms?: number | null;
  started_at?: string;
  completed_at?: string;
  outcome?: string;
};

export type RequestSnapshot = {
  generated_at?: string;
  in_flight: RequestEntry[];
  recent: RequestEntry[];
  counts?: {
    in_flight?: number;
    recent?: number;
    total_seen?: number;
    dropped_in_flight?: number;
  };
  limits?: { max_in_flight?: number; max_recent?: number; limit?: number };
};

export type NetworkCounters = {
  bytes_sent: number;
  bytes_recv: number;
  packets_sent?: number;
  packets_recv?: number;
  send_bytes_per_sec: number | null;
  recv_bytes_per_sec: number | null;
};

export type NetworkInterface = NetworkCounters & { name: string };

export type NetworkProcess = {
  pid: number;
  name: string;
  role: string;
  connections: number;
  established?: number;
  listen?: number;
};

export type NetworkSnapshot = {
  schema_version?: number;
  generated_at?: string;
  sample_seconds?: number;
  io: {
    available: boolean;
    total: NetworkCounters | null;
    interfaces: NetworkInterface[];
  };
  connections: {
    available: boolean;
    total: number;
    unattributed: number;
    statuses: Array<{ status: string; count: number }>;
    processes: NetworkProcess[];
    by_role: Array<{ role: string; count: number }>;
  };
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

/** Backend storage ids are stable; the catalog owns the user-facing name. */
const STORAGE_CATEGORY_LABELS: Record<string, string> = localizeTable({
  engine: '引擎数据',
  data: '会话与配置',
  logs: '日志',
  cache: '缓存',
  artifacts: '任务产物',
  backups: '备份',
  browser: '浏览器配置',
  office: 'Office 文档',
  upstream: '上游源码镜像',
  sqlite: 'SQLite 临时文件',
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

const BYTE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'] as const;

/** Human-readable size with binary units; the panel never shows raw bytes alone. */
function formatBytes(bytes: number | null | undefined): string {
  if (!isNumber(bytes) || bytes < 0) return t('未知');
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit === 0 ? Math.round(value) : value.toFixed(1)} ${BYTE_UNITS[unit]}`;
}

function formatRate(bytesPerSecond: number | null | undefined): string {
  return isNumber(bytesPerSecond) ? `${formatBytes(bytesPerSecond)}/s` : '—';
}

function formatRequestDuration(entry: RequestRow): string {
  const value = entry.live ? entry.elapsed_ms : entry.duration_ms;
  return isNumber(value) ? `${value.toFixed(1)} ms` : '—';
}

function memorySharePercent(used: number | null | undefined, total: number | null | undefined): number | null {
  if (!isNumber(used) || !isNumber(total) || total <= 0) return null;
  return Math.min(100, Math.max(0, (used / total) * 100));
}

/** Compact time-series line for a bound sample buffer; no chart library. */
function Sparkline({ label, values, format, tone = 'brand' }: {
  label: string;
  values: readonly (number | null)[];
  format: (value: number) => string;
  tone?: 'brand' | 'ok';
}) {
  const points = sparklinePoints(values);
  const extent = seriesExtent(values);
  return <div data-resource-history={label} data-history-samples={values.length} className="mt-1.5">
    {points ? <svg viewBox="0 0 100 28" preserveAspectRatio="none" role="img"
      aria-label={t(`${label}：最近 ${values.length} 次采样`)} className="block h-7 w-full">
      <polyline points={points} fill="none" strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round"
        vectorEffect="non-scaling-stroke" style={{ stroke: tone === 'ok' ? 'var(--ok)' : 'var(--brand)' }} />
    </svg> : <p className="m-0 text-[10.5px] text-fg-3">{t("采样中…")}</p>}
    {extent && <p className="m-0 text-[10.5px] tabular-nums text-fg-3">
      {t(`最近 ${values.length} 次 · 当前 ${format(extent.latest)} · 最高 ${format(extent.max)}`)}
    </p>}
  </div>;
}

function MetricCard({ label, icon, children }: { label: string; icon: ReactNode; children: ReactNode }) {
  return <article aria-label={label} className="grid min-w-0 content-start gap-0.5 rounded-xl bg-sunken p-3">
    <div className="flex items-center gap-1.5 text-[11.5px] text-fg-3">{icon}{label}</div>
    {children}
  </article>;
}

export default function ResourceManagerPanel({ apiBaseUrl, pollIntervalMs = RESOURCE_POLL_MS }: { apiBaseUrl: string; pollIntervalMs?: number }) {
  const alive = usePanelAlive();
  const [tab, setTab] = useState<ResourceTab>('processes');
  const [processSort, setProcessSort] = useState<ProcessSort>('cpu');
  const [snapshot, setSnapshot] = useState<ResourceSnapshot | null>(null);
  const [appMetrics, setAppMetrics] = useState<ElectronAppMetric[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  // Storage and network are separate read-only snapshots, fetched only when
  // their tab is open (and on explicit refresh) so process polling stays cheap.
  const [storage, setStorage] = useState<StorageSnapshot | null>(null);
  const [storageLoading, setStorageLoading] = useState(false);
  const [storageError, setStorageError] = useState('');
  // Two-step clear: the first click only arms the confirmation.
  const [cleanCategory, setCleanCategory] = useState('');
  const [cleaning, setCleaning] = useState(false);
  const [network, setNetwork] = useState<NetworkSnapshot | null>(null);
  const [networkLoading, setNetworkLoading] = useState(false);
  const [networkError, setNetworkError] = useState('');
  const [requests, setRequests] = useState<RequestSnapshot | null>(null);
  const [requestsLoading, setRequestsLoading] = useState(false);
  const [requestsError, setRequestsError] = useState('');
  // One sampler per mounted panel: cancelling it on unmount rejects late results.
  const runtime = useMemo(() => createResourceFanOut(), []);
  // Per-path request sequence: a slow older poll must not overwrite a newer one.
  const sampleSeq = useRef(new Map<string, number>());
  // Bounded, in-memory history for the metric cards. Process samples are kept
  // across tab switches; network rates only advance while the network tab is
  // open (the backend endpoint is fetched on demand).
  const [history, setHistory] = useState<ResourceHistorySample[]>([]);
  const [networkHistory, setNetworkHistory] = useState<NetworkHistorySample[]>([]);
  // Rendering in a non-DOM context (SSR markdown tests) still mounts the
  // component; there is no visibility signal there, so treat it as visible.
  const [visible, setVisible] = useState(() => (
    typeof document === 'undefined' || document.visibilityState !== 'hidden'
  ));

  /** One local-host sample through the fan-out runtime; `null` means cancelled. */
  const sampleLocal = useCallback(async <T,>(path: string, timeoutMs: number): Promise<T | null> => {
    const seq = (sampleSeq.current.get(path) ?? 0) + 1;
    sampleSeq.current.set(path, seq);
    const sample = await runtime.sample<T>([{ id: 'local', apiBaseUrl }], path, { timeoutMs });
    // Superseded by a newer request for the same path, or cancelled.
    if (seq !== sampleSeq.current.get(path)) return null;
    if (sample.results[0]?.status === 'stale' || sample.results[0]?.status === 'cancelled') return null;
    const value = singleHostValue(sample);
    if (value === null && sample.results[0]?.status !== 'ok') {
      throw new Error(sampleFailureMessage(sample));
    }
    return value;
  }, [apiBaseUrl, runtime]);

  const refresh = useCallback(async () => {
    // Both samples belong to the same poll: the backend psutil tree plus the
    // desktop bridge's Chromium metrics when Electron is present.
    const metricsRequest = readElectronMetrics();
    try {
      const next = await sampleLocal<ResourceSnapshot>('/api/resources/snapshot', SNAPSHOT_TIMEOUT_MS);
      if (next === null) return; // cancelled/stale: a newer poll owns the UI
      const metrics = await metricsRequest;
      if (!alive.current) return;
      setSnapshot(next);
      setAppMetrics(metrics);
      // Record the same merged value the cards render, including Electron's
      // Chromium rows when the desktop bridge is present.
      const merged = mergeElectronMetrics(next, metrics);
      setHistory((current) => appendResourceHistory(current, {
        at: Date.now(),
        systemCpu: merged.system.cpu_percent,
        atlasCpu: merged.atlas.cpu_percent,
        memoryShare: memorySharePercent(merged.system.memory_used, merged.system.memory_total),
        processCount: merged.totals.count,
      }));
      setError('');
    } catch (cause) {
      if (alive.current) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setLoading(false);
    }
  }, [alive, sampleLocal]);

  const refreshStorage = useCallback(async () => {
    setStorageLoading(true);
    try {
      const next = await sampleLocal<StorageSnapshot>('/api/resources/storage', STORAGE_TIMEOUT_MS);
      if (next === null) return;
      if (!alive.current) return;
      setStorage(next);
      setStorageError('');
    } catch (cause) {
      if (alive.current) setStorageError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setStorageLoading(false);
    }
  }, [alive, sampleLocal]);

  const refreshNetwork = useCallback(async () => {
    setNetworkLoading(true);
    try {
      const next = await sampleLocal<NetworkSnapshot>('/api/resources/network', NETWORK_TIMEOUT_MS);
      if (next === null) return;
      if (!alive.current) return;
      setNetwork(next);
      setNetworkHistory((current) => appendResourceHistory(current, {
        at: Date.now(),
        recvBytesPerSec: next.io.total?.recv_bytes_per_sec ?? null,
        sendBytesPerSec: next.io.total?.send_bytes_per_sec ?? null,
      }));
      setNetworkError('');
    } catch (cause) {
      if (alive.current) setNetworkError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setNetworkLoading(false);
    }
  }, [alive, sampleLocal]);

  const refreshRequests = useCallback(async () => {
    setRequestsLoading(true);
    try {
      const next = await sampleLocal<RequestSnapshot>('/api/resources/requests', REQUESTS_TIMEOUT_MS);
      if (next === null) return;
      if (!alive.current) return;
      setRequests(next);
      setRequestsError('');
    } catch (cause) {
      if (alive.current) setRequestsError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setRequestsLoading(false);
    }
  }, [alive, sampleLocal]);

  // Opening a tab requests its snapshot; the process tab keeps the interval.
  useEffect(() => {
    if (tab === 'storage') void refreshStorage();
    else if (tab === 'network') void refreshNetwork();
    else if (tab === 'requests') void refreshRequests();
  }, [refreshNetwork, refreshRequests, refreshStorage, tab]);

  // The requests tab is a live view: while it is open and the page is visible
  // it polls at the same 1 s cadence as the process tab.
  useEffect(() => {
    if (tab !== 'requests' || !visible || typeof window === 'undefined') return;
    const timer = window.setInterval(() => {
      if (alive.current) void refreshRequests();
    }, pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [alive, pollIntervalMs, refreshRequests, tab, visible]);

  // Cancel in-flight samples on unmount/hide; results arriving afterwards are
  // marked stale by the runtime and never reach panel state.
  useEffect(() => {
    if (!visible) runtime.cancelAll();
  }, [runtime, visible]);
  useEffect(() => () => { runtime.cancelAll(); }, [runtime]);

  const manualRefresh = useCallback(async () => {
    if (refreshing) return;
    setRefreshing(true);
    const active = tab === 'storage' ? refreshStorage()
      : tab === 'network' ? refreshNetwork()
        : tab === 'requests' ? refreshRequests()
          : Promise.resolve();
    await Promise.all([refresh(), active]);
    if (alive.current) setRefreshing(false);
  }, [alive, refresh, refreshing, refreshNetwork, refreshRequests, refreshStorage, tab]);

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
      rows: sortProcessRows(display.processes.filter((process) => process.role === role), processSort),
    })).filter((entry) => entry.rows.length > 0);
  }, [display, processSort]);

  // Older backends send no plugin data at all; then the table keeps its
  // original five columns and the plugin summary is not rendered.
  const plugins = useMemo(
    () => (display ? summarizePlugins(display.processes, display.plugins) : []),
    [display],
  );
  const showPlugins = plugins.length > 0
    || (display?.processes.some((process) => Boolean(process.plugin?.trim())) ?? false);
  const showMcpServerColumn = Boolean(display?.processes.some((process) => process.mcp_server));
  const columnCount = 5 + (showPlugins ? 1 : 0) + (showMcpServerColumn ? 1 : 0);

  const share = display
    ? memorySharePercent(display.system.memory_used, display.system.memory_total)
    : null;

  const tabs: Array<{ id: ResourceTab; label: string; icon: ReactNode }> = [
    { id: 'processes', label: t('进程'), icon: <Cpu size={13} aria-hidden /> },
    { id: 'requests', label: t('请求'), icon: <Activity size={13} aria-hidden /> },
    { id: 'storage', label: t('存储'), icon: <HardDrive size={13} aria-hidden /> },
    { id: 'network', label: t('网络'), icon: <Network size={13} aria-hidden /> },
  ];

  const cleanStorage = async (category: string) => {
    if (cleanCategory !== category) {
      setCleanCategory(category);
      return;
    }
    setCleaning(true);
    setStorageError('');
    try {
      // Reuses the existing maintenance clear endpoint; only the regenerable
      // cache category is offered, never sessions/artifacts/logs.
      await api(apiBaseUrl, '/api/maintenance/storage/clear', {
        method: 'POST', json: { category, confirm: true },
      });
      setCleanCategory('');
      await refreshStorage();
    } catch (cause) {
      if (alive.current) setStorageError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (alive.current) setCleaning(false);
    }
  };

  const storageDisk = storage?.disk ?? null;
  const storageFreePercent = storageDisk
    ? (isNumber(storageDisk.free_percent)
      ? storageDisk.free_percent
      : (storageDisk.total_bytes > 0 ? (storageDisk.free_bytes / storageDisk.total_bytes) * 100 : null))
    : null;
  const storageRows = storage ? storageCategoryRows(storage.categories) : [];
  const storageLocations = storage?.locations ?? {};
  const clearableCategories = new Set(storage?.clearable ?? []);
  const canReveal = typeof window !== 'undefined' && typeof window.atlasDesktop?.openPath === 'function';
  const networkTotal = network?.io.total ?? null;
  const connectionStatuses = network?.connections.statuses ?? [];
  const networkRows = network ? networkProcessRows(network.connections.processes) : [];
  const networkRoles = network ? networkRoleRows(network.connections.by_role) : [];
  const requestList = requestRows(requests);
  const liveRequestCount = requests?.counts?.in_flight ?? requests?.in_flight.length ?? 0;
  const establishedConnections = connectionStatuses.find((row) => row.status === 'ESTABLISHED')?.count ?? 0;
  const listeningConnections = connectionStatuses.find((row) => row.status === 'LISTEN')?.count ?? 0;
  const systemCpuHistory = history.map((sample) => sample.systemCpu);
  const atlasCpuHistory = history.map((sample) => sample.atlasCpu);
  const memoryShareHistory = history.map((sample) => sample.memoryShare);
  const processCountHistory = history.map((sample) => sample.processCount);
  const recvRateHistory = networkHistory.map((sample) => sample.recvBytesPerSec);
  const sendRateHistory = networkHistory.map((sample) => sample.sendBytesPerSec);

  return <section aria-label={t("资源管理器")} data-setting-search-item="resources.manager" className="grid gap-3 rounded-2xl bg-surface p-4 shadow-[inset_0_0_0_1px_var(--line)]">
    <header className="flex flex-wrap items-center gap-2">
      <div className="min-w-0 flex-1">
        <h3 className="m-0 text-[15px] font-semibold text-heading">{t(`资源管理器`)}</h3>
        <p className="m-0 mt-0.5 text-[11.5px] text-fg-3">
          {visible ? t(`本机进程树 · 每 ${RESOURCE_POLL_MS / 1000} 秒自动刷新`) : t("本机进程树 · 页面隐藏，自动刷新已暂停")}
          {t(` · 历史保留最近 ${RESOURCE_HISTORY_LIMIT} 次采样`)}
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

    <div role="tablist" aria-label={t("资源视图")}
      className="flex w-fit flex-wrap gap-0.5 rounded-lg bg-sunken p-[3px] shadow-[inset_0_0_0_1px_var(--line)]">
      {tabs.map(({ id, label, icon }) => <button key={id} type="button" role="tab" aria-selected={tab === id}
        onClick={() => setTab(id)}
        className={`pressable inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-[12.5px] ${tab === id ? 'bg-raised text-fg shadow-sm' : 'text-fg-2 hover:text-fg'}`}>
        {icon}{label}
      </button>)}
    </div>

    {tab === 'processes' && <>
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
            <Sparkline label="整机 CPU 历史" values={systemCpuHistory} format={(value) => formatCpu(value)} />
            <Sparkline label="内存占用历史" values={memoryShareHistory}
              format={(value) => `${value.toFixed(0)}%`} tone="ok" />
          </MetricCard>
          <MetricCard label={t("Atlas 自身资源")} icon={<Server size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatCpu(display.atlas.cpu_percent)}</p>
            <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`内存 ${formatMegabytes(display.atlas.memory_rss)}`)}</p>
            <p className="m-0 text-[11px] tabular-nums text-fg-3">PID {display.atlas.pid}</p>
            <Sparkline label="Atlas CPU 历史" values={atlasCpuHistory} format={(value) => formatCpu(value)} />
            {electronSummary && <p className="m-0 text-[11px] tabular-nums text-fg-3">
              {t(`Electron ${electronSummary.count} 个进程 · CPU ${formatCpu(electronSummary.cpu_percent)} · 内存 ${formatMegabytes(electronSummary.memory_rss)}`)}
            </p>}
          </MetricCard>
          <MetricCard label={t("进程总数")} icon={<ListTree size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{display.totals.count}</p>
            <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`CPU 合计 ${formatCpu(display.totals.cpu_percent)}`)}</p>
            <p className="m-0 text-[11px] tabular-nums text-fg-3">{t(`内存合计 ${formatMegabytes(display.totals.memory_rss)}`)}</p>
            <Sparkline label="进程数历史" values={processCountHistory}
              format={(value) => t(`${Math.round(value)} 个进程`)} tone="ok" />
          </MetricCard>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px] text-fg-3">
          <span>{t(`按角色分组 · 组内按${processSort === 'cpu' ? 'CPU' : processSort === 'memory' ? '内存' : processSort === 'pid' ? 'PID' : '名称'}排序`)}</span>
          <label className="flex items-center gap-1.5">{t("排序")}
            <select aria-label={t("进程排序")} value={processSort} onChange={(event) => setProcessSort(event.target.value as ProcessSort)}
              className="h-7 rounded-md border border-line bg-sunken px-1.5 text-[11.5px] text-fg">
              <option value="cpu">CPU</option>
              <option value="memory">{t("内存")}</option>
              <option value="name">{t("名称")}</option>
              <option value="pid">PID</option>
            </select>
          </label>
        </div>
        {display.processes.length ? <div className="overflow-auto rounded-xl border border-line" aria-label={t("进程列表")}>
          <table className={`w-full ${showMcpServerColumn ? 'min-w-[760px]' : showPlugins ? 'min-w-[640px]' : 'min-w-[560px]'} border-collapse text-left text-[11.5px] tabular-nums`}>
            <thead>
              <tr className="bg-sunken text-fg-3">
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`角色`)}</th>
                {showPlugins && <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`插件`)}</th>}
                {showMcpServerColumn && <th scope="col" className="px-2.5 py-1.5 font-medium">{t(`MCP 服务`)}</th>}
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
                    {showMcpServerColumn && <td className="max-w-[150px] px-2.5 py-1.5 text-fg-2">
                      {process.mcp_server
                        ? <span className="block truncate" title={process.mcp_server}>{process.mcp_server}</span>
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
    </>}

    {tab === 'requests' && <div role="tabpanel" aria-label={t("请求")} className="grid gap-3">
      {requestsError && <p role="alert" className="m-0 text-[11.5px] text-danger [overflow-wrap:anywhere]">{t(`读取请求列表失败：${requestsError}`)}</p>}
      {requestsLoading && !requests && <p role="status" className="m-0 text-[12px] text-fg-3">{t("正在读取请求列表…")}</p>}
      {!requestsLoading && !requests && <button type="button" onClick={() => void refreshRequests()}
        className="justify-self-start rounded-lg border border-line px-2.5 py-1 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">{t("重新读取请求")}</button>}

      {requests && <>
        <div aria-label={t("请求指标")} className="grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(170px,1fr))]">
          <MetricCard label={t("进行中的请求")} icon={<Activity size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{liveRequestCount}</p>
            <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`最近完成 ${requests.counts?.recent ?? requests.recent.length} 个`)}</p>
            <p className="m-0 text-[10.5px] tabular-nums text-fg-3">{t(`累计记录 ${requests.counts?.total_seen ?? 0} 个请求`)}</p>
          </MetricCard>
          <MetricCard label={t("请求记录上限")} icon={<ListTree size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{requests.limits?.max_recent ?? 200}</p>
            <p className="m-0 text-[11.5px] text-fg-2">{t("仅保留最近完成请求，内存有界")}</p>
            {(requests.counts?.dropped_in_flight ?? 0) > 0 && <p className="m-0 text-[10.5px] text-fg-3">{t(`有 ${requests.counts?.dropped_in_flight} 个并发请求未逐条记录`)}</p>}
          </MetricCard>
        </div>

        {requestList.length > 0 ? <div className="overflow-auto rounded-xl border border-line" aria-label={t("请求列表")}>
          <table className="w-full min-w-[720px] border-collapse text-left text-[11.5px] tabular-nums">
            <thead>
              <tr className="bg-sunken text-fg-3">
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("时间")}</th>
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("方法")}</th>
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("路径")}</th>
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("状态")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("耗时")}</th>
              </tr>
            </thead>
            <tbody>
              {requestList.map((entry) => <tr key={entry.id} data-request-id={entry.id} data-request-live={entry.live ? 'true' : undefined}
                className={`border-t border-line/70 ${entry.live ? 'bg-brand-soft/30' : ''}`}>
                <td className="whitespace-nowrap px-2.5 py-1.5 text-fg-3">{entry.started_at ? new Date(entry.started_at).toLocaleTimeString() : '—'}</td>
                <td className="px-2.5 py-1.5">
                  <span className={`rounded px-1.5 py-0.5 text-[10.5px] font-medium ${entry.ws ? 'bg-brand-soft text-brand' : 'bg-sunken text-fg-2'}`}>
                    {entry.ws ? 'WS' : entry.method}
                  </span>
                </td>
                <td className="max-w-[420px] px-2.5 py-1.5">
                  <span className="block truncate text-fg" title={`${entry.path}${entry.query ? `?${entry.query}` : ''}`}>{entry.path}{entry.query ? `?${entry.query}` : ''}</span>
                </td>
                <td className="px-2.5 py-1.5 text-fg-2">{entry.live ? t("进行中") : entry.status ?? entry.outcome ?? '—'}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatRequestDuration(entry)}</td>
              </tr>)}
            </tbody>
          </table>
        </div> : <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t("还没有记录到请求。")}</p>}

        <p className="m-0 text-[10.5px] text-fg-3">{t("查询参数已脱敏，仅记录来源类型与 User-Agent 摘要；不保存 Cookie 或授权头。")}</p>
      </>}
    </div>}

    {tab === 'storage' && <div role="tabpanel" aria-label={t("存储")} className="grid gap-3">
      {storageError && <p role="alert" className="m-0 text-[11.5px] text-danger [overflow-wrap:anywhere]">{t(`读取存储占用失败：${storageError}`)}</p>}
      {storageLoading && !storage && <p role="status" className="m-0 text-[12px] text-fg-3">{t("正在读取存储占用…")}</p>}
      {!storageLoading && !storage && <button type="button" onClick={() => void refreshStorage()}
        className="justify-self-start rounded-lg border border-line px-2.5 py-1 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">{t("重新读取存储")}</button>}

      {storage && <>
        <div aria-label={t("存储指标")} className="grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(170px,1fr))]">
          <MetricCard label={t("Atlas 存储占用")} icon={<HardDrive size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatBytes(storage.total.bytes)}</p>
            <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`${storage.total.file_count} 个文件`)}</p>
            {storage.total.truncated && <p className="m-0 text-[11px] text-fg-3">{t("部分结果")}</p>}
            <p className="m-0 text-[10.5px] text-fg-3">{t("全部类别合计")}</p>
          </MetricCard>
          <MetricCard label={t("磁盘空间")} icon={<HardDrive size={13} />}>
            {storageDisk ? <>
              <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatBytes(storageDisk.free_bytes)}</p>
              <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t(`可用 ${formatBytes(storageDisk.free_bytes)} / ${formatBytes(storageDisk.total_bytes)}`)}</p>
              <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-line" role="img"
                aria-label={storageFreePercent === null ? t("磁盘可用空间未知") : t(`磁盘可用空间 ${storageFreePercent.toFixed(0)}%`)}>
                <div className="h-full rounded-full bg-brand" style={{ width: `${storageFreePercent ?? 0}%` }} />
              </div>
              <p className="m-0 text-[10.5px] text-fg-3">{t("可用比例")}</p>
            </> : <p className="m-0 text-[11.5px] text-fg-3">{t("磁盘空间未知")}</p>}
          </MetricCard>
        </div>

        {storageRows.length ? <div className="overflow-auto rounded-xl border border-line" aria-label={t("存储类别")}>
          <table className="w-full min-w-[620px] border-collapse text-left text-[11.5px] tabular-nums">
            <thead>
              <tr className="bg-sunken text-fg-3">
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("类别")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("大小")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("文件数")}</th>
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("占比")}</th>
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("操作")}</th>
              </tr>
            </thead>
            <tbody>
              {storageRows.map((category) => <tr key={category.id} data-storage-category={category.id} className="border-t border-line/70">
                <td className="px-2.5 py-1.5 text-fg">{STORAGE_CATEGORY_LABELS[category.id] ?? category.id}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatBytes(category.bytes)}
                  {category.truncated && <span className="ml-1 text-[10px] text-fg-3">{t("部分结果")}</span>}
                </td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{category.file_count}</td>
                <td className="px-2.5 py-1.5">
                  <span className="flex items-center gap-2">
                    <span className="h-1.5 min-w-16 flex-1 overflow-hidden rounded-full bg-line">
                      <span className="block h-full rounded-full bg-brand" style={{ width: `${Math.round(category.share * 100)}%` }} />
                    </span>
                    <span className="w-9 shrink-0 text-right text-[10.5px] text-fg-3">{Math.round(category.share * 100)}%</span>
                  </span>
                </td>
                <td className="px-2.5 py-1.5">
                  <span className="flex flex-wrap items-center gap-1.5">
                    {canReveal && storageLocations[category.id] && <button type="button"
                      data-reveal-category={category.id}
                      onClick={() => { void window.atlasDesktop?.openPath?.(storageLocations[category.id]); }}
                      className="inline-flex items-center gap-1 rounded-md border border-line px-1.5 py-0.5 text-[10.5px] text-fg-2 hover:bg-hover hover:text-fg">
                      <FolderOpen size={10} />{t("打开位置")}
                    </button>}
                    {clearableCategories.has(category.id) && <button type="button"
                      data-clean-category={category.id}
                      disabled={cleaning}
                      onClick={() => void cleanStorage(category.id)}
                      className={`inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10.5px] disabled:opacity-40 ${cleanCategory === category.id ? 'border-danger/40 bg-danger-soft text-danger' : 'border-line text-fg-2 hover:bg-hover hover:text-danger'}`}>
                      <Trash2 size={10} />{cleaning && cleanCategory === category.id ? t("清理中…") : cleanCategory === category.id ? t("确认清理") : t("清理")}
                    </button>}
                    {!canReveal && !clearableCategories.has(category.id) && <span className="text-[10.5px] text-fg-3">—</span>}
                  </span>
                </td>
              </tr>)}
            </tbody>
          </table>
        </div> : <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t("没有可统计的数据目录。")}</p>}

        {storage.total.truncated && <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[11.5px] text-fg-2">{t("统计达到文件数或时间上限，数值为部分结果。")}</p>}
        <p className="m-0 text-[10.5px] text-fg-3">{t("仅统计本机数据目录，不读取文件内容。")}</p>
      </>}
    </div>}

    {tab === 'network' && <div role="tabpanel" aria-label={t("网络")} className="grid gap-3">
      {networkError && <p role="alert" className="m-0 text-[11.5px] text-danger [overflow-wrap:anywhere]">{t(`读取网络状态失败：${networkError}`)}</p>}
      {networkLoading && !network && <p role="status" className="m-0 text-[12px] text-fg-3">{t("正在读取网络状态…")}</p>}
      {!networkLoading && !network && <button type="button" onClick={() => void refreshNetwork()}
        className="justify-self-start rounded-lg border border-line px-2.5 py-1 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg">{t("重新读取网络")}</button>}

      {network && <>
        <div aria-label={t("网络指标")} className="grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(170px,1fr))]">
          <MetricCard label={t("网络流量")} icon={<Network size={13} />}>
            {network.io.available && networkTotal ? <>
              <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{formatBytes(networkTotal.bytes_recv)}</p>
              <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t("接收")} {formatBytes(networkTotal.bytes_recv)} · {t("发送")} {formatBytes(networkTotal.bytes_sent)}</p>
              <p className="m-0 text-[11px] tabular-nums text-fg-3">{t("接收速率")} {formatRate(networkTotal.recv_bytes_per_sec)} · {t("发送速率")} {formatRate(networkTotal.send_bytes_per_sec)}</p>
              <Sparkline label="接收速率历史" values={recvRateHistory} format={(value) => formatRate(value)} />
              <Sparkline label="发送速率历史" values={sendRateHistory} format={(value) => formatRate(value)} tone="ok" />
            </> : <p className="m-0 text-[11.5px] text-fg-3">{t("网络流量不可用。")}</p>}
          </MetricCard>
          <MetricCard label={t("网络连接")} icon={<ListTree size={13} />}>
            <p className="m-0 mt-0.5 text-[22px] font-semibold leading-tight tabular-nums text-heading">{network.connections.total}</p>
            {network.connections.available
              ? <p className="m-0 text-[11.5px] tabular-nums text-fg-2">{t("已建立")} {establishedConnections} · {t("监听")} {listeningConnections}</p>
              : <p className="m-0 text-[11px] text-fg-3">{t("连接信息不可用（可能缺少权限）。")}</p>}
          </MetricCard>
        </div>

        {network.io.interfaces.length > 0 && <div className="overflow-auto rounded-xl border border-line" aria-label={t("网络接口")}>
          <table className="w-full min-w-[520px] border-collapse text-left text-[11.5px] tabular-nums">
            <thead>
              <tr className="bg-sunken text-fg-3">
                <th scope="col" className="px-2.5 py-1.5 font-medium">{t("接口")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("接收")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("发送")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("接收速率")}</th>
                <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("发送速率")}</th>
              </tr>
            </thead>
            <tbody>
              {network.io.interfaces.map((item) => <tr key={item.name} className="border-t border-line/70">
                <td className="max-w-[220px] truncate px-2.5 py-1.5 text-fg" title={item.name}>{item.name}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatBytes(item.bytes_recv)}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatBytes(item.bytes_sent)}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatRate(item.recv_bytes_per_sec)}</td>
                <td className="px-2.5 py-1.5 text-right text-fg-2">{formatRate(item.send_bytes_per_sec)}</td>
              </tr>)}
            </tbody>
          </table>
        </div>}

        {network.connections.available ? <>
          {connectionStatuses.length > 0 && <section aria-label={t("连接状态")} className="rounded-xl border border-line p-2.5">
            <h4 className="m-0 text-[11.5px] font-medium text-fg-2">{t("连接状态")}</h4>
            <ul className="m-0 mt-1 flex list-none flex-wrap gap-1.5 p-0 text-[11.5px] tabular-nums text-fg-2">
              {connectionStatuses.map((row) => <li key={row.status} className="rounded-md bg-sunken px-1.5 py-0.5">
                {row.status} <span className="text-fg-3">{row.count}</span>
              </li>)}
            </ul>
          </section>}

          {networkRoles.length > 0 && <section aria-label={t("按角色连接数")} className="rounded-xl border border-line p-2.5">
            <h4 className="m-0 text-[11.5px] font-medium text-fg-2">{t("按角色连接数")}</h4>
            <ul className="m-0 mt-1 flex list-none flex-wrap gap-1.5 p-0 text-[11.5px] tabular-nums text-fg-2">
              {networkRoles.map((row) => <li key={row.role} className="rounded-md bg-sunken px-1.5 py-0.5">
                {ROLE_LABELS[row.role] ?? row.role} <span className="text-fg-3">{row.count} · {Math.round(row.share * 100)}%</span>
              </li>)}
            </ul>
          </section>}

          {networkRows.length > 0 ? <div className="overflow-auto rounded-xl border border-line" aria-label={t("连接最多的进程")}>
            <table className="w-full min-w-[560px] border-collapse text-left text-[11.5px] tabular-nums">
              <thead>
                <tr className="bg-sunken text-fg-3">
                  <th scope="col" className="px-2.5 py-1.5 font-medium">PID</th>
                  <th scope="col" className="px-2.5 py-1.5 font-medium">{t("名称")}</th>
                  <th scope="col" className="px-2.5 py-1.5 font-medium">{t("角色")}</th>
                  <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("已建立")}</th>
                  <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("监听")}</th>
                  <th scope="col" className="px-2.5 py-1.5 text-right font-medium">{t("连接数")}</th>
                </tr>
              </thead>
              <tbody>
                {networkRows.map((process) => <tr key={process.pid} data-network-process={process.pid} className="border-t border-line/70">
                  <td className="px-2.5 py-1.5 text-fg-2">{process.pid}</td>
                  <td className="max-w-[260px] truncate px-2.5 py-1.5 text-fg" title={process.name || undefined}>{process.name || t("未知进程")}</td>
                  <td className="px-2.5 py-1.5 text-fg-3">{ROLE_LABELS[process.role] ?? process.role}</td>
                  <td className="px-2.5 py-1.5 text-right text-fg-2">{process.established}</td>
                  <td className="px-2.5 py-1.5 text-right text-fg-2">{process.listen}</td>
                  <td className="px-2.5 py-1.5 text-right text-fg-2">{process.connections}</td>
                </tr>)}
              </tbody>
            </table>
          </div> : <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">
            {network.connections.total > 0 ? t("没有可归属进程的连接。") : t("当前没有网络连接。")}
          </p>}
        </> : <p role="status" className="m-0 rounded-xl border border-dashed border-line p-3 text-center text-[12px] text-fg-3">{t("连接信息不可用（可能缺少权限）。")}</p>}

        <p className="m-0 text-[10.5px] text-fg-3">{t("仅统计本机网络接口和连接计数，不包含远端地址。")}</p>
      </>}
    </div>}
  </section>;
}