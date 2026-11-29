/**
 * Group consecutive tool calls into readable sections, mirroring ZCode's
 * changes / execute / explore / CUA buckets. A single step stays its own group
 * so the caller can render every group through one component.
 */

import type { Step, ToolCategory } from '../timeline';

export type ToolGroupKind = 'changes' | 'execute' | 'explore' | 'cua' | 'other';

export interface ToolGroup {
  readonly id: string;
  readonly kind: ToolGroupKind;
  readonly steps: readonly Step[];
  /** True while any member is running. */
  readonly running: boolean;
  /** Number of failed members. */
  readonly failed: number;
  /** Human summary, e.g. "修改了 3 个文件". */
  readonly label: string;
  /** Stable ids for tests and DOM anchors. */
  readonly stepIds: readonly string[];
}

const KIND_BY_CATEGORY: Record<ToolCategory, ToolGroupKind> = {
  'file-read': 'explore',
  'file-write': 'changes',
  'file-edit': 'changes',
  'file-patch': 'changes',
  shell: 'execute',
  exec: 'execute',
  process: 'execute',
  search: 'explore',
  web: 'explore',
  browser: 'explore',
  computer: 'cua',
  todo: 'other',
  plan: 'other',
  question: 'other',
  agent: 'other',
  git: 'other',
  checks: 'other',
  image: 'other',
  memory: 'other',
  other: 'other',
};

export function toolGroupKind(category: ToolCategory | string): ToolGroupKind {
  return KIND_BY_CATEGORY[category as ToolCategory] ?? 'other';
}

const KIND_LABELS: Record<ToolGroupKind, { noun: string; verb: string }> = {
  changes: { noun: '文件改动', verb: '修改了' },
  execute: { noun: '命令执行', verb: '运行了' },
  explore: { noun: '探索与搜索', verb: '查看了' },
  cua: { noun: '桌面操作', verb: '操作了' },
  other: { noun: '其他工具', verb: '使用了' },
};

function countLabel(kind: ToolGroupKind, count: number, running: boolean): string {
  const { verb } = KIND_LABELS[kind];
  switch (kind) {
    case 'changes': return `${running ? '正在修改' : verb} ${count} 个文件`;
    case 'execute': return `${running ? '正在运行' : verb} ${count} 条命令`;
    case 'explore': return `${running ? '正在查看' : verb} ${count} 项内容`;
    case 'cua': return `${running ? '正在操作' : verb} ${count} 步桌面操作`;
    default: return `${running ? '正在使用' : verb} ${count} 个工具`;
  }
}

/**
 * Split a step track into consecutive same-kind runs. The original order is
 * preserved; unrelated categories open a new group instead of being folded.
 */
export function groupToolSteps(steps: readonly Step[]): ToolGroup[] {
  const groups: ToolGroup[] = [];
  let bucket: Step[] = [];
  let bucketKind: ToolGroupKind | null = null;
  const flush = (): void => {
    if (!bucket.length || bucketKind === null) return;
    const id = `tg-${bucketKind}-${groups.length}-${bucket[0]?.id ?? 'empty'}`;
    const running = bucket.some((step) => step.state === 'running');
    const failed = bucket.filter((step) => step.state === 'failed').length;
    groups.push({
      id,
      kind: bucketKind,
      steps: [...bucket],
      running,
      failed,
      label: countLabel(bucketKind, bucket.length, running),
      stepIds: bucket.map((step) => step.id),
    });
    bucket = [];
  };
  for (const step of steps) {
    const kind = toolGroupKind(step.category);
    if (bucketKind !== kind) {
      flush();
      bucketKind = kind;
    }
    bucket.push(step);
  }
  flush();
  return groups;
}

/** Aggregate badge copy for a group summary line. */
export function toolGroupStatusLabel(group: ToolGroup): string {
  if (group.failed > 0) return `${group.failed} 个失败`;
  if (group.running) return '进行中';
  return '完成';
}

/** Number of distinct files touched by a changes group (falls back to step count). */
export function changedFileCount(group: ToolGroup): number {
  if (group.kind !== 'changes') return group.steps.length;
  const targets = new Set(group.steps.map((step) => step.target).filter((value): value is string => Boolean(value)));
  return targets.size || group.steps.length;
}
