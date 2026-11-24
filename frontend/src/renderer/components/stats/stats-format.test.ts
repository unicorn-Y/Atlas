import { describe, expect, it } from 'vitest';
import {
  DASH, barShare, formatChars, formatClock, formatDateTimeShort, formatDateTimeMs, formatMs,
  formatPercent, formatStepClock, formatTokens, formatTokensDelta, formatTokensShort, formatTps,
} from './stats-format';

describe('stats-format', () => {
  it('uses the dash placeholder for unknown values', () => {
    expect(formatMs(null)).toBe(DASH);
    expect(formatMs(Number.NaN)).toBe(DASH);
    expect(formatTokens(null)).toBe(DASH);
    expect(formatTokensShort(undefined as unknown as null)).toBe(DASH);
    expect(formatChars(null)).toBe(DASH);
    expect(formatTps(null)).toBe(DASH);
    expect(formatPercent(null)).toBe(DASH);
    expect(formatClock(null)).toBe(DASH);
  });

  it('formats durations at each unit boundary', () => {
    expect(formatMs(0)).toBe('0 ms');
    expect(formatMs(999.4)).toBe('999 ms');
    expect(formatMs(1_000)).toBe('1.00 s');
    expect(formatMs(59_999)).toBe('60.00 s');
    expect(formatMs(60_000)).toBe('1.0 min');
    expect(formatMs(90_500)).toBe('1.5 min');
  });

  it('groups token counts and scales short counts', () => {
    expect(formatTokens(0)).toBe('0');
    expect(formatTokens(999)).toBe('999');
    expect(formatTokens(1_234)).toBe('1,234');
    expect(formatTokens(12_345_678)).toBe('12,345,678');
    expect(formatTokensShort(0)).toBe('0.00K');
    expect(formatTokensShort(999)).toBe('1.00K');
    expect(formatTokensShort(1_500)).toBe('1.5K');
    expect(formatTokensShort(9_999_999)).toBe('10000.0K');
    expect(formatTokensShort(10_000_000)).toBe('10.0M');
    expect(formatTokensShort(12_345_678)).toBe('12.3M');
  });

  it('formats signed deltas without a dash', () => {
    expect(formatTokensDelta(null)).toBe('');
    expect(formatTokensDelta(0)).toBe('+0.00K');
    expect(formatTokensDelta(2_500)).toBe('+2.5K');
    expect(formatTokensDelta(-2_500)).toBe('−2.5K');
  });

  it('formats chars, speed, and shares', () => {
    expect(formatChars(0)).toBe(DASH);
    expect(formatChars(-1)).toBe(DASH);
    expect(formatChars(1)).toBe('1');
    expect(formatChars(1_000)).toBe('1.0K');
    expect(formatChars(1_250)).toBe('1.3K');
    expect(formatTps(12.345)).toBe('12.3 tok/s');
    expect(formatPercent(0.1234)).toBe('12.34%');
    expect(formatPercent(1)).toBe('100.00%');
  });

  it('formats local clock stamps from local Date components', () => {
    const stamp = new Date(2026, 0, 2, 3, 4, 5, 678).getTime();
    expect(formatClock(stamp)).toBe('03:04:05');
    expect(formatDateTimeShort(stamp)).toBe('01-02 03:04');
    expect(formatDateTimeMs(stamp)).toBe('2026-01-02 03:04:05.678');
    expect(formatStepClock(stamp)).toBe('01-02 03:04:05.678');
  });

  it('scales bars on a square root and guards empty scales', () => {
    expect(barShare(100, 100)).toBe(1);
    expect(barShare(25, 100)).toBe(0.5);
    expect(barShare(400, 100)).toBe(1);
    expect(barShare(0, 100)).toBe(0);
    expect(barShare(-5, 100)).toBe(0);
    expect(barShare(100, 0)).toBe(1);
    expect(barShare(100, Number.NaN)).toBe(1);
  });
});