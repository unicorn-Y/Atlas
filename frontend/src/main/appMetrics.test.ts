import { describe, expect, it } from 'vitest';
import { appMetricRole, projectAppMetrics, type AppMetricInput } from './appMetrics.js';

describe('projectAppMetrics', () => {
  it('maps Electron process types to display roles and converts KB to bytes', () => {
    const rows = projectAppMetrics([
      { pid: 10, type: 'Browser', cpu: { percentCPUUsage: 2.5 }, memory: { workingSetSize: 1024 } },
      { pid: 11, type: 'Tab', cpu: { percentCPUUsage: 1.5 }, memory: { workingSetSize: 2048 } },
      { pid: 12, type: 'GPU', cpu: { percentCPUUsage: 0.5 }, memory: { workingSetSize: 512 } },
      { pid: 13, type: 'Utility', name: '  Network   Service ', cpu: { percentCPUUsage: 0.25 }, memory: { workingSetSize: 256 } },
      { pid: 14, type: 'Renderer', cpu: { percentCPUUsage: 0 }, memory: { workingSetSize: 0 } },
      { pid: 15, type: 'Zygote', serviceName: 'zygote' },
    ]);

    expect(rows.map((row) => [row.pid, row.type, row.role])).toEqual([
      [10, 'Browser', 'electron'],
      [11, 'Tab', 'renderer'],
      [12, 'GPU', 'gpu'],
      [13, 'Utility', 'utility'],
      [14, 'Renderer', 'renderer'],
      [15, 'Zygote', 'other'],
    ]);
    expect(rows[0]).toMatchObject({ name: '', cpu_percent: 2.5, memory_rss: 1024 * 1024 });
    expect(rows[2]!.memory_rss).toBe(512 * 1024);
    expect(rows[3]!.name).toBe('Network Service');
    expect(rows[5]!.name).toBe('zygote');
    expect(rows[5]!.cpu_percent).toBeNull();
    expect(rows[5]!.memory_rss).toBeNull();
  });

  it('drops invalid pids, keeps the first duplicate and nulls unusable samples', () => {
    const rows = projectAppMetrics([
      { pid: 0, type: 'Browser' },
      { pid: -5, type: 'Browser' },
      { pid: 3.5, type: 'Browser' },
      { pid: Number.NaN, type: 'Browser' },
      { type: 'Browser' },
      { pid: 21, type: 'Browser', cpu: { percentCPUUsage: -1 }, memory: { workingSetSize: -4 } },
      { pid: 22, type: 'Utility', cpu: { percentCPUUsage: Number.NaN }, memory: { workingSetSize: Number.POSITIVE_INFINITY } },
      { pid: 21, type: 'GPU', cpu: { percentCPUUsage: 9 } },
    ]);

    expect(rows.map((row) => row.pid)).toEqual([21, 22]);
    expect(rows[0]).toMatchObject({ pid: 21, type: 'Browser', role: 'electron', cpu_percent: null, memory_rss: null });
    expect(rows[1]).toMatchObject({ pid: 22, cpu_percent: null, memory_rss: null });
  });

  it('keeps only display fields and sanitizes text', () => {
    const source = {
      pid: 30, type: 'Utility', name: 'Audio\nService', cpu: { percentCPUUsage: 1, idleWakeupsPerSecond: 7 },
      memory: { workingSetSize: 4, privateBytes: 99 }, creationTime: 123, sandboxed: true, argv: ['--token=secret'],
    };
    const [row] = projectAppMetrics([source as AppMetricInput]);

    expect(Object.keys(row!).sort()).toEqual(['cpu_percent', 'memory_rss', 'name', 'pid', 'role', 'type']);
    expect(row!.name).toBe('Audio Service');
    expect(row!.memory_rss).toBe(4 * 1024);
    expect(JSON.stringify(row)).not.toContain('secret');
    expect(JSON.stringify(row)).not.toContain('idleWakeups');
  });

  it('never forwards URL/path-like names', () => {
    const [row] = projectAppMetrics([
      { pid: 31, type: 'Tab', name: 'file:///C:/Users/me/secret?token=abc', serviceName: 'Renderer' },
      { pid: 32, type: 'Tab', name: 'C:\\Users\\me\\secret.html' },
    ]);
    expect(row!.name).toBe('Renderer');
    expect(projectAppMetrics([{ pid: 32, type: 'Tab', name: 'C:\\Users\\me\\secret.html' }])[0]!.name).toBe('');
  });

  it('treats a missing or malformed source as no metrics', () => {
    expect(projectAppMetrics(undefined)).toEqual([]);
    expect(projectAppMetrics(null)).toEqual([]);
    expect(projectAppMetrics([])).toEqual([]);
    expect(projectAppMetrics({ pid: 1 } as unknown as AppMetricInput[])).toEqual([]);
  });
});

describe('appMetricRole', () => {
  it('normalizes known Electron types and defaults unknown ones', () => {
    expect(appMetricRole('Tab')).toBe('renderer');
    expect(appMetricRole('Renderer')).toBe('renderer');
    expect(appMetricRole(' browser ')).toBe('electron');
    expect(appMetricRole('GPU')).toBe('gpu');
    expect(appMetricRole('Utility')).toBe('utility');
    expect(appMetricRole('Pepper Plugin')).toBe('other');
    expect(appMetricRole('Unknown')).toBe('other');
  });
});