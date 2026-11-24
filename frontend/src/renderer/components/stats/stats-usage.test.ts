import { describe, expect, it } from 'vitest';
import {
  cacheHitRate, cacheReadTokens, cacheWriteTokens, contextTokens, isNumber, outputTokens,
} from './stats-usage';

describe('stats-usage', () => {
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
});