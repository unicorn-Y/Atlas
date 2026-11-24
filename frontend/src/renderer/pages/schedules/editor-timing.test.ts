import { describe, expect, it } from 'vitest';
import type { TimingDraft } from './editor-timing.ts';
import {
  defaultTiming, describeTimingDraft, nextTimingOccurrences, sameTrigger,
  timingFromRecord, timingIssue, triggerFromDraft,
} from './editor-timing.ts';
import type { AtlasScheduleRecord } from './task-record.ts';
import { systemTimeZone } from './time-zone.ts';

const FIXED_NOW = Date.UTC(2026, 0, 1, 0, 0, 0);

const base: TimingDraft = {
  frequency: 'daily',
  interval: '1',
  start: '2026-01-01T09:00:00',
  timeZone: 'Asia/Shanghai',
  cron: '',
  weekdays: [1],
  monthDay: 1,
  dailyTime: '09:00',
};

function record(trigger: AtlasScheduleRecord['trigger']): AtlasScheduleRecord {
  return {
    id: 'task-1',
    name: '测试任务',
    enabled: true,
    trigger,
    payload: { kind: 'agent_turn', message: '做点事' },
  };
}

describe('defaultTiming', () => {
  it('defaults to a one-shot one hour ahead in the system zone', () => {
    const draft = defaultTiming(FIXED_NOW);
    expect(draft.frequency).toBe('once');
    expect(draft.timeZone).toBe(systemTimeZone());
    expect(draft.start).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00$/);
    expect(draft.dailyTime).toMatch(/^\d{2}:\d{2}$/);
  });
});

describe('triggerFromDraft', () => {
  it('builds a daily cron with the selected clock', () => {
    expect(triggerFromDraft({ ...base, dailyTime: '09:30' })).toEqual({
      kind: 'cron', cron_expr: '30 9 * * *', tz: 'Asia/Shanghai', every_seconds: 0, at: '',
    });
  });

  it('builds weekly cron with ISO weekdays mapped to cron weekdays', () => {
    expect(triggerFromDraft({ ...base, frequency: 'weekly', weekdays: [1, 3, 5], dailyTime: '08:00' }).cron_expr)
      .toBe('0 8 * * 1,3,5');
    // ISO Sunday 7 becomes cron Sunday 0.
    expect(triggerFromDraft({ ...base, frequency: 'weekly', weekdays: [7], dailyTime: '08:00' }).cron_expr)
      .toBe('0 8 * * 0');
  });

  it('builds monthly cron with the selected day', () => {
    expect(triggerFromDraft({ ...base, frequency: 'monthly', monthDay: 15, dailyTime: '08:00' }).cron_expr)
      .toBe('0 8 15 * *');
  });

  it('converts a one-shot wall time in its zone to an absolute instant', () => {
    const trigger = triggerFromDraft({ ...base, frequency: 'once', start: '2026-01-01T09:00:00', timeZone: 'Asia/Shanghai' });
    expect(trigger).toEqual({
      kind: 'date', cron_expr: '', tz: '', every_seconds: 0, at: '2026-01-01T01:00:00.000Z',
    });
  });

  it('builds interval triggers in seconds', () => {
    expect(triggerFromDraft({ ...base, frequency: 'minutely', interval: '5' }).every_seconds).toBe(300);
    expect(triggerFromDraft({ ...base, frequency: 'hourly', interval: '2' }).every_seconds).toBe(7_200);
  });

  it('keeps advanced cron text and passes through an unsupported retained trigger', () => {
    expect(triggerFromDraft({ ...base, frequency: 'advanced', cron: '*/15 * * * *', timeZone: 'UTC' })).toEqual({
      kind: 'cron', cron_expr: '*/15 * * * *', tz: 'UTC', every_seconds: 0, at: '',
    });
    const retained = { kind: 'interval', every_seconds: 90 } as const;
    expect(triggerFromDraft({ ...base, frequency: 'advanced', cron: '', retainedTrigger: retained })).toEqual({
      kind: 'interval', cron_expr: '', tz: '', every_seconds: 90, at: '',
    });
  });
});

