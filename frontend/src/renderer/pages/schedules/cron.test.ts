import { describe, expect, it } from 'vitest';
import {
  cronDescription, cronOccurrences, nextCronOccurrence, parseCronExpression,
} from './cron.ts';
import { wallTimeToInstant, zoneOffsetLabel, zoneWallTime } from './time-zone.ts';

function nextIso(expression: string, fromMs: number, timeZone = 'UTC'): string | undefined {
  const parsed = parseCronExpression(expression);
  expect(parsed, expression).toBeDefined();
  const next = nextCronOccurrence(parsed!, fromMs, timeZone);
  return next === undefined ? undefined : new Date(next).toISOString();
}

const at = (year: number, month: number, day: number, hour = 0, minute = 0): number =>
  Date.UTC(year, month - 1, day, hour, minute);

describe('parseCronExpression', () => {
  it('parses wildcard fields with full/starred flags', () => {
    const parsed = parseCronExpression('* * * * *')!;
    expect(parsed.minutes.values).toEqual(Array.from({ length: 60 }, (_, index) => index));
    expect(parsed.minutes).toMatchObject({ starred: true, full: true, unrestricted: true });
    expect(parsed.hours.values).toHaveLength(24);
    expect(parsed.daysOfMonth.values).toHaveLength(31);
    expect(parsed.months.values).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]);
    expect(parsed.daysOfWeek.values).toEqual([0, 1, 2, 3, 4, 5, 6]);
  });

  it('parses ranges, steps, lists, and combined forms', () => {
    const parsed = parseCronExpression('*/15 9-17 1,15 1-6/2 1-5')!;
    expect(parsed.minutes.values).toEqual([0, 15, 30, 45]);
    expect(parsed.minutes).toMatchObject({ starred: true, full: false, unrestricted: false });
    expect(parsed.hours.values).toEqual([9, 10, 11, 12, 13, 14, 15, 16, 17]);
    expect(parsed.daysOfMonth.values).toEqual([1, 15]);
    expect(parsed.months.values).toEqual([1, 3, 5]);
    expect(parsed.daysOfWeek.values).toEqual([1, 2, 3, 4, 5]);
    expect(parsed.hours.starred).toBe(false);
  });

  it('supports open-ended steps starting at a value', () => {
    expect(parseCronExpression('5/15 * * * *')!.minutes.values).toEqual([5, 20, 35, 50]);
  });

  it('folds Sunday 7 onto 0 and treats 0-7 as every weekday', () => {
    expect(parseCronExpression('0 0 * * 7')!.daysOfWeek.values).toEqual([0]);
    const full = parseCronExpression('0 0 * * 0-7')!.daysOfWeek;
    expect(full.values).toEqual([0, 1, 2, 3, 4, 5, 6]);
    expect(full.full).toBe(true);
    expect(full.starred).toBe(false);
  });

  it('accepts three-letter month and weekday names', () => {
    const parsed = parseCronExpression('0 9 * jan,mar mon-fri')!;
    expect(parsed.months.values).toEqual([1, 3]);
    expect(parsed.daysOfWeek.values).toEqual([1, 2, 3, 4, 5]);
  });

  it('rejects malformed or out-of-range expressions', () => {
    for (const expression of [
      '', '* * * *', '* * * * * *', '60 * * * *', '* 24 * * *', '* * 0 * *',
      '* * * 13 *', '* * * * 8', '*/0 * * * *', '5-1 * * * *', 'foo * * * *',
      '* * * * xyz', '1,,2 * * * *', '1/2/3 * * * *',
    ]) {
      expect(parseCronExpression(expression), expression).toBeUndefined();
    }
  });
});

describe('cronDescription', () => {
  it('describes common schedules in Chinese', () => {
    const cases: Array<[string, string]> = [
      ['0 9 * * *', '每天 09:00'],
      ['30 8 * * 1-5', '每周一至周五 08:30'],
      ['0 9 * * 0', '每周日 09:00'],
      ['0 9 * * 1,3', '每周一、周三 09:00'],
      ['0 9,18 * * *', '每天 09:00、18:00'],
      ['*/15 * * * *', '每 15 分钟'],
      ['0 * * * *', '每小时'],
      ['0 0 1 * *', '每月 1 日 00:00'],
      ['*/15 9-17 * * 1-5', '每周一至周五 09 点至 17 点每 15 分钟'],
      ['0 9 1 1 *', '1月的 1 日 09:00'],
    ];
    for (const [expression, expected] of cases) {
      expect(cronDescription(parseCronExpression(expression)!), expression).toBe(expected);
    }
  });
});

