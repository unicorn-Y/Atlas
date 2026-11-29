/** Pure row builders for the resource manager storage and network tabs. */

export interface StorageCategoryLike {
  readonly id: string;
  readonly bytes: number;
  readonly file_count: number;
  readonly truncated?: boolean;
}

export interface StorageCategoryRow extends StorageCategoryLike {
  /** Share of the total bytes, 0–1. */
  readonly share: number;
}

/** Categories biggest-first with their share of the DATA_ROOT total. */
export function storageCategoryRows(categories: readonly StorageCategoryLike[]): StorageCategoryRow[] {
  const total = categories.reduce((sum, category) => sum + Math.max(0, category.bytes), 0);
  return [...categories]
    .sort((left, right) => right.bytes - left.bytes || left.id.localeCompare(right.id))
    .map((category) => ({
      ...category,
      share: total > 0 ? Math.max(0, category.bytes) / total : 0,
    }));
}

export interface NetworkProcessLike {
  readonly pid: number;
  readonly name: string;
  readonly role: string;
  readonly connections: number;
  readonly established?: number;
  readonly listen?: number;
}

export interface NetworkProcessRow extends NetworkProcessLike {
  readonly established: number;
  readonly listen: number;
}

/** Connection-heavy processes first; ties broken by established then name. */
export function networkProcessRows(processes: readonly NetworkProcessLike[]): NetworkProcessRow[] {
  return [...processes]
    .map((process) => ({
      ...process,
      established: Number.isFinite(process.established) ? Math.max(0, Number(process.established)) : 0,
      listen: Number.isFinite(process.listen) ? Math.max(0, Number(process.listen)) : 0,
    }))
    .sort((left, right) => right.connections - left.connections
      || right.established - left.established
      || left.name.localeCompare(right.name)
      || left.pid - right.pid);
}

export interface NetworkRoleRow {
  readonly role: string;
  readonly count: number;
  readonly share: number;
}

/** Role rollup for the connection lists (already provided by the backend). */
export function networkRoleRows(byRole: readonly { role: string; count: number }[]): NetworkRoleRow[] {
  const total = byRole.reduce((sum, row) => sum + Math.max(0, row.count), 0);
  return [...byRole]
    .sort((left, right) => right.count - left.count || left.role.localeCompare(right.role))
    .map((row) => ({ role: row.role, count: Math.max(0, row.count), share: total > 0 ? Math.max(0, row.count) / total : 0 }));
}

export interface RequestEntryLike {
  readonly id: string;
  readonly ws?: boolean;
  readonly method: string;
  readonly path: string;
  readonly query?: string;
  readonly status?: number | null;
  readonly duration_ms?: number | null;
  readonly elapsed_ms?: number | null;
  readonly started_at?: string;
  readonly completed_at?: string;
  readonly outcome?: string;
}

export interface RequestRow extends RequestEntryLike {
  /** True for a request still in flight (no completed_at/status yet). */
  readonly live: boolean;
}

export interface RequestListLike {
  readonly in_flight?: readonly RequestEntryLike[];
  readonly recent?: readonly RequestEntryLike[];
}

/**
 * Merge live and recently completed requests into one newest-first timeline.
 * Live entries stay at the top (they are what "real-time" means), each marked
 * `live`. The function never mutates the snapshot.
 */
export function requestRows(snapshot: RequestListLike | null | undefined): RequestRow[] {
  if (!snapshot) return [];
  const live = (snapshot.in_flight ?? []).map((entry) => ({ ...entry, live: true }));
  const done = (snapshot.recent ?? []).map((entry) => ({ ...entry, live: false }));
  const started = (row: RequestRow): string => row.started_at ?? '';
  return [...live, ...done].sort((left, right) => {
    if (left.live !== right.live) return left.live ? -1 : 1;
    return started(right).localeCompare(started(left)) || right.id.localeCompare(left.id);
  });
}

/** Sort process rows for the process tab without mutating the snapshot. */
export type ProcessSort = 'cpu' | 'memory' | 'name' | 'pid';

export function sortProcessRows<T extends {
  readonly pid: number; readonly name: string;
  readonly cpu_percent: number | null; readonly memory_rss: number | null;
}>(rows: readonly T[], sort: ProcessSort): T[] {
  const numeric = (value: number | null | undefined): number => (typeof value === 'number' && Number.isFinite(value) ? value : -1);
  return [...rows].sort((left, right) => {
    if (sort === 'cpu') return numeric(right.cpu_percent) - numeric(left.cpu_percent);
    if (sort === 'memory') return numeric(right.memory_rss) - numeric(left.memory_rss);
    if (sort === 'pid') return left.pid - right.pid;
    return left.name.localeCompare(right.name) || left.pid - right.pid;
  });
}
