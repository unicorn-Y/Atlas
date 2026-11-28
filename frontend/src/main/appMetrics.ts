import type { ElectronAppMetric, ElectronAppMetricRole } from '../shared/ipc.js';

/**
 * Safe projection of Electron `app.getAppMetrics()` for the Resource Manager.
 *
 * Only the fields the renderer displays are copied: pid, type, a readable
 * name, CPU percent, working set and a coarse role. Command lines, executable
 * paths, tokens and sandbox/integrity details never leave the main process.
 * The input rows are structurally typed so the projection can be unit tested
 * without a live Electron process.
 */
export interface AppMetricInput {
  pid?: unknown;
  type?: unknown;
  name?: unknown;
  serviceName?: unknown;
  cpu?: { percentCPUUsage?: unknown } | null;
  memory?: { workingSetSize?: unknown } | null;
}

const MAX_PID = 0x7fffffff;
const MAX_TYPE_LENGTH = 64;
const MAX_NAME_LENGTH = 120;

/** Electron's `ProcessMetric.type` mapped to the renderer's role buckets. */
const ROLE_BY_TYPE: Readonly<Record<string, ElectronAppMetricRole>> = Object.freeze({
  browser: 'electron',
  tab: 'renderer',
  renderer: 'renderer',
  gpu: 'gpu',
  utility: 'utility',
});

/** Coarse role for a raw Electron process type (`Tab` counts as a renderer). */
export function appMetricRole(type: string): ElectronAppMetricRole {
  return ROLE_BY_TYPE[type.trim().toLowerCase()] ?? 'other';
}

/**
 * Project `app.getAppMetrics()` rows. Invalid pids (<= 0, non-integer) are
 * dropped, duplicate pids keep their first row, and missing/negative CPU or
 * memory samples become null instead of being fabricated.
 */
export function projectAppMetrics(metrics: readonly AppMetricInput[] | null | undefined): ElectronAppMetric[] {
  if (!Array.isArray(metrics)) return [];
  const projected: ElectronAppMetric[] = [];
  const seenPids = new Set<number>();
  for (const metric of metrics) {
    const pid = readPid(metric?.pid);
    if (pid === null || seenPids.has(pid)) continue;
    seenPids.add(pid);
    const type = readText(metric.type, MAX_TYPE_LENGTH) ?? 'Unknown';
    const name = readMetricName(metric);
    projected.push({
      pid,
      type,
      name,
      cpu_percent: readCpuPercent(metric.cpu?.percentCPUUsage),
      // Electron's workingSetSize is kilobytes; the shared contract is bytes.
      memory_rss: readKilobytesAsBytes(metric.memory?.workingSetSize),
      role: appMetricRole(type),
    });
  }
  return projected;
}

function readPid(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 && value <= MAX_PID ? value : null;
}

/**
 * Prefer Electron's readable name, then the non-localized service name. A value
 * that looks like a URL or filesystem path is discarded: names are meant to be
 * service labels, and paths/tokens must never cross the IPC boundary.
 */
function readMetricName(metric: AppMetricInput): string {
  for (const candidate of [metric.name, metric.serviceName]) {
    const text = readText(candidate, MAX_NAME_LENGTH);
    if (text && !looksLikePathOrUrl(text)) return text;
  }
  return '';
}

function looksLikePathOrUrl(value: string): boolean {
  return value.includes('://') || value.includes('/') || value.includes('\\');
}

/** Trim/collapse whitespace and cap the length; control characters never reach the UI. */
function readText(value: unknown, limit: number): string | null {
  if (typeof value !== 'string') return null;
  const text = value.replace(/\s+/g, ' ').trim();
  if (!text) return null;
  return text.slice(0, limit);
}

function readCpuPercent(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

function readKilobytesAsBytes(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  return Math.round(value * 1024);
}