describe('timingFromRecord', () => {
  it('recovers guided daily/weekly/monthly values', () => {
    const daily = timingFromRecord(record({ kind: 'cron', cron_expr: '30 9 * * *', tz: 'Asia/Shanghai' }), FIXED_NOW);
    expect(daily).toMatchObject({ frequency: 'daily', dailyTime: '09:30', timeZone: 'Asia/Shanghai' });

    const weekly = timingFromRecord(record({ kind: 'cron', cron_expr: '0 8 * * 1,3', tz: 'Asia/Shanghai' }), FIXED_NOW);
    expect(weekly).toMatchObject({ frequency: 'weekly', weekdays: [1, 3], dailyTime: '08:00' });

    const monthly = timingFromRecord(record({ kind: 'cron', cron_expr: '0 0 15 * *', tz: 'Asia/Shanghai' }), FIXED_NOW);
    expect(monthly).toMatchObject({ frequency: 'monthly', monthDay: 15, dailyTime: '00:00' });
  });

  it('round-trips guided rules without rewriting the trigger', () => {
    const original = record({ kind: 'cron', cron_expr: '0 8 * * 1,3', tz: 'Asia/Shanghai' });
    const draft = timingFromRecord(original, FIXED_NOW);
    expect(sameTrigger(triggerFromDraft(draft), original.trigger)).toBe(true);
  });

  it('maps whole-hour/minute intervals and retains odd intervals verbatim', () => {
    const hourly = timingFromRecord(record({ kind: 'interval', every_seconds: 7_200 }), FIXED_NOW);
    expect(hourly).toMatchObject({ frequency: 'hourly', interval: '2' });
    const odd = timingFromRecord(record({ kind: 'interval', every_seconds: 90 }), FIXED_NOW);
    expect(odd.frequency).toBe('advanced');
    expect(triggerFromDraft(odd).kind).toBe('interval');
    expect(triggerFromDraft(odd).every_seconds).toBe(90);
  });

  it('keeps a one-shot instant when the stored text is naive UTC', () => {
    const draft = timingFromRecord(record({ kind: 'date', at: '2026-01-01T01:00:00' }), FIXED_NOW);
    expect(draft.frequency).toBe('once');
    expect(draft.timeZone).toBe('UTC');
    expect(triggerFromDraft(draft).at).toBe('2026-01-01T01:00:00.000Z');
  });

  it('keeps an implicit (empty) rule time zone empty on round-trip', () => {
    const original = record({ kind: 'cron', cron_expr: '0 9 * * *', tz: '' });
    const draft = timingFromRecord(original, FIXED_NOW);
    expect(draft.timeZone).toBe(systemTimeZone());
    expect(triggerFromDraft(draft).tz).toBe('');
    expect(sameTrigger(triggerFromDraft(draft), original.trigger)).toBe(true);
  });

  it('keeps unrecognized cron expressions in advanced mode', () => {
    const draft = timingFromRecord(record({ kind: 'cron', cron_expr: '15 * * * *', tz: 'UTC' }), FIXED_NOW);
    expect(draft).toMatchObject({ frequency: 'advanced', cron: '15 * * * *', timeZone: 'UTC' });
  });
});

describe('timingIssue', () => {
  it('validates guided fields', () => {
    expect(timingIssue(base)).toBeUndefined();
    expect(timingIssue({ ...base, frequency: 'weekly', weekdays: [] })).toContain('至少选择一天');
    expect(timingIssue({ ...base, frequency: 'minutely', interval: '0' })).toContain('大于 0');
    expect(timingIssue({ ...base, frequency: 'monthly', monthDay: 0 })).toContain('1–31');
    expect(timingIssue({ ...base, dailyTime: '25:00' })).toContain('HH:MM');
    expect(timingIssue({ ...base, frequency: 'advanced', cron: '* * * *' })).toContain('cron 表达式无效');
  });

  it('rejects a one-shot wall time inside a DST gap', () => {
    expect(timingIssue({
      ...base, frequency: 'once', start: '2026-03-08T02:30:00', timeZone: 'America/New_York',
    })).toContain('夏令时');
  });
});

describe('describeTimingDraft and nextTimingOccurrences', () => {
  it('describes guided values', () => {
    expect(describeTimingDraft({ ...base, dailyTime: '09:30' })).toBe('每天 09:30');
    expect(describeTimingDraft({ ...base, frequency: 'minutely', interval: '15' })).toBe('每 15 分钟');
    expect(describeTimingDraft({ ...base, frequency: 'advanced', cron: '0 9 * * 1-5' })).toBe('每周一至周五 09:00');
  });

  it('computes the next occurrences in the draft time zone', () => {
    const occurrences = nextTimingOccurrences(
      { ...base, frequency: 'daily', dailyTime: '09:00', timeZone: 'Asia/Shanghai' }, 2, FIXED_NOW,
    );
    expect(occurrences.map((instant) => new Date(instant).toISOString())).toEqual([
      '2026-01-01T01:00:00.000Z',
      '2026-01-02T01:00:00.000Z',
    ]);
  });
});