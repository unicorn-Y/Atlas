import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  appUsageRange, cacheHitRate, cacheReadTokens, cacheWriteTokens, clearUsageQueryCache,
  contextTokens, getCachedUsage, heatmapCells, isNumber, modelTokenSlices, outputTokens,
  usageRhythm, usageRhythmFromHeatmap,
} from './stats-usage';

describe('stats-usage', () => {
  afterEach(() => {
    clearUsageQueryCache();
    vi.useRealTimers();
  });

  it('coalesces concurrent usage queries and serves fresh results from the TTL cache', async () => {
    vi.useFakeTimers();
    const load = vi.fn(async () => ({ rows: [1] }));
    const [first, second] = await Promise.all([
      getCachedUsage('day:30', load), getCachedUsage('day:30', load),
    ]);
    expect(first).toBe(second);
    expect(load).toHaveBeenCalledTimes(1);
    await getCachedUsage('day:30', load);
    expect(load).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(30_001);
    await getCachedUsage('day:30', load);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('backs off failed requests and retries after the first 30 second window', async () => {
    vi.useFakeTimers();
    const failure = new Error('temporary outage');
    const load = vi.fn().mockRejectedValue(failure);
    await expect(getCachedUsage('heatmap', load)).rejects.toBe(failure);
    await expect(getCachedUsage('heatmap', load)).rejects.toBe(failure);
    expect(load).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(30_001);
    await expect(getCachedUsage('heatmap', load)).rejects.toBe(failure);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('accepts only finite numbers', () => {
    expect(isNumber(0)).toBe(true);
    expect(isNumber(-1.5)).toBe(true);
    expect(isNumber(Number.NaN)).toBe(false);
    expect(isNumber(Number.POSITIVE_INFINITY)).toBe(false);
    expect(isNumber('1')).toBe(false);
    expect(isNumber(null)).toBe(false);
    expect(isNumber(undefined)).toBe(false);
  });

  it('reports null for missing, empty, or all-undefined usage', () => {
    expect(contextTokens(null)).toBeNull();
    expect(outputTokens(null)).toBeNull();
    expect(cacheReadTokens(null)).toBeNull();
    expect(cacheWriteTokens(null)).toBeNull();
    expect(contextTokens({})).toBeNull();
    expect(outputTokens({})).toBeNull();
    expect(cacheHitRate(null)).toBeNull();
    expect(cacheHitRate({})).toBeNull();
  });

  it('sums the three non-overlapping prompt buckets', () => {
    expect(contextTokens({ inputTokens: 100, cacheReadTokens: 900, cacheWriteTokens: 25 })).toBe(1025);
    expect(contextTokens({ inputTokens: 0, cacheReadTokens: 0, cacheWriteTokens: 0 })).toBe(0);
    expect(contextTokens({ outputTokens: 7 })).toBe(0);
  });

  it('keeps a partially reported usage measured', () => {
    expect(outputTokens({ outputTokens: 42 })).toBe(42);
    expect(outputTokens({ inputTokens: 10 })).toBeNull();
    expect(cacheReadTokens({ cacheReadTokens: 0 })).toBe(0);
    expect(cacheWriteTokens({ cacheWriteTokens: 12 })).toBe(12);
    expect(cacheReadTokens({})).toBeNull();
    expect(cacheWriteTokens({})).toBeNull();
  });

  it('derives a cache hit rate capped at one', () => {
    expect(cacheHitRate({ inputTokens: 500, cacheReadTokens: 500 })).toBe(0.5);
    expect(cacheHitRate({ cacheReadTokens: 200, cacheWriteTokens: 800 })).toBe(0.2);
    expect(cacheHitRate({ cacheReadTokens: 50, inputTokens: 0, cacheWriteTokens: 0 })).toBe(1);
    expect(cacheHitRate({ inputTokens: 100 })).toBeNull();
    expect(cacheHitRate({ inputTokens: 0, cacheReadTokens: 0 })).toBeNull();
  });

  it('builds model token slices with a bounded tail', () => {
    const slices = modelTokenSlices([
      { key: 'a', input_tokens: 10, output_tokens: 90 },
      { key: 'b', input_tokens: 30, output_tokens: 20 },
      { key: 'c', input_tokens: 15, output_tokens: 5 },
      { key: 'd', input_tokens: 10, output_tokens: 0 },
      { key: 'empty', input_tokens: 0, output_tokens: 0 },
    ], 2);
    expect(slices.map((slice) => slice.key)).toEqual(['a', 'b', '其他模型']);
    expect(slices[0].tokens).toBe(100);
    expect(slices[0].share).toBeCloseTo(100 / 180);
    expect(slices[2].tokens).toBe(30);
  });

  it('returns no slices when no model reported tokens', () => {
    expect(modelTokenSlices([{ key: 'a', input_tokens: 0, output_tokens: 0 }])).toEqual([]);
  });

  it('measures active days, the longest streak and the peak day', () => {
    const rhythm = usageRhythm([
      { key: '2026-11-01', input_tokens: 10, output_tokens: 5 },
      { key: '2026-11-02', input_tokens: 20, output_tokens: 5 },
      { key: '2026-11-03', input_tokens: 1, output_tokens: 1 },
      { key: '2026-11-05', input_tokens: 100, output_tokens: 50 },
      { key: '2026-11-06', input_tokens: 0, output_tokens: 0 },
      { key: '2026-11-07', input_tokens: 7, output_tokens: 3 },
    ]);
    expect(rhythm.activeDays).toBe(5);
    expect(rhythm.longestStreak).toBe(3);
    expect(rhythm.peakDay).toEqual({ key: '2026-11-05', tokens: 150 });
  });

  it('maps the dashboard range pills to the ZCode AppUsageRange', () => {
    expect(appUsageRange(7)).toBe('7d');
    expect(appUsageRange(30)).toBe('30d');
    expect(appUsageRange(null)).toBe('all');
    expect(appUsageRange(14)).toBe('all');
  });

  it('flattens padded AppUsage heatmap weeks and skips null padding', () => {
    const heatmap = {
      startDate: '2026-11-01', endDate: '2026-11-09', maxTokens: 100,
      weeks: [
        { weekIndex: 0, days: [
          { date: '2026-11-01', level: 1 as const, totalTokens: 10, turnCount: 1, toolCallCount: 0 },
          { date: '2026-11-02', level: 4 as const, totalTokens: 100, turnCount: 3, toolCallCount: 2 },
          null, null, null, null, null,
        ] },
        { weekIndex: 1, days: [
          { date: '2026-11-08', level: 0 as const, totalTokens: 0, turnCount: 0, toolCallCount: 0 },
          { date: '2026-11-09', level: 2 as const, totalTokens: 25, turnCount: 1, toolCallCount: 1 },
          null, null, null, null, null,
        ] },
      ],
    };
    const cells = heatmapCells(heatmap);
    expect(cells.map((cell) => cell.date)).toEqual([
      '2026-11-01', '2026-11-02', '2026-11-08', '2026-11-09',
    ]);
    const rhythm = usageRhythmFromHeatmap(heatmap);
    expect(rhythm.activeDays).toBe(3);
    expect(rhythm.longestStreak).toBe(2);
    expect(rhythm.peakDay).toEqual({ key: '2026-11-02', tokens: 100 });
  });
});
