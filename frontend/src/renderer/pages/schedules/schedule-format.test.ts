import { describe, expect, it } from 'vitest';
import {
  formatScheduleAbsolute, formatScheduleFrequency, formatScheduleRelative, formatWeekdays,
  nextRunParts, orderScheduleRecords, zoneChoices, zoneLabel,
} from './schedule-format.ts';
import type { AtlasScheduleRecord } from './task-record.ts';

function record(trigger: AtlasScheduleRecord['trigger'], extra: Partial<AtlasScheduleRecord> = {}): AtlasScheduleRecord {
  return {
    id: extra.id ?? 'task-1',
    name: extra.name ?? '测试任务',
    enabled: extra.enabled ?? true,
    trigger,
    payload: { kind: 'agent_turn', message: '做点事' },
    next_run_at: extra.next_run_at,
    state: extra.state,
  };
}

const NOW = Date.UTC(2026, 0, 1, 0, 0, 0);

describe('formatWeekdays', () => {
  it('joins ISO weekdays in Chinese', () => {
    expect(formatWeekdays([1, 2, 3, 4, 5])).toBe('周一、周二、周三、周四、周五');
    expect(formatWeekdays([6, 7])).toBe('周六、周日');
  });
});

describe('formatScheduleFrequency', () => {
  it('formats date and interval triggers', () => {
    expect(formatScheduleFrequency(record({ kind: 'date', at: '2026-01-01T00:00:00Z' }))).toBe('执行一次');
    expect(formatScheduleFrequency(record({ kind: 'interval', every_seconds: 3_600 }))).toBe('每小时');
    expect(formatScheduleFrequency(record({ kind: 'interval', every_seconds: 900 }))).toBe('每 15 分钟');
    expect(formatScheduleFrequency(record({ kind: 'interval', every_seconds: 90 }))).toBe('每 90 秒');
    expect(formatScheduleFrequency(record({ kind: 'interval', every_seconds: 172_800 }))).toBe('每 2 天');
  });

  it('formats cron triggers and omits a host-zone suffix', () => {
    expect(formatScheduleFrequency(record({ kind: 'cron', cron_expr: '0 9 * * *' }), NOW, 'UTC'))
      .toBe('每天 09:00');
    expect(formatScheduleFrequency(record({ kind: 'cron', cron_expr: '0 9 * * 1-5' }), NOW, 'UTC'))
      .toBe('每周一至周五 09:00');
    expect(formatScheduleFrequency(record({ kind: 'cron', cron_expr: '0 0 1 * *' }), NOW, 'UTC'))
      .toBe('每月 1 日 00:00');
  });

  it('names a rule time zone when it differs from the host zone', () => {
    const text = formatScheduleFrequency(
      record({ kind: 'cron', cron_expr: '0 9 * * *', tz: 'Asia/Shanghai' }), NOW, 'UTC',
    );
    expect(text).toContain('每天 09:00');
    expect(text).toContain('UTC+08:00');
  });

  it('keeps unparseable cron text instead of guessing', () => {
    expect(formatScheduleFrequency(record({ kind: 'cron', cron_expr: 'bad cron' }), NOW, 'UTC'))
      .toBe('自定义 cron：bad cron');
  });

  it('describes event and webhook triggers without pretending they are timed', () => {
    expect(formatScheduleFrequency(record({ kind: 'event', event_path: 'file.changed' }))).toBe('事件触发：file.changed');
    expect(formatScheduleFrequency(record({ kind: 'webhook' }))).toBe('Webhook 触发');
    expect(formatScheduleFrequency(record({ kind: 'something-else' }))).toBe('自定义规则');
  });
});

describe('formatScheduleAbsolute and relative text', () => {
  it('writes Chinese dates without a year and English dates with one', () => {
    const zh = formatScheduleAbsolute('2026-09-19T07:51:00Z', 'zh-CN');
    expect(zh).toContain('9月19日');
    expect(zh).not.toContain('年');
    const en = formatScheduleAbsolute('2026-09-19T07:51:00Z', 'en-US');
    expect(en).toContain('Sep 19, 2026');
  });

  it('returns the raw value when the instant cannot be parsed', () => {
    expect(formatScheduleAbsolute('not-a-date', 'zh-CN')).toBe('not-a-date');
  });

  it('rounds future up and past down to whole units', () => {
    const in90s = new Date(NOW + 90_000).toISOString();
    const before90s = new Date(NOW - 90_000).toISOString();
    expect(formatScheduleRelative(in90s, NOW)).toBe('还有 2 分钟');
    expect(formatScheduleRelative(before90s, NOW)).toBe('已过 1 分钟');
    expect(formatScheduleRelative(new Date(NOW).toISOString(), NOW)).toBe('现在');
    expect(formatScheduleRelative(new Date(NOW + 3_661_000).toISOString(), NOW)).toBe('还有 2 小时');
  });

  it('wraps the relative text in parentheses for the next-run pair', () => {
    // 显式传入 UTC：绝对文本不再依赖宿主机时区（本机 UTC-5 与东八区结果一致）。
    const parts = nextRunParts(new Date(NOW + 90_000).toISOString(), NOW, 'zh-CN', 'UTC');
    expect(parts.absolute).toContain('1月1日');
    expect(parts.relative).toBe('(还有 2 分钟)');
    const shanghai = nextRunParts(new Date(NOW + 90_000).toISOString(), NOW, 'zh-CN', 'Asia/Shanghai');
    expect(shanghai.absolute).toContain('1月1日');
    expect(shanghai.relative).toBe('(还有 2 分钟)');
  });
});

describe('zoneLabel and zoneChoices', () => {
  it('labels a valid zone with its offset and localized name', () => {
    const label = zoneLabel('Asia/Shanghai', NOW);
    expect(label.startsWith('UTC+08:00')).toBe(true);
    expect(label).toContain('中国标准时间');
  });

  it('puts the host zone first and keeps the stored zone', () => {
    const choices = zoneChoices('Asia/Shanghai', 'UTC', NOW);
    expect(choices[0]).toBe('UTC');
    expect(choices).toContain('Asia/Shanghai');
    expect(new Set(choices).size).toBe(choices.length);
  });
});

describe('orderScheduleRecords', () => {
  it('orders overdue first and future ascending, with unknown last', () => {
    const records = [
      record({ kind: 'interval', every_seconds: 60 }, { id: 'future-later', next_run_at: new Date(NOW + 7_200_000).toISOString() }),
      record({ kind: 'interval', every_seconds: 60 }, { id: 'unknown', next_run_at: '' }),
      record({ kind: 'interval', every_seconds: 60 }, { id: 'overdue-recent', next_run_at: new Date(NOW - 60_000).toISOString() }),
      record({ kind: 'interval', every_seconds: 60 }, { id: 'future-soon', next_run_at: new Date(NOW + 60_000).toISOString() }),
      record({ kind: 'interval', every_seconds: 60 }, { id: 'overdue-old', next_run_at: new Date(NOW - 3_600_000).toISOString() }),
    ];
    expect(orderScheduleRecords(records, NOW).map((item) => item.id))
      .toEqual(['overdue-old', 'overdue-recent', 'future-soon', 'future-later', 'unknown']);
    expect(records.map((item) => item.id)).toEqual(['future-later', 'unknown', 'overdue-recent', 'future-soon', 'overdue-old']);
  });
});