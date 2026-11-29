import { describe, expect, it } from 'vitest';
import { networkProcessRows, networkRoleRows, sortProcessRows, storageCategoryRows } from './resourceManager';

describe('resource manager row helpers', () => {
  it('sorts storage categories biggest-first with shares', () => {
    const rows = storageCategoryRows([
      { id: 'logs', bytes: 100, file_count: 1 },
      { id: 'data', bytes: 300, file_count: 3 },
      { id: 'cache', bytes: 0, file_count: 0 },
    ]);
    expect(rows.map((row) => row.id)).toEqual(['data', 'logs', 'cache']);
    expect(rows[0].share).toBeCloseTo(0.75);
    expect(rows[2].share).toBe(0);
  });

  it('normalizes network process counters and sorts by connections', () => {
    const rows = networkProcessRows([
      { pid: 2, name: 'b', role: 'mcp', connections: 3 },
      { pid: 1, name: 'a', role: 'host', connections: 3, established: 2, listen: 1 },
      { pid: 3, name: 'c', role: 'other', connections: 9 },
    ]);
    expect(rows.map((row) => row.pid)).toEqual([3, 1, 2]);
    expect(rows[1]).toMatchObject({ established: 2, listen: 1 });
    expect(rows[2]).toMatchObject({ established: 0, listen: 0 });
  });

  it('summarizes connections by role with shares', () => {
    const rows = networkRoleRows([{ role: 'mcp', count: 1 }, { role: 'host', count: 3 }]);
    expect(rows[0]).toEqual({ role: 'host', count: 3, share: 0.75 });
    expect(rows[1].role).toBe('mcp');
  });

  it('sorts process rows by cpu, memory, name and pid', () => {
    const rows = [
      { pid: 2, name: 'beta', cpu_percent: 1, memory_rss: 30 },
      { pid: 1, name: 'alpha', cpu_percent: 9, memory_rss: 10 },
      { pid: 3, name: 'gamma', cpu_percent: null, memory_rss: 20 },
    ];
    expect(sortProcessRows(rows, 'cpu').map((row) => row.pid)).toEqual([1, 2, 3]);
    expect(sortProcessRows(rows, 'memory').map((row) => row.pid)).toEqual([2, 3, 1]);
    expect(sortProcessRows(rows, 'name').map((row) => row.pid)).toEqual([1, 2, 3]);
    expect(sortProcessRows(rows, 'pid').map((row) => row.pid)).toEqual([1, 2, 3]);
  });
});
