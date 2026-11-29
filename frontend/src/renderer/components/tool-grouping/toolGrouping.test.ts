import { describe, expect, it } from 'vitest';
import type { Step, ToolCategory } from '../timeline';
import { changedFileCount, groupToolSteps, toolGroupKind, toolGroupStatusLabel } from './toolGrouping';

function step(id: string, category: ToolCategory, state: Step['state'] = 'done', target?: string): Step {
  return { id, toolName: category, category, verb: '执行', state, startedAt: '2026-11-29T10:00:00Z', ...(target ? { target } : {}), output: '' };
}

describe('tool grouping', () => {
  it('maps categories onto changes / execute / explore / CUA buckets', () => {
    expect(toolGroupKind('file-edit')).toBe('changes');
    expect(toolGroupKind('shell')).toBe('execute');
    expect(toolGroupKind('search')).toBe('explore');
    expect(toolGroupKind('computer')).toBe('cua');
    expect(toolGroupKind('todo')).toBe('other');
  });

  it('groups consecutive same-kind calls and breaks on unrelated categories', () => {
    const groups = groupToolSteps([
      step('1', 'file-read'),
      step('2', 'search'),
      step('3', 'file-edit'),
      step('4', 'shell'),
      step('5', 'todo'),
      step('6', 'shell'),
    ]);
    expect(groups.map((group) => group.kind)).toEqual(['explore', 'changes', 'execute', 'other', 'execute']);
    expect(groups.map((group) => group.steps.length)).toEqual([2, 1, 1, 1, 1]);
  });

  it('labels groups with running and failure status', () => {
    const groups = groupToolSteps([
      step('1', 'file-edit', 'running', 'src/a.ts'),
      step('2', 'file-write', 'failed', 'src/a.ts'),
      step('3', 'file-patch', 'done', 'src/b.ts'),
    ]);
    expect(groups[0].running).toBe(true);
    expect(groups[0].failed).toBe(1);
    expect(groups[0].label).toContain('修改');
    expect(changedFileCount(groups[0])).toBe(2);
    expect(toolGroupStatusLabel(groups[0])).toBe('1 个失败');
  });

  it('returns no groups for an empty track', () => {
    expect(groupToolSteps([])).toEqual([]);
  });
});