describe('nextCronOccurrence', () => {
  it('returns the next minute for every-minute schedules', () => {
    expect(nextIso('* * * * *', at(2026, 1, 1))).toBe('2026-01-01T00:01:00.000Z');
  });

  it('is strict about the starting instant', () => {
    expect(nextIso('0 9 * * *', at(2026, 1, 1))).toBe('2026-01-01T09:00:00.000Z');
    expect(nextIso('0 9 * * *', at(2026, 1, 1, 9, 0))).toBe('2026-01-02T09:00:00.000Z');
  });

  it('handles weekly and monthly rules', () => {
    // 2026-01-01 is a Thursday; the next Monday is 2026-01-05.
    expect(nextIso('0 9 * * 1', at(2026, 1, 1))).toBe('2026-01-05T09:00:00.000Z');
    expect(nextIso('30 8 1 * *', at(2026, 1, 1))).toBe('2026-01-01T08:30:00.000Z');
    expect(nextIso('30 8 1 * *', at(2026, 1, 1, 8, 30))).toBe('2026-02-01T08:30:00.000Z');
  });

  it('uses OR when both day fields are restricted', () => {
    // 1st of month OR Monday: Jan 5 is the next Monday after Jan 1 00:00.
    expect(nextIso('0 0 1 * 1', at(2026, 1, 1))).toBe('2026-01-05T00:00:00.000Z');
  });

  it('uses AND when either day field is starred', () => {
    // `*/2` starts with `*`, so the rule requires an odd day that is also Monday.
    expect(nextIso('0 0 */2 * 1', at(2026, 1, 5))).toBe('2026-01-19T00:00:00.000Z');
  });

  it('leaves day-of-month-only and day-of-week-only rules independent', () => {
    expect(nextIso('0 0 1 * *', at(2026, 1, 1))).toBe('2026-02-01T00:00:00.000Z');
    expect(nextIso('0 0 * * 1', at(2026, 1, 1))).toBe('2026-01-05T00:00:00.000Z');
  });

  it('interprets the rule in the requested time zone', () => {
    expect(nextIso('0 9 * * *', at(2026, 1, 1), 'Asia/Shanghai')).toBe('2026-01-01T01:00:00.000Z');
    expect(nextIso('0 9 * * *', at(2026, 1, 1), 'America/New_York')).toBe('2026-01-01T14:00:00.000Z');
  });

  it('skips the spring-forward gap without losing the next day', () => {
    // 2026-03-08 02:30 does not exist in New York; the next occurrence is 02:30 EDT on Mar 9.
    expect(nextIso('30 2 * * *', at(2026, 3, 8), 'America/New_York')).toBe('2026-03-09T06:30:00.000Z');
  });

  it('fires once on the fall-back overlap using the earlier instant', () => {
    const parsed = parseCronExpression('30 1 * * *')!;
    const occurrences = cronOccurrences(parsed, at(2026, 11, 1), 'America/New_York', 3)
      .map((instant) => new Date(instant).toISOString());
    expect(occurrences).toEqual([
      '2026-11-01T05:30:00.000Z',
      '2026-11-02T06:30:00.000Z',
      '2026-11-03T06:30:00.000Z',
    ]);
  });

  it('returns undefined for never-matching rules', () => {
    expect(nextIso('0 0 30 2 *', at(2026, 1, 1))).toBeUndefined();
  });
});

describe('time-zone helpers', () => {
  it('resolves a wall clock to the earlier instant of a fall-back overlap', () => {
    expect(wallTimeToInstant({ year: 2026, month: 11, day: 1, hour: 1, minute: 30, second: 0 }, 'America/New_York'))
      .toBe(Date.UTC(2026, 10, 1, 5, 30));
  });

  it('rejects a wall clock inside the spring-forward gap', () => {
    expect(wallTimeToInstant({ year: 2026, month: 3, day: 8, hour: 2, minute: 30, second: 0 }, 'America/New_York'))
      .toBeUndefined();
  });

  it('reports offset labels and wall parts', () => {
    expect(zoneOffsetLabel('Asia/Shanghai', Date.UTC(2026, 0, 1))).toBe('UTC+08:00');
    expect(zoneOffsetLabel('America/New_York', Date.UTC(2026, 0, 1))).toBe('UTC-05:00');
    expect(zoneWallTime(Date.UTC(2026, 0, 1, 1, 0), 'Asia/Shanghai')).toMatchObject({
      year: 2026, month: 1, day: 1, hour: 9, minute: 0,
    });
  });
